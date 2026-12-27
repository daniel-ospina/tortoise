"""Unit tests for the abuse-prevention engine (#308).

Covers (plan Task 2/4/9 + scoping deltas 8/9/11/13/14):
- two-stage staging machine (single burst flags, never suspends; suspension
  requires the breach to persist across a full window boundary)
- threshold boundaries (R1 500/501, R2 10/11) + env overrides + kill-switch
- R2 piggyback on point_create (trigger-recorded key events evaluate on the
  team's next hooked request)
- read-velocity tracker (per-key + team fan-out, window expiry, notify dedup)
- geo resolver + new-country detection (fail-open, seen-cache)
- suspended-signal set semantics (invalidation signal, not an authority)
- FakeControlPlane migration-0015 trigger emulation (bootstrap exclusion,
  ON CONFLICT DO NOTHING no-duplicate)
- notify_abuse (Telegram-only per #3639 — never touches Resend, no-raise)
- CLI SUSPENDED detail parse; Turnstile siteverify fail-open/fail-closed
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import abuse  # noqa: I001
from tortoise.abuse import (AbuseEngine, MemoryAbuseStore, ReadVelocityTracker,
                            RecoveryVelocityTracker, SignupVelocityTracker,
                            check_new_country, clear_suspended,
                            is_suspended_signal, mark_suspended,
                            resolve_country, reset_geo_cache)
from tortoise.alert_store import OpenOutcome
from tests.fake_control_plane import FakeControlPlane
import tortoise.operator_alert as oa


T0 = datetime(2026, 8, 11, 12, 0, 0, tzinfo=timezone.utc)  # noqa: UP017


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Fresh signal set + geo cache + engine + warn latch per test; no
    kill-switch."""
    monkeypatch.delenv("TORTOISE_ABUSE_DISABLED", raising=False)
    with abuse._SIGNAL_LOCK:
        abuse._SUSPENDED_SIGNAL.clear()
    abuse._WINDOW_WARNED.clear()
    reset_geo_cache()
    abuse.set_engine(None)
    yield


@pytest.fixture
def notified(monkeypatch):
    calls: list[tuple[str, dict, dict]] = []

    def fake_notify(kind, team, details=None):
        calls.append((kind, team, details or {}))

    monkeypatch.setattr("tortoise.notify.notify_abuse", fake_notify)
    return calls


# ── Staging machine (delta 13) ──────────────────────────────────────────────

class TestStaging:
    def engine(self, store, notified):
        return AbuseEngine(store)

    def test_at_threshold_no_flag(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        # exactly 500 (threshold) must NOT flag — breach is strictly >
        assert eng.record_point_create("t1", 500, now=T0) is None
        assert store.org_flagged_at("t1") is None
        assert notified == []

    def test_above_threshold_flags(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        assert store.org_flagged_at("t1") is not None
        assert [c[0] for c in notified] == ["abuse_flag"]
        assert notified[0][2]["rule"] == "point_create"

    def test_single_burst_never_suspends(self, notified):
        """The load-bearing false-positive guarantee: a breach contained in
        one window flags and stays flagged — no matter how many evaluations
        run inside the window."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        for i in range(5):
            r = eng.record_point_create("t1", 100, now=T0 + timedelta(minutes=10 * (i + 1)))
            assert r == "breach"
        assert store.org_suspended("t1") is False
        assert not is_suspended_signal("t1")

    def test_boundary_crossing_alerts_for_review_and_never_suspends(self, notified):
        """Continuity evidence: events exist on BOTH sides of the window
        boundary — the breach genuinely persisted across it.

        #5425 owner ruling: a persistent breach raises a human-review alert
        and NOTHING ELSE. The account is never suspended by the engine.
        """
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)                      # flag
        # sustained breach: every evaluation stays over threshold (a dip
        # under threshold would clean-evaluate and end the episode)
        assert eng.record_point_create(
            "t1", 501, now=T0 + timedelta(minutes=30)) == "breach"
        # at +90m the flag is a full window old; continuity band
        # (T0, T0+1800] holds the +30m events AND the current window
        # (T0+1800, T0+5400] still breaches via the fresh 501.
        r = eng.record_point_create("t1", 501, now=T0 + timedelta(minutes=90))
        assert r == "breach"
        assert store.org_suspended("t1") is False   # #5425: never auto-suspends
        assert is_suspended_signal("t1") is False   # no in-process signal either
        assert "abuse_review_needed" in [c[0] for c in notified]
        assert "abuse_suspended" not in [c[0] for c in notified]

    def test_quiet_after_flag_never_suspends(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)
        # no further evaluations (team went quiet) — even far past the window
        assert store.org_suspended("t1") is False

    def test_new_burst_after_quiet_is_new_episode(self, notified):
        """Code-review P1 fix: a stale flag must not auto-suspend a fresh
        single-window burst. Flag → quiet → burst 2 windows later: the first
        evaluation of the new burst RE-FLAGS (new episode), never suspends;
        and a continued in-window breach of the new episode stays 'breach'."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        # quiet for 2 full windows, then a new single-window burst
        burst = T0 + timedelta(seconds=7200)
        assert eng.record_point_create("t1", 501, now=burst) == "flag"
        assert store.org_suspended("t1") is False
        assert eng.record_point_create("t1", 100,
                                       now=burst + timedelta(minutes=10)) == "breach"
        assert store.org_suspended("t1") is False
        # the re-flagged episode stages normally from its own anchor
        # (sustained breach throughout — no clean evaluation)
        assert eng.record_point_create(
            "t1", 501, now=burst + timedelta(minutes=30)) == "breach"
        r = eng.record_point_create("t1", 501, now=burst + timedelta(minutes=90))
        assert r == "breach"                        # #5425: alert, not suspend
        assert store.org_suspended("t1") is False

    def test_cross_rule_staging_independent(self, notified):
        """Code-review P1 fix: an old R1 flag must not escalate a FIRST R2
        breach — flags are per rule."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)  # R1 flag
        # first-ever R2 breach 25h later (> R1 flag age, but R2 has no flag)
        later = T0 + timedelta(hours=25)
        for i in range(11):
            store.record_event("t1", "key_create", key_id=f"k{i}",
                               created_at=later)
        r = eng.evaluate_key_creates("t1", now=later)
        assert r == "flag"  # stage 1 for R2, NOT suspension
        assert store.org_suspended("t1") is False

    def test_weighted_rows_sum(self, notified):
        """One weighted row (bulk ingest) counts by weight, not rows."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 250, now=T0)
        assert store.window_sum("t1", "point_create", 3600, now=T0) == 250
        eng.record_point_create("t1", 251, now=T0)
        assert store.org_flagged_at("t1") is not None  # 501 via 2 rows


class TestKeyRule:
    def _seed_keys(self, store, team, n, when):
        for i in range(n):
            store.record_event(team, "key_create", key_id=f"k{i}",
                               created_at=when)

    def test_r2_threshold_boundary(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        self._seed_keys(store, "t1", 10, T0)
        assert eng.evaluate_key_creates("t1", now=T0) is None   # 10 == threshold
        self._seed_keys(store, "t1", 1, T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"  # 11 > 10

    def test_r2_alerts_across_boundary_and_never_suspends(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        self._seed_keys(store, "t1", 11, T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"
        # continuity evidence inside (flag, flag+window], then a breach that
        # persists past flagged_at + 24h
        self._seed_keys(store, "t1", 1, T0 + timedelta(hours=1))
        self._seed_keys(store, "t1", 11, T0 + timedelta(hours=25))
        # #5425: the persistent R2 breach alerts for review; it does not suspend
        assert eng.evaluate_key_creates(
            "t1", now=T0 + timedelta(hours=25)) == "breach"
        assert store.org_suspended("t1") is False

    def test_r2_isolated_bursts_re_flag_not_suspend(self, notified):
        """Two separated key-mint bursts are two episodes — the second
        re-flags, it does not inherit the stale first flag."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        self._seed_keys(store, "t1", 11, T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"
        self._seed_keys(store, "t1", 11, T0 + timedelta(hours=25))
        assert eng.evaluate_key_creates("t1", now=T0 + timedelta(hours=25)) == "flag"
        assert store.org_suspended("t1") is False

    def test_piggyback_on_point_create(self, notified):
        """Trigger-recorded key events (signup RPC path) evaluate on the
        team's next hooked request — delta-13 fix for the dead seam."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        self._seed_keys(store, "t1", 11, T0)
        # a plain point create triggers the R2 evaluation
        result = eng.record_point_create("t1", 1, now=T0)
        assert result == "flag"
        flag_rows = [r for r in store.rows if r["event_type"] == "flag"]
        assert flag_rows[0]["details"]["rule"] == "key_create"


class TestEpisodeLifecycle:
    def test_recovery_clears_episodes_no_stale_escalation(self, notified):
        """Confirmation-review P1 regression test: flag → suspend →
        un-suspend → fresh single-window burst must RE-FLAG, never escalate
        (the un-suspend ends every flag episode).

        #5425: the suspend is deliberately OPERATOR-initiated here — the
        engine no longer suspends — but the episode-clearing path it
        triggers is unchanged, which is what this test pins.
        """
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)
        eng.record_point_create("t1", 501, now=T0 + timedelta(minutes=30))
        assert eng.record_point_create(
            "t1", 501, now=T0 + timedelta(minutes=90)) == "breach"
        store.suspend_org("t1", now=T0 + timedelta(minutes=90))   # operator
        # Pass the simulated clock: the default now=wall-clock would stamp
        # the flag_clear rows AFTER the (simulated) future burst, so
        # latest_flag_at would see the new burst as already cleared.
        store.unsuspend_org("t1", now=T0 + timedelta(minutes=90))
        assert store.latest_flag_at("t1", "point_create") is None
        # fresh burst long after recovery: stage 1 again, never stage 2
        burst = T0 + timedelta(days=30)
        assert eng.record_point_create("t1", 501, now=burst) == "flag"
        assert eng.record_point_create(
            "t1", 100, now=burst + timedelta(minutes=10)) == "breach"
        assert store.org_suspended("t1") is False

    def test_clean_evaluation_ends_episode(self, notified):
        """Confirmation-review P2: a window back under threshold ends the
        episode — ongoing sub-threshold activity can never feed continuity
        for a stale-flag suspension."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        # in-window breach stays an open episode
        assert eng.record_point_create(
            "t1", 10, now=T0 + timedelta(minutes=30)) == "breach"
        assert store.latest_flag_at("t1", "point_create") is not None
        # window goes clean → episode ends
        assert eng.record_point_create(
            "t1", 1, now=T0 + timedelta(hours=3)) is None
        assert store.latest_flag_at("t1", "point_create") is None
        # much later burst: re-flag, never a stale-flag suspend
        burst = T0 + timedelta(days=10)
        assert eng.record_point_create("t1", 501, now=burst) == "flag"
        assert store.org_suspended("t1") is False

    def test_unsuspend_clears_all_rules(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)           # R1 flag
        later = T0 + timedelta(hours=2)  # (fictional time kept in the past)
        for i in range(11):
            store.record_event("t1", "key_create", key_id=f"k{i}",
                               created_at=later)
        eng.evaluate_key_creates("t1", now=later)              # R2 flag
        assert store.latest_flag_at("t1", "point_create") is not None
        assert store.latest_flag_at("t1", "key_create") is not None
        store.unsuspend_org("t1")
        assert store.latest_flag_at("t1", "point_create") is None
        assert store.latest_flag_at("t1", "key_create") is None

    def test_registry_write_field_scoped(self):
        """Selfhost durability: the registry callback gets FIELD-SCOPED
        writes — a flag write can never clobber suspended_at (review P2)."""
        writes: list[tuple[str, str, object]] = []
        store = MemoryAbuseStore(
            registry_write=lambda tid, field, value:
            writes.append((tid, field, value)))
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)
        assert ("t1", "flagged_at", (T0.isoformat())) in writes
        eng.record_point_create("t1", 501, now=T0 + timedelta(minutes=30))
        eng.record_point_create("t1", 501, now=T0 + timedelta(minutes=90))
        # #5425: the engine never writes suspended_at, even at stage 2.
        assert not any(w[1] == "suspended_at" for w in writes)
        # An OPERATOR suspend is now the only source of that field.
        store.suspend_org("t1")
        assert any(w[1] == "suspended_at" and w[2] is not None for w in writes)
        store.unsuspend_org("t1")
        assert ("t1", "suspended_at", None) in writes
        assert ("t1", "flagged_at", None) in writes
        # every write names exactly one field (no combined prop clobber)
        assert all(w[1] in ("suspended_at", "flagged_at") for w in writes)

    def test_geo_notify_flood_cap(self, monkeypatch, notified):
        """CF-IPCountry is spoofable — geo notifications are capped at
        10/team/24h (security review)."""
        store = MemoryAbuseStore()
        for i in range(25):
            check_new_country("t1", f"C{i:02d}", store)
        geo = [c for c in notified if c[0] == "abuse_new_ip"]
        assert len(geo) == 10  # capped
        ip_events = [r for r in store.rows if r["event_type"] == "auth_ip"]
        assert len(ip_events) == 10  # cap-before-record


# ── The durable un-suspend's rule list, read from the LIVE definition ──────
# ``abuse_unsuspend`` is defined more than once (0015 for teams →
# 20260915000001 for orgs) and supabase applies migrations in FILENAME ORDER,
# so the definition production runs is the LAST ``CREATE [OR REPLACE]
# FUNCTION public.abuse_unsuspend`` in ``sorted(migrations.glob("*.sql"))``.
# Same idiom as tests/test_4242_metering_period_end_refresh.py's
# ``_newest_definition`` and tests/test_embed_metering.py's every-migration
# walk — a guard pinned to ONE named file is green in the wrong direction after
# the next forward migration (#4874 review P2).
_MIGRATIONS = (Path(__file__).resolve().parent.parent / "supabase"
               / "migrations")

_CREATE_UNSUSPEND_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+public\.abuse_unsuspend\s*\(")


def _newest_abuse_unsuspend_definition(
        migrations: Path = _MIGRATIONS) -> tuple[Path, str]:
    """The newest migration defining ``public.abuse_unsuspend`` and the body
    of its LAST declaration, from the ``CREATE`` to the ``$$;`` that closes it.

    Raises ``AssertionError`` when nothing in the tree defines it, so the
    caller cannot pass vacuously.
    """
    hits: list[tuple[Path, str]] = []
    for path in sorted(migrations.glob("*.sql")):
        text = path.read_text()
        if _CREATE_UNSUSPEND_RE.search(text):
            hits.append((path, text))
    assert hits, (f"no migration in {migrations} defines public.abuse_unsuspend "
                  "— the durable un-suspend path moved and this guard reads "
                  "nothing (it must fail loudly, never silently)")
    path, sql = hits[-1]
    start = 0
    for match in _CREATE_UNSUSPEND_RE.finditer(sql):
        start = match.start()
    tail = sql[start:]
    end = tail.find("$$;")
    assert end != -1, (f"unterminated $$ body for public.abuse_unsuspend in "
                       f"{path.name}")
    return path, tail[:end]


def _flag_clear_rules(body: str) -> set[str]:
    """The rules a plpgsql ``abuse_unsuspend`` body writes ``flag_clear`` for."""
    return set(re.findall(r"'flag_clear',\s*'([^']+)'", body))


class TestActiveFlagEpisodes:
    """#4874 — the reason behind an org's ``flagged`` chip is readable.

    The chip is derived from a bare ``flagged_at``; the rule/count/threshold/
    window live only in ``abuse_events``. These pin the read that surfaces
    them, and — the part that keeps it honest — that it agrees with the
    ENFORCEMENT path's ``latest_flag_at`` about what "active" means.
    """

    def test_flag_reports_rule_count_threshold_window(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        episodes = store.active_flag_episodes("t1")
        assert len(episodes) == 1
        ep = episodes[0]
        assert ep["rule"] == "point_create"
        assert ep["count"] == 501
        assert ep["threshold"] == 500
        assert ep["window_s"] == 3600
        assert ep["since"] == T0.isoformat()

    def test_clear_ends_the_episode(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        assert store.active_flag_episodes("t1")
        # window goes clean → flag_clear row, episode gone from the read too
        assert eng.record_point_create(
            "t1", 1, now=T0 + timedelta(hours=3)) is None
        assert store.active_flag_episodes("t1") == []

    def test_rule_scoped_and_newest_first(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 501, now=T0) == "flag"
        later = T0 + timedelta(hours=2)
        for i in range(11):
            store.record_event("t1", "key_create", key_id=f"k{i}",
                               created_at=later)
        assert eng.evaluate_key_creates("t1", now=later) == "flag"
        episodes = store.active_flag_episodes("t1")
        assert [e["rule"] for e in episodes] == ["key_create", "point_create"]
        assert episodes[0]["threshold"] == 10  # R2's own ceiling, not R1's

    def test_clear_in_the_same_instant_ends_the_episode(self):
        """Tie rule = ``>=``, the same one ``latest_flag_at`` applies: a clear
        written at the flag's own instant ends the episode. Pinned because a
        ``>`` here would resurrect a cleared episode in the operator read while
        the engine considered it over."""
        store = MemoryAbuseStore()
        store.flag_org("t1", "point_create", {}, now=T0)
        store.flag_clear("t1", "point_create", now=T0)
        assert store.latest_flag_at("t1", "point_create") is None
        assert store.active_flag_episodes("t1") == []

    def test_flag_row_without_details_reports_null_not_a_guess(self):
        store = MemoryAbuseStore()
        store.record_event("t1", "flag", rule="point_create",
                           created_at=T0)  # pre-details row
        [ep] = store.active_flag_episodes("t1")
        assert ep["count"] is None
        assert ep["threshold"] is None
        assert ep["window_s"] is None
        assert ep["since"] == T0.isoformat()  # the one fact it does carry

    def test_rows_without_a_rule_are_ignored(self):
        """Breach traffic and the trigger's ``key_create`` rows carry no rule;
        they must never be folded into an episode (they are not one)."""
        store = MemoryAbuseStore()
        store.record_event("t1", "point_create", weight=900, created_at=T0)
        store.record_event("t1", "key_create", key_id="k", created_at=T0)
        store.record_event("t1", "auth_ip", country="US", created_at=T0)
        assert store.active_flag_episodes("t1") == []

    def test_unknown_org_is_empty_not_an_error(self):
        assert MemoryAbuseStore().active_flag_episodes("nobody") == []

    @pytest.mark.parametrize("sequence", [
        (),
        (("flag", 0),),
        (("flag", 0), ("clear", 60)),
        (("flag", 0), ("clear", 60), ("flag", 120)),
        (("flag", 0), ("flag", 10), ("clear", 20)),
        (("flag", 0), ("flag", 10), ("clear", 10)),
        (("clear", 0),),
        (("clear", 0), ("flag", 30)),
        (("flag", 0), ("clear", 60), ("clear", 90)),
    ])
    def test_fold_agrees_with_latest_flag_at(self, sequence):
        """The read and the DECISION path must not disagree about whether an
        episode is active — a divergence would have the operator read say
        "no reason" for an org the engine is actively staging, or invent one
        it has already cleared. Both are checked per flagging rule."""
        store = MemoryAbuseStore()
        for kind, minutes in sequence:
            when = T0 + timedelta(minutes=minutes)
            if kind == "flag":
                store.flag_org("t1", "point_create", {}, now=when)
            else:
                store.flag_clear("t1", "point_create", now=when)
        reported = {e["rule"] for e in store.active_flag_episodes("t1")}
        from tortoise.abuse import FLAGGING_RULES
        expected = {r for r in FLAGGING_RULES
                    if store.latest_flag_at("t1", r) is not None}
        assert reported == expected

    def test_every_episode_ending_site_walks_every_flagging_rule(self):
        """``flag_clear`` / ``unsuspend_org`` must end EVERY rule's episode:
        a rule that flags but was never cleared keeps the org-level chip on
        forever. Pinned against ``FLAGGING_RULES`` so adding a rule to the
        tuple is the single place that decides this — for the MEMORY store.
        The durable store's un-suspend is SQL and is guarded separately by
        ``test_durable_unsuspend_clears_every_flagging_rule``."""
        from tortoise.abuse import FLAGGING_RULES
        store = MemoryAbuseStore()
        for rule in FLAGGING_RULES:
            store.flag_org("t1", rule, {}, now=T0)
        assert len(store.active_flag_episodes("t1")) == len(FLAGGING_RULES)
        store.unsuspend_org("t1", now=T0 + timedelta(minutes=1))
        assert store.active_flag_episodes("t1") == []
        assert store.org_flagged_at("t1") is None

    def test_durable_unsuspend_clears_every_flagging_rule(self):
        """The SECOND, unavoidable copy of the rule set: the durable
        un-suspend is the plpgsql function ``abuse_unsuspend``, whose body
        writes the ``flag_clear`` rows itself — Python cannot inject
        ``FLAGGING_RULES`` into it.

        So adding a rule to the tuple without adding it to the LIVE definition
        would end the episode for ``MemoryAbuseStore`` (selfhost) and never for
        ``SupabaseAbuseStore`` (production): the org-level chip outliving its
        reason, which is the failure the tuple was introduced to prevent.

        The LIVE definition is the LAST ``CREATE ... FUNCTION
        public.abuse_unsuspend`` in filename order — supabase applies every
        migration in order and a later ``CREATE OR REPLACE`` replaces an
        earlier one. This function is already re-established once (``0015``
        for teams → ``20260915000001`` for orgs), so reading one hand-picked
        file would be wrong in BOTH directions (#4874 review P2): a forward
        migration that redefines it and drops a rule would stay green, and a
        correctly-updated forward migration would stay red while the failure
        message pointed at a SHIPPED file the append-only gate forbids editing.
        """
        from tortoise.abuse import FLAGGING_RULES
        path, body = _newest_abuse_unsuspend_definition(_MIGRATIONS)
        cleared = _flag_clear_rules(body)
        assert cleared, (f"no 'flag_clear' rows found in abuse_unsuspend in "
                         f"{path.name} — the guard's regex no longer matches "
                         "the SQL, so it could pass vacuously")
        assert cleared == set(FLAGGING_RULES), (
            "abuse_unsuspend clears a different rule set than "
            f"abuse.FLAGGING_RULES (SQL={sorted(cleared)} in {path.name} — the "
            f"NEWEST definition, which is what production runs; "
            f"Python={sorted(FLAGGING_RULES)}): a rule in one and not the "
            "other either keeps an episode open forever after an un-suspend "
            "or clears one that was never opened. Fix it with a FORWARD "
            "migration that redefines abuse_unsuspend — never by editing a "
            "migration already on main (the append-only gate rejects that)")

    def test_the_newest_definition_is_the_one_guarded(self, tmp_path):
        """#4874 review P2 (non-vacuity + both directions): the guard must
        read the NEWEST ``abuse_unsuspend`` definition, not one chosen file.

        A guard pinned to a single named migration is green in the wrong
        direction — a forward migration that redefines ``abuse_unsuspend`` and
        drops a rule leaves it passing while production drifts — and red in
        the wrong direction too, since the file it names is on ``main`` and the
        append-only gate forbids editing it.
        """
        old = tmp_path / "0015_abuse_events.sql"
        new = tmp_path / "20260915000001_tenancy_team_to_org.sql"
        old.write_text(
            "CREATE OR REPLACE FUNCTION public.abuse_unsuspend(p_team_id text)\n"
            "AS $$\nBEGIN\n"
            "    INSERT INTO public.abuse_events (team_id, event_type, rule)\n"
            "    VALUES (p_team_id, 'flag_clear', 'point_create'),\n"
            "           (p_team_id, 'flag_clear', 'key_create');\n"
            "END;\n$$;\n")
        new.write_text(
            "CREATE OR REPLACE FUNCTION public.abuse_unsuspend(p_org_id text)\n"
            "AS $$\nBEGIN\n"
            "    INSERT INTO public.abuse_events (org_id, event_type, rule)\n"
            "    VALUES (p_org_id, 'flag_clear', 'point_create');\n"
            "END;\n$$;\n")
        path, body = _newest_abuse_unsuspend_definition(tmp_path)
        assert path.name == new.name, (
            "the guard must read the definition production runs (the newest "
            f"migration), not an earlier one — got {path.name}")
        # Direction 1: a forward migration that DROPS a rule is caught. This is
        # the assertion a hardcoded-path guard cannot make: it would still see
        # both rules in the old file and stay green.
        cleared = _flag_clear_rules(body)
        assert cleared == {"point_create"}, cleared
        assert cleared != {"point_create", "key_create"}, (
            "a superseded definition's rule set must not satisfy the guard — "
            "that is the drift it exists to catch")
        # Direction 2: the reverse (forward migration adds the rule the old
        # file lacks) resolves green instead of red against a shipped file.
        new.write_text(
            "CREATE OR REPLACE FUNCTION public.abuse_unsuspend(p_org_id text)\n"
            "AS $$\nBEGIN\n"
            "    INSERT INTO public.abuse_events (org_id, event_type, rule)\n"
            "    VALUES (p_org_id, 'flag_clear', 'point_create'),\n"
            "           (p_org_id, 'flag_clear', 'key_create'),\n"
            "           (p_org_id, 'flag_clear', 'r3_new_rule');\n"
            "END;\n$$;\n")
        _path, body = _newest_abuse_unsuspend_definition(tmp_path)
        assert _flag_clear_rules(body) == {"point_create", "key_create",
                                           "r3_new_rule"}

    def test_a_migrations_dir_without_abuse_unsuspend_is_loud(self, tmp_path):
        """The guard must not pass vacuously if the function disappears from
        the migration tree (renamed, moved into a non-``.sql`` file, or the
        directory read wrong)."""
        (tmp_path / "0015_unrelated.sql").write_text(
            "CREATE OR REPLACE FUNCTION public.something_else()\n"
            "AS $$ BEGIN END; $$;\n")
        with pytest.raises(AssertionError,
                           match=r"defines public\.abuse_unsuspend"):
            _newest_abuse_unsuspend_definition(tmp_path)

    # ── Registry/selfhost: the durable source, not the in-process dict ──────

    @staticmethod
    def _registry():
        """A minimal stand-in for the registry graph: the two props
        ``GET /v1/team`` renders, plus existence."""
        nodes: dict[str, dict] = {}

        def write(org_id, field, value):
            nodes.setdefault(org_id, {"flagged_at": None,
                                      "suspended_at": None})[field] = value

        def read(org_id):
            node = nodes.get(org_id)
            if node is None:
                return {"found": False, "flagged_at": None,
                        "suspended_at": None}
            return {"found": True, **node}

        return nodes, write, read

    def test_restart_reads_the_durable_props_not_the_empty_dicts(self):
        """#4874 review P2: ``/v1/team`` reads the registry PROPS, and after a
        restart the in-process dicts are empty. A read built on the dicts
        answers ``active`` / ``suspended: false`` for an org whose chip says
        ``flagged`` / suspended — the exact contradiction the endpoint exists
        to prevent, rendered with no error.

        ``MemoryAbuseStore(registry_read=…)`` therefore answers from the same
        source ``/v1/team`` reads, and ``found`` makes a typo distinguishable
        from a clean org."""
        _nodes, write, read = self._registry()
        store = MemoryAbuseStore(registry_write=write, registry_read=read)
        store.flag_org("t1", "point_create", {"count": 6, "threshold": 5},
                       now=T0)
        store.suspend_org("t1", now=T0)
        assert store.org_flagged_at("t1") == T0
        assert store.org_suspended("t1") is True

        # A FRESH store is a process restart: same registry, no rows/dicts.
        restarted = MemoryAbuseStore(registry_write=write, registry_read=read)
        assert restarted.active_flag_episodes("t1") == []  # rows are volatile
        assert restarted.org_state("t1")["flagged_at"] == T0  # props are not
        assert restarted.org_state("t1")["suspended"] is True
        assert restarted.org_flagged_at("t1") == T0
        # A mistyped id is NOT a clean org.
        assert restarted.org_state("typo") == {
            "found": False, "flagged_at": None, "suspended": False}

    def test_no_registry_read_answers_from_the_dicts_and_admits_it(self):
        """Without a registry seam a bare in-process store still answers from
        its dicts (unchanged behaviour) but reports ``found: None`` — it
        genuinely cannot say whether an org exists, so nothing upstream reads
        a guess as an existence fact."""
        store = MemoryAbuseStore()
        store.flag_org("t1", "point_create", {}, now=T0)
        assert store.org_state("t1") == {
            "found": None, "flagged_at": T0, "suspended": False}


class TestSwitches:
    def test_kill_switch(self, monkeypatch, notified):
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 5000, now=T0) is None
        assert eng.evaluate_key_creates("t1", now=T0) is None
        assert store.rows == []

    def test_env_threshold_override(self, monkeypatch, notified):
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_THRESHOLD", "5")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 5, now=T0) is None
        assert eng.record_point_create("t1", 1, now=T0) == "flag"

    def test_empty_org_id_noop(self, notified):
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("", 9999, now=T0) is None
        assert store.rows == []


# ── #14687: R1 calibration (hysteresis, tier floor, payload cap) ───────────

class _TierStore(MemoryAbuseStore):
    """A store that also answers the org's tier allowance (#14687).

    The selfhost lane has no tier registry, so the base store answers ``None``
    there; this subclass is what a registry-backed deployment looks like at the
    seam the engine reads.
    """

    def __init__(self, allowance=None, raiser=False, registry_write=None,
                 registry_read=None):
        super().__init__(registry_write=registry_write,
                         registry_read=registry_read)
        self._allowance = allowance
        self._raiser = raiser
        self.allowance_reads = 0

    def org_allowance(self, org_id):
        self.allowance_reads += 1
        if self._raiser:
            raise RuntimeError("tier registry unreadable")
        return self._allowance


class TestR1Calibration:
    """#14687 — the R1 rate alert stops reporting our own telemetry as abuse.

    One rule (`point_create` SUM(weight) > level over a rolling hour) produced
    both customer alerts, fired on the fleet's own `session_capture` traffic, and
    re-opened on every window that dipped under the level. The measured finding
    is on the issue: no absolute constant separates the fleet from an attacker
    (this org's ordinary p90 is 1 050 units/hour; the only other org ever
    flagged peaked at 779).

    Every test here drives the REAL engine (``AbuseEngine.record_point_create``
    → ``_evaluate`` → the store). Nothing re-implements the rule: the window is
    the store's own rolling window (shortened per test so one evaluation sees one
    term), and the state changes are counted from the rows the engine writes.
    """

    #: The rows that ARE the alert's state transitions. `review_needed` is the
    #: stage-2 escalation of the SAME episode, so counting it would count the
    #: thing twice; `point_create` rows are the traffic being measured.
    _STATE_TYPES = (abuse.EVENT_FLAG, abuse.EVENT_FLAG_CLEAR)

    def _state_changes(self, store):
        return [r for r in store.rows if r["event_type"] in self._STATE_TYPES]

    def test_a_rate_in_the_band_neither_re_fires_nor_clears(self, notified,
                                                          monkeypatch):
        """THE defect, at the rule: a measurement under the fire level but
        above the clear level used to END the episode, so the next window over
        the level re-opened it — the oscillation that made yes/no noise out of a
        steady rate."""
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 700, now=T0) == "flag"
        # 400 units/hour: below the 500 fire level, above the 250 clear level.
        assert eng.record_point_create("t1", 400,
                                       now=T0 + timedelta(seconds=61)) == "breach"
        assert eng.record_point_create("t1", 300,
                                       now=T0 + timedelta(seconds=122)) == "breach"
        assert [r["event_type"] for r in self._state_changes(store)] == [
            abuse.EVENT_FLAG], (
            "the band wrote a transition — a rate measurement inside it must "
            "leave the episode exactly as it was")
        assert store.org_flagged_at("t1") is not None

    def test_a_drop_below_half_clears_and_a_return_re_fires(self, notified,
                                                           monkeypatch):
        """The other direction: hysteresis must not turn the alert PERMANENT.
        At or below 0.5× the level the episode ends, and crossing the level
        again is a new episode (a fresh notification, not a silent one)."""
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 700, now=T0) == "flag"
        # 400 is in the band: still the same episode (RED on the pre-#14687
        # engine, which cleared here).
        assert eng.record_point_create("t1", 400,
                                       now=T0 + timedelta(seconds=61)) == "breach"
        assert store.org_flagged_at("t1") is not None
        # 200 <= 0.5 × 500 → the rate really did stop.
        assert eng.record_point_create("t1", 200,
                                       now=T0 + timedelta(seconds=122)) is None
        assert store.org_flagged_at("t1") is None
        assert eng.record_point_create("t1", 700,
                                       now=T0 + timedelta(seconds=183)) == "flag"
        assert [r["event_type"] for r in self._state_changes(store)] == [
            abuse.EVENT_FLAG, abuse.EVENT_FLAG_CLEAR, abuse.EVENT_FLAG]

    def test_the_exact_state_change_count_on_an_oscillating_series(
            self, notified, monkeypatch):
        """The measured claim, as an exact number.

        The series alternates across the level the way the org's real traffic
        does (it sat above 500 in 55% of hours, and above 250 in nearly all).
        Without hysteresis each sub-threshold term ends the episode and the next
        one restarts it: **40 state changes** for these 40 evaluations. With the
        0.5× clear level not one term falls below 250, so the episode opens ONCE
        and never closes: **1 state change**.

        Asserting the exact count is the point — "fewer" would pass for an
        implementation that muted the detector entirely.
        """
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        series = [620, 430, 560, 470, 640, 300, 610, 480] * 5
        for i, units in enumerate(series):
            eng.record_point_create("t1", units,
                                    now=T0 + timedelta(seconds=61 * i))
        changes = self._state_changes(store)
        assert len(changes) == 1, (
            f"{len(changes)} state changes for one continuous episode: "
            f"{[r['event_type'] for r in changes]}")
        assert changes[0]["event_type"] == abuse.EVENT_FLAG

    def test_one_request_cannot_contribute_more_than_the_cap(self, notified):
        """#14687 item 5: the payload cap, independent of alerting.

        `len(conversation) + len(extracted)` is unbounded payload size, so ONE
        request could dominate the rolling window (and the ledger the meter
        itself is built on). The cap bounds the contribution at the single
        recording entry point every caller uses.
        """
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        cap = eng.point_request_cap()
        eng.record_point_create("t1", 10 ** 6, now=T0)
        recorded = [r for r in store.rows
                    if r["event_type"] == abuse.EVENT_POINT_CREATE]
        assert [r["weight"] for r in recorded] == [cap]
        assert store.window_sum("t1", abuse.EVENT_POINT_CREATE, 3600, T0) == cap

    def test_the_per_request_cap_is_the_turn_cap_twice(self):
        """The bound is DERIVED, and it is the ceiling of a TYPICAL capture — not a
        provable one. `MAX_SESSION_TURNS` caps the stored-turn term; the
        extracted term is capped PER TURN at `MAX_EXTRACTIONS_PER_TURN` (200),
        not per capture, so one 500-turn session can legitimately weigh far more
        than 1 000 and the cap deliberately clips it (``point_request_cap``'s
        own note says "the ceiling of a typical -- not a provable -- single
        capture", and `.env.example` says the same). ⛔ An earlier version of
        this docstring claimed BOTH terms were turn-capped and the bound was
        therefore the ceiling of a legitimate capture; only the conversation
        term is. Pinned so a future turn-cap change cannot leave the abuse cap
        describing an older product."""
        from tortoise.quota import MAX_SESSION_TURNS
        assert AbuseEngine(MemoryAbuseStore()).point_request_cap() == \
            2 * MAX_SESSION_TURNS

    def test_the_level_is_half_the_orgs_own_allowance(self, notified,
                                                     monkeypatch):
        """#14687 item 4: the tier-relative level.

        Measured: this org peaks at 3 001 units/hour, so a 500-unit level fires
        on ordinary traffic; and raising the constant cannot work, because the
        only other org ever flagged peaked at 779. Half of the org's OWN
        allowance is abnormal by its own plan and is what makes the alert's
        "if you need a higher limit, contact support" true.
        """
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = _TierStore(allowance=100_000)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 50_000
        # The fleet's measured peak (3 001 units/hour) is now silent…
        for _ in range(3):
            assert eng.record_point_create("t1", 1000, now=T0) is None
        assert store.org_flagged_at("t1") is None
        # …and half the tier allowance in one window is not. 51 × 1 000 units
        # = 51 000 > 50 000; at 50 000 the level is not yet crossed (strict >).
        for _ in range(47):
            eng.record_point_create("t1", 1000, now=T0 + timedelta(seconds=1))
        assert store.org_flagged_at("t1") is None, (
            "50 000 units is not ABOVE a 50 000 level")
        assert eng.record_point_create("t1", 1000,
                                       now=T0 + timedelta(seconds=1)) == "flag"

    def test_an_unreadable_allowance_keeps_the_absolute_level(self, notified):
        """Fail toward the SENSITIVE level on a COLD START: with no known floor
        the answer is the configured absolute level, never a fabricated
        allowance."""
        store = _TierStore(raiser=True)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 500
        assert eng.record_point_create("t1", 501, now=T0) == "flag"

    def test_a_failed_allowance_read_keeps_the_LAST_KNOWN_level(self, notified):
        """#14687 round-2 review (P1): a read failure must not LOWER the level.

        The first version answered 0 on any exception, so an expired cache + one
        failed ``organizations`` read collapsed a pro org's 25 000 level to the
        absolute 500 for as long as the reads failed — an org at 1 000 units/hour,
        correctly silent, started flagging AND clearing on every retry: the
        oscillation #14687 exists to remove, created by a store failure. A tier
        does not change because a read failed, so the last known floor is reused.
        """
        store = _TierStore(allowance=50_000)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 25_000
        store._raiser = True          # the read starts failing…
        # …and the 300 s TTL expires. EXPIRED, not deleted: the entry is still
        # there, which is the real shape (pruning only runs on insert).
        with eng._tier_lock:
            eng._tier_floor_cache["t1"] = (time.monotonic() - 1, 25_000)
        assert eng.point_threshold("t1") == 25_000, (
            "a failed read moved the level down to the absolute floor")
        assert eng.record_point_create("t1", 1000, now=T0) is None, (
            "a store failure increased alert volume")

    def test_a_failing_allowance_read_is_not_re_issued_per_request(self):
        """The read sits on the capture path on a table the abuse path did not
        touch before this change; during an outage one blocking read PER CAPTURE
        (on the MCP write path too) is a cost, so the failure is remembered for a
        short TTL."""
        store = _TierStore(allowance=50_000)
        eng = AbuseEngine(store)
        eng.point_threshold("t1")
        store._raiser = True
        eng._tier_floor_cache.clear()
        for _ in range(5):
            eng.point_threshold("t1")
        assert store.allowance_reads == 2, (
            f"the failure was re-read on every call: {store.allowance_reads} "
            "reads for 6 evaluations")

    def test_the_clear_ratio_one_is_the_documented_off_switch(self, notified,
                                                             monkeypatch):
        """#14687 round-2 review (P1): the knob must be able to say OFF.

        ``1.0`` means clear at the fire level — byte for byte the pre-#14687
        rule. It used to be REFUSED (falling back to 0.5, a setting nobody
        chose), while ``0.0`` — documented as the off switch — was in fact the
        stickiest possible latch (an episode clears only after a full window of
        literal zero traffic). Both are pinned here, in both directions.
        """
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        monkeypatch.setenv("TORTOISE_ABUSE_CLEAR_RATIO", "1.0")
        assert eng.clear_ratio() == 1.0
        assert eng.record_point_create("t1", 700, now=T0) == "flag"
        # 450 is under the fire level -> cleared, exactly as before #14687.
        assert eng.record_point_create("t1", 450,
                                       now=T0 + timedelta(seconds=61)) is None
        assert store.org_flagged_at("t1") is None
        # …and 0.0 is the STICKIEST setting, not the off switch.
        monkeypatch.setenv("TORTOISE_ABUSE_CLEAR_RATIO", "0.0")
        store2 = MemoryAbuseStore()
        eng2 = AbuseEngine(store2)
        assert eng2.record_point_create("t1", 700, now=T0) == "flag"
        for i in range(3):
            assert eng2.record_point_create(
                "t1", 1, now=T0 + timedelta(seconds=61 * (i + 1))) == "breach"
        assert store2.org_flagged_at("t1") is not None
        # An impossible ratio falls back to the shipped default.
        monkeypatch.setenv("TORTOISE_ABUSE_CLEAR_RATIO", "1.5")
        assert AbuseEngine(MemoryAbuseStore()).clear_ratio() == 0.5

    def test_a_zero_cap_cannot_silently_disable_the_rule(self, notified,
                                                        monkeypatch,
                                                        caplog):
        """#14687 round-2 review: ``CAP=0`` wrote a zero-weight row per capture
        and killed the rule with no warning anywhere — a deployment that looks
        configured. A non-positive cap is refused."""
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_REQUEST_CAP", "0")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.point_request_cap() == 1000
        assert eng.record_point_create("t1", 700, now=T0) == "flag"
        assert store.window_sum("t1", abuse.EVENT_POINT_CREATE, 3600, T0) == 700

    def test_the_band_releases_the_notification_claim(self, notified):
        """#14687 round-2 review (P1): the band must also RELEASE the in-process
        notification claim, like the clean window does.

        Sequence that bit: episode flagged → cleared OUT OF BAND (the
        `abuse_unsuspend` RPC, a manual `flag_clear`) → the next evaluation lands
        in the band. The claim stayed armed, so a genuine re-breach inside the
        remaining claim window wrote its row and NEVER notified ops — the same
        mute #3631 fixed, reached through the new early return.

        Staged on R2 (24h claim, 10 keys/24h, clears at 5): the band is the
        steady state there, so the claim window is 24 hours wide rather than one,

        and a re-breach inside it is the realistic case rather than a race.
        """
        key = abuse.EVENT_KEY_CREATE
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        for _ in range(11):
            store.record_event("t1", key, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"
        assert [c[0] for c in notified] == ["abuse_flag"]
        # The episode is cleared OUT OF BAND (no in-process caller), then the
        # next evaluation lands in the band: 8 keys, above the 5 clear level.
        store.record_event("t1", abuse.EVENT_FLAG_CLEAR, rule=key, created_at=T0)
        store.rows = [r for r in store.rows if r["event_type"] != key]
        for _ in range(8):
            store.record_event("t1", key, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) is None
        # A real re-breach INSIDE the same 24h claim window must page again.
        store.rows = [r for r in store.rows if r["event_type"] != key]
        for _ in range(11):
            store.record_event("t1", key, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"
        assert [c[0] for c in notified] == ["abuse_flag", "abuse_flag"], (
            "the band left the notification claim armed and muted the re-breach")

    def test_a_None_allowance_is_unknown_not_a_zero_tier(self, notified):
        """#14687 round-2 review (P1): `None` is this contract's word for
        "cannot answer" (a missing row, a NULL allowance, the selfhost lane).
        It used to become a floor of 0 AND be cached as a successful read for the
        full TTL, so a pro org that answered NULL once dropped to the absolute
        500 level and STAYED there through recovery."""
        store = _TierStore(allowance=50_000)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 25_000
        # An expired entry plus an "unknown" answer keeps the last KNOWN floor.
        store._allowance = None
        with eng._tier_lock:
            eng._tier_floor_cache["t1"] = (time.monotonic() - 1, 25_000)
        assert eng.point_threshold("t1") == 25_000, (
            "a NULL allowance erased a known tier")
        # A cold start with nothing known answers the configured absolute level.
        store2 = _TierStore(allowance=None)
        assert AbuseEngine(store2).point_threshold("t2") == 500

    def test_the_engine_RECORDS_whether_the_level_is_a_plan_limit(self, notified,
                                                                 monkeypatch):
        """#14687 round-3 review: the CONSUMER of `tier_relative` was pinned and
        the PRODUCER was not — and the producer is what decides whether the
        customer is told a limit exists. Pinned on the row the engine writes,
        and on the message that row renders as.

        #14687 round-4 review F3: until this row, the recording had NO assertion
        (the only `tier_relative` hit in the suite was a hand-built
        `_alert_dict` fixture that can drift from the engine), so both engine
        mutants — `tier_relative=False` always, and dropping the
        `details["tier_relative"] = True` write — survived the whole suite. The
        chain asserted here is engine → persisted row → rendered message.
        """
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        # A tier floor that contributes: 100 000 -> 50 000.
        store = _TierStore(allowance=100_000)
        eng = AbuseEngine(store)
        for _ in range(51):
            eng.record_point_create("t1", 1000, now=T0)
        flag = next(r for r in store.rows
                    if r["event_type"] == abuse.EVENT_FLAG)
        assert flag["details"]["tier_relative"] is True, flag["details"]
        assert flag["details"]["threshold"] == 50_000
        # The rendered message follows the RECORDED fact, and names the period
        # of the allowance the level is a share of (round-4 review F1): a bare
        # "this Organization's allowance" would read as a per-window allowance.
        rendered = abuse._alert_dict({"event_type": abuse.EVENT_FLAG,
                                     "details": flag["details"]})
        assert ("a share of this Organization's monthly write allowance"
                in rendered["message"]), rendered["message"]
        assert "measured against 1 minute of activity" in rendered["message"], (
            rendered["message"])
        assert rendered["details"]["tier_relative"] is True, rendered["details"]
        # A FLAG offers the keys route (nothing is a limit YET); the SUPPORT route
        # is the stage-2 row's, so drive the engine to stage 2 and read THAT row
        # rather than hand-building one — the route and the recorded fact must
        # come from the same evaluation. A small tier keeps the band reachable in
        # two captures (level = 0.5 x 2 000 = 1 000, band (500, 1 000]).
        store2 = _TierStore(allowance=2000)
        eng2 = AbuseEngine(store2)
        assert eng2.point_threshold("t2") == 1000
        eng2.record_point_create("t2", 1000, now=T0)
        assert eng2.record_point_create("t2", 1000, now=T0) == "flag"
        # Still inside the staging window (age < 60): a breach, not stage 2. This
        # row is also the CONTINUITY evidence the escalation below needs, and it
        # is placed half a second after the flag so it falls OUTSIDE the window
        # measured 61 s later (continuity is (flag_at, now - window_s]).
        assert eng2.record_point_create(
            "t2", 1000, now=T0 + timedelta(milliseconds=500)) == "breach"
        # A full window later, the only event inside the window lands INSIDE the
        # band (500, 1 000], so the episode neither fires nor clears.
        assert eng2.record_point_create("t2", 1000,
                                        now=T0 + timedelta(seconds=61)) == "breach"
        # …and crossing the level again ESCALATES the same sustained episode.
        assert eng2.record_point_create("t2", 1000,
                                        now=T0 + timedelta(seconds=120)) == "breach"
        review = next(r for r in store2.rows
                      if r["event_type"] == abuse.EVENT_REVIEW)
        assert review["details"]["tier_relative"] is True, review["details"]
        assert review["details"]["threshold"] == 1000, review["details"]
        review_rendered = abuse._alert_dict({"event_type": abuse.EVENT_REVIEW,
                                            "details": review["details"]})
        assert "monthly write allowance" in review_rendered["message"]
        assert "contact support@premiselabs.co" in review_rendered["message"], (
            review_rendered["message"])
        # …and the flags stay ABSENT (not False) when the level is the absolute
        # constant, so a selfhost deployment never advertises a plan limit it
        # does not have.
        store3 = MemoryAbuseStore()
        eng3 = AbuseEngine(store3)
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_THRESHOLD", "5")
        assert eng3.record_point_create("t1", 6, now=T0) == "flag"
        flag2 = next(r for r in store3.rows
                     if r["event_type"] == abuse.EVENT_FLAG)
        assert "tier_relative" not in flag2["details"], flag2["details"]
        row = abuse._alert_dict({"event_type": "flag",
                                 "details": flag2["details"]})
        assert "allowance" not in row["message"].lower(), row["message"]
        assert "review your API keys" in row["message"], row["message"]

    def test_the_allowance_clause_follows_the_ratio_knob(self, notified,
                                                        monkeypatch):
        """#14687 round-4 review F2: the copy once hardcoded "half" while
        `TORTOISE_ABUSE_TIER_FLOOR_RATIO` is a documented, supported knob, so at
        0.8 a pro org's 40 000 level was described as *half* its allowance — a
        false statement about the customer's own plan, on a security screen.

        Nothing in the suite made that clause vary, which is why it shipped. The
        two values below are the ones that falsify it: at 0.8 "half" is a lie,
        and at 0 the tier term is OFF so no allowance clause may appear at all.
        """
        monkeypatch.setenv("TORTOISE_ABUSE_TIER_FLOOR_RATIO", "0.8")
        store = _TierStore(allowance=50_000)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 40_000
        for _ in range(40):
            eng.record_point_create("t1", 1000, now=T0)
        assert eng.record_point_create("t1", 1, now=T0) == "flag"
        flag = next(r for r in store.rows
                    if r["event_type"] == abuse.EVENT_FLAG)
        assert flag["details"]["threshold"] == 40_000, flag["details"]
        assert flag["details"]["tier_relative"] is True, flag["details"]
        rendered = abuse._alert_dict({"event_type": abuse.EVENT_FLAG,
                                     "details": flag["details"]})
        assert "half" not in rendered["message"].lower(), rendered["message"]
        assert "monthly write allowance" in rendered["message"], (
            rendered["message"])

        # Ratio 0 disables the tier term: same store, same capture, absolute
        # level — and therefore no `tier_relative`, no allowance clause, and the
        # keys route.
        monkeypatch.setenv("TORTOISE_ABUSE_TIER_FLOOR_RATIO", "0")
        store0 = _TierStore(allowance=50_000)
        eng0 = AbuseEngine(store0)
        assert eng0.point_threshold("t1") == 500
        assert eng0.record_point_create("t1", 501, now=T0) == "flag"
        flag0 = next(r for r in store0.rows
                     if r["event_type"] == abuse.EVENT_FLAG)
        assert "tier_relative" not in flag0["details"], flag0["details"]
        rendered0 = abuse._alert_dict({"event_type": abuse.EVENT_FLAG,
                                      "details": flag0["details"]})
        assert "allowance" not in rendered0["message"].lower(), (
            rendered0["message"])
        assert "review your API keys" in rendered0["message"], (
            rendered0["message"])

    def test_a_band_dip_still_escalates_once(self, notified, monkeypatch):
        """#14687 round-2 review: the latch keeps the episode OPEN, so its age
        keeps accumulating and stage 2 becomes reachable across a band dip —
        where the old clear-and-refire reset the clock. That is what stage 2
        means (an episode a full window old, with continuity). ⛔ It does NOT
        fire once per episode: its claim is `_claim_notify(…, EVENT_REVIEW, now,
        window_s)`, which expires a WINDOW later, so the SAME open episode
        escalates once per window — `_evaluate`'s own note measures the
        oscillating series as "1 flag + 19 review". An earlier version of this
        docstring said "once per episode", which contradicts both the code and
        that note. What THIS test pins is narrower and still the point: a band
        dip does not reset the clock, so the escalation lands at all."""
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "60")
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        assert eng.record_point_create("t1", 700, now=T0) == "flag"
        # Inside the band: the episode stays open and gains age.
        assert eng.record_point_create("t1", 400,
                                       now=T0 + timedelta(seconds=61)) == "breach"
        # A crossing a full window later escalates the SAME episode — the age
        # accumulated across the dip, which the old clear-and-refire reset.
        eng.record_point_create("t1", 700, now=T0 + timedelta(seconds=122))
        stages = [r["event_type"] for r in store.rows
                  if r["event_type"] in (abuse.EVENT_FLAG, abuse.EVENT_REVIEW)]
        assert stages == [abuse.EVENT_FLAG, abuse.EVENT_REVIEW], stages

    def test_r2_clears_at_half_its_own_level(self, notified, monkeypatch):
        """#14687 round-2 review: `_evaluate` is shared, so the latch applies to
        the key-creation rule too — 10/24h now clears at 5. Pinned, and stated in
        ``.env.example``, so the R2 change is a decision rather than a side
        effect nobody looked at."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        # 11 key_create events in the window -> R2 fires.
        for _ in range(11):
            store.record_event("t1", abuse.EVENT_KEY_CREATE, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "flag"
        # 8 keys: under the 10 fire level, above the 5 clear level -> stays open.
        store.rows = [r for r in store.rows
                      if r["event_type"] != abuse.EVENT_KEY_CREATE]
        for _ in range(8):
            store.record_event("t1", abuse.EVENT_KEY_CREATE, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) == "breach"
        assert store.org_flagged_at("t1") is not None
        # 5 keys: at the clear level -> episode ends.
        store.rows = [r for r in store.rows
                      if r["event_type"] != abuse.EVENT_KEY_CREATE]
        for _ in range(5):
            store.record_event("t1", abuse.EVENT_KEY_CREATE, created_at=T0)
        assert eng.evaluate_key_creates("t1", now=T0) is None
        assert store.org_flagged_at("t1") is None

    def test_a_historical_row_still_names_what_was_measured(self):
        """#14687 round-2 review: rows written BEFORE the plumbing carry `rule`
        but no `surface`, and there are ~4 500 of them in production. The name is
        derived from the rule through the fixed customer-facing map, so an old
        alert reads as precisely as a new one — and the raw token still never
        reaches the payload."""
        row = abuse._alert_dict({"event_type": "flag", "details": {
            "rule": "point_create", "count": 2309, "threshold": 500,
            "window_s": 3600}})
        assert row["message"].startswith("Memory writes reached 2,309 units"), (
            row["message"])
        assert "rule" not in row["details"]
        assert "point_create" not in row["message"]
        # #14694 review P2: the SURFACE must travel in `details` too, derived
        # through the same fixed map. The dashboard keys a Dismiss/Snooze
        # decision on `details.surface`; without it the key falls back to the
        # MESSAGE, which now embeds the measured count (#14702) and changes every
        # window — so on a pre-plumbing row a dismissal stopped matching and the
        # alert came back with no explanation. Deriving it here fixes the ~4 500
        # historical rows as well as the message was already fixed.
        assert row["details"]["surface"] == "Memory writes", row["details"]
        # …and the derivation must not become a leak of the internal rule token.
        assert "rule" not in row["details"]
        assert "point_create" not in str(row["details"])

    def test_a_recorded_surface_wins_over_the_derived_one(self):
        """#14694 review residual: the derivation is a FALLBACK, not an override.

        `_customer_details` must keep a surface the row itself recorded. The
        dashboard keys a Dismiss/Snooze decision on `details.surface`, so
        replacing a recorded name with a re-derived one changes that key and
        evaporates the reader's dismissal — the exact failure the derivation
        closed for rows that carry no name at all, just for a different
        population.

        This needs its own row because today's only writer records the same name
        the map derives (`SupabaseAbuseStore.flag_org`), which is precisely what
        makes an unconditional derive-and-override invisible: the historical-row
        assertion above passes either way. Only a recorded name that DIFFERS from
        the rule's derivation tells the two implementations apart.
        """
        row = abuse._alert_dict({"event_type": "flag", "details": {
            "rule": "point_create", "surface": "Reads",
            "count": 12, "threshold": 5, "window_s": 60}})
        assert row["details"]["surface"] == "Reads", row["details"]
        # The recorded name travels to the prose too — one name, not two.
        assert row["message"].startswith("Reads reached 12 units"), row["message"]

    def test_the_allowance_read_is_cached_per_org(self, notified):
        """The read sits on the capture path, so it is cached; the cache is what
        makes a per-org level affordable at all."""
        store = _TierStore(allowance=2000)
        eng = AbuseEngine(store)
        assert eng.point_threshold("t1") == 1000
        assert eng.point_threshold("t1") == 1000
        assert store.allowance_reads == 1
        assert eng.point_threshold("t2") == 1000
        assert store.allowance_reads == 2, "the cache must be per ORG"


# ── R3: read velocity ───────────────────────────────────────────────────────

class TestReadVelocity:
    def test_per_key_breach_notifies_once(self, monkeypatch, notified):
        tr = ReadVelocityTracker()
        now = time.time()
        for i in range(100):
            assert tr.record_read("key1", "t1", now=now + i * 0.01) is None
        breach = tr.record_read("key1", "t1", now=now + 2)
        assert breach == ("key", "key1")
        assert [c[0] for c in notified] == ["abuse_read_velocity"]
        # key-scope breach still notifies the TEAM owner (org_id carried)
        assert notified[0][1]["org_id"] == "t1"
        # dedup: same window → no repeat notification, no repeat breach return
        assert tr.record_read("key1", "t1", now=now + 3) is None
        assert len(notified) == 1

    def test_team_fanout_breach(self, monkeypatch, notified):
        """Two keys under the per-key limit each, >100 together → team-level
        notification (multi-key fan-out detection)."""
        tr = ReadVelocityTracker()
        now = time.time()
        for i in range(60):
            assert tr.record_read("kA", "t1", now=now + i * 0.01) is None
        for i in range(40):  # 60 + 40 = 100 → still under
            assert tr.record_read("kB", "t1", now=now + i * 0.01) is None
        breach = tr.record_read("kB", "t1", now=now + 2)  # 101st team read
        assert breach == ("team", "t1")
        assert notified and notified[0][2]["scope"] == "team"

    def test_window_expiry(self, monkeypatch, notified):
        tr = ReadVelocityTracker()
        now = time.time()
        for i in range(100):  # noqa: B007
            tr.record_read("key1", "t1", now=now)
        # all 100 age out after the 300s window
        assert tr.record_read("key1", "t1", now=now + 301) is None

    def test_kill_switch(self, monkeypatch, notified):
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        tr = ReadVelocityTracker()
        now = time.time()
        for i in range(200):  # noqa: B007
            assert tr.record_read("key1", "t1", now=now) is None


# ── R8: signup velocity (in-memory, notify-only) ────────────────────────────

class TestSignupVelocity:
    def test_success_feed_breach_notifies_once(self, monkeypatch, notified):
        # P1-FIX-2: breach on >= — the success feed fires on the 2nd mint
        # ("IP consumed its entire allowance" = the designed review signal).
        tr = SignupVelocityTracker(threshold=2, window_s=3600)
        assert tr.record_signup("1.2.3.4", org_id="t1") is None
        breach = tr.record_signup("1.2.3.4", org_id="t2")  # 2nd mint = breach
        assert breach == ("ip", "1.2.3.4")
        assert [c[0] for c in notified] == ["abuse_signup_velocity"]
        assert len(notified) == 1
        # dedup: further mints in the same window do NOT re-notify
        tr.record_signup("1.2.3.4", org_id="t3")
        assert len(notified) == 1

    def test_window_expiry_rearms(self, monkeypatch, notified):
        tr = SignupVelocityTracker(threshold=2, window_s=60)
        for i in range(2):
            tr.record_signup("9.9.9.9", org_id=f"t{i}", now=1000.0 + i)
        assert len(notified) == 1
        # window expires → a fresh burst is a NEW episode (re-notify)
        for i in range(2):
            tr.record_signup("9.9.9.9", org_id=f"t{i}", now=2000.0 + i)
        assert len(notified) == 2

    def test_block_path_same_episode(self, monkeypatch, notified):
        # P1-FIX-2: success breach (2nd mint) + 429 block dedup to ONE email
        # per (ip, window) — same dedup key, never two.
        tr = SignupVelocityTracker(threshold=2, window_s=3600)
        tr.record_signup("1.2.3.4", org_id="t1")
        tr.record_signup("1.2.3.4", org_id="t2")   # success breach → notify
        tr.record_block("1.2.3.4")                    # 429 path → dedup'd
        tr.record_block("1.2.3.4")
        assert len(notified) == 1

    def test_kill_switch(self, monkeypatch, notified):
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        tr = SignupVelocityTracker(threshold=1, window_s=3600)
        assert tr.record_signup("1.2.3.4", org_id="t1") is None

    def test_memory_bound(self, monkeypatch, notified):
        # #5492: the store is bounded at 10,000 entries; a flood past the cap
        # reclaims stale heads (O(1)) and refuses a new id while the store is
        # full of ACTIVE ones — 10,100 feeds never exceed the cap.
        tr = SignupVelocityTracker(threshold=1000, window_s=3600)
        base = 1_000_000.0
        for i in range(10_100):
            now = base - 7200 if i < 200 else base  # first 200 stale (>window)
            tr.record_signup(f"10.{(i // 250) % 250}.{i % 250}", org_id=f"t{i}", now=now)
        assert len(tr._by_ip) == 10_000
        # the stale head entries were reclaimed to admit the newest ids …
        assert "10.0.0" not in tr._by_ip
        # … while live entries survive, and a post-window feed still lands.
        assert "10.40.99" in tr._by_ip
        tr.record_signup("10.99.99.99", org_id="t-late", now=base + 3600)
        assert "10.99.99.99" in tr._by_ip
        assert len(tr._by_ip) <= 10_000


# ── #5492: bounded velocity stores (shared #3124/#5518 capacity policy) ─────

class TestVelocityStoresBounded:
    """The velocity tracker stores hold at most 10 000 entries and reclaim
    INACTIVE ids head-first in O(1); without this a fresh-id flood grew the
    store without bound and rebuilt it on every request."""

    def test_read_tracker_bounds_an_active_flood_and_reclaims_inactive(self):
        tr = ReadVelocityTracker(threshold=1_000_000, window_s=300)
        now = 1_000_000.0
        for i in range(10_200):
            tr.record_read(f"k{i}", f"o{i}", now=now)
        assert len(tr._by_key) == 10_000
        assert len(tr._by_org) == 10_000
        # A new id at a store full of ACTIVE ids is refused (no growth) …
        tr.record_read("k-late", "o-late", now=now)
        assert "k-late" not in tr._by_key
        assert len(tr._by_key) == 10_000
        # … and one window later the inactive head is reclaimed for the new
        # id while the store stays bounded at the cap.
        tr.record_read("k-late", "o-late", now=now + 300)
        assert "k-late" in tr._by_key
        assert "k0" not in tr._by_key
        assert "o-late" in tr._by_org
        assert "o0" not in tr._by_org
        assert len(tr._by_key) <= 10_000
        assert len(tr._by_org) <= 10_000

    def test_ip_trackers_bound_an_active_flood_and_reclaim_inactive(self):
        for cls, feed in (
            (SignupVelocityTracker, "record_signup"),
            (RecoveryVelocityTracker, "record"),
        ):
            tr = cls(threshold=10**9, window_s=3600)
            base = 1_000_000.0
            for i in range(10_100):
                ip = f"10.0.{i // 250}.{i % 250}"
                getattr(tr, feed)(ip, org_id=f"t{i}", now=base)
            assert len(tr._by_ip) == 10_000, cls.__name__
            getattr(tr, feed)("10.9.9.9", org_id="t-late", now=base + 3600)
            assert "10.9.9.9" in tr._by_ip, cls.__name__
            assert len(tr._by_ip) == 10_000, cls.__name__


# ── R4: geo ─────────────────────────────────────────────────────────────────

class TestGeo:
    def test_resolve_country_header(self):
        assert resolve_country({"cf-ipcountry": "us"}) == "US"
        assert resolve_country({"other": "x"}) is None
        assert resolve_country(None) is None
        assert resolve_country({"cf-ipcountry": ""}) is None

    def test_new_country_notifies_once(self, monkeypatch, notified):
        store = MemoryAbuseStore()
        assert check_new_country("t1", "US", store) is True
        assert [c[0] for c in notified] == ["abuse_new_ip"]
        assert store.seen_countries("t1") == {"US"}
        assert check_new_country("t1", "US", store) is False
        assert len(notified) == 1
        assert check_new_country("t1", "DE", store) is True
        assert len(notified) == 2

    def test_geo_fail_open_without_country(self, notified):
        store = MemoryAbuseStore()
        assert check_new_country("t1", None, store) is False
        assert notified == []

    def test_seen_cache_ttl_refresh(self, monkeypatch, notified):
        """After TTL expiry the durable store is re-consulted (a restart or
        a new worker never re-notifies countries already on record)."""
        store = MemoryAbuseStore()
        store.record_event("t1", "auth_ip", country="US")
        reset_geo_cache()
        assert check_new_country("t1", "US", store) is False
        assert notified == []


class TestGeoLockDoesNotSpanTheStoreRoundTrip:
    """#10720: ``_GEO_LOCK`` must NOT be held across the durable lookup.

    The seen-countries lookup is a PostgREST round trip and the lock is
    PROCESS-GLOBAL (``abuse._GEO_LOCK``), while BOTH per-request hooks ride the
    SAME ``abuse`` offload pool (4 workers): REST through
    ``hosted_api._telemetry_hook_off_loop`` and `/mcp` through
    ``mcp_auth.OrgResolutionMiddleware.dispatch``. A lock spanning the network
    call therefore lets ONE surface's cold tenant park every worker the OTHER
    surface's hooks are queued on — the residual #10618 explicitly did not
    cover.

    The discriminator is a second org: a cold-cache lookup for ``other-org``
    must complete WHILE ``slow-org`` is still inside its store call. On the
    pre-#10720 shape that second lookup blocks on the process-global lock until
    the first is released, so the bounded wait below expires.
    """

    def test_a_slow_cold_lookup_does_not_block_another_org(self, notified):
        import threading

        release = threading.Event()
        entered = threading.Event()

        class _SlowStore(MemoryAbuseStore):
            released = False  # set by the slow branch; asserted in the body

            def seen_countries(self, org_id: str) -> set[str]:
                if org_id == "slow-org":
                    entered.set()
                    # ⛔ NOT an assert: ``_geo_seen_set`` wraps this call in
                    # ``except Exception: return None`` (fail-open), so an
                    # AssertionError raised HERE would be swallowed as a miss
                    # and the test would then pass/fail for an unrelated
                    # reason. Record the outcome; assert it in the test body.
                    self.released = release.wait(30)
                return super().seen_countries(org_id)

        store = _SlowStore()
        reset_geo_cache()
        slow = threading.Thread(
            target=check_new_country, args=("slow-org", "US", store),
            daemon=True)
        slow.start()
        try:
            assert entered.wait(10), "the slow cold lookup never started"
            done = threading.Event()
            answer: dict = {}

            def _other() -> None:
                answer["value"] = check_new_country("other-org", "DE", store)
                done.set()

            other = threading.Thread(target=_other, daemon=True)
            other.start()
            answered = done.wait(5.0)
            assert answered, (
                "a cold-cache geo lookup for a SECOND org did not complete "
                "within 5 s while the first org was inside its store call — "
                "_GEO_LOCK is held across the PostgREST round trip, so one "
                "surface's cold tenant parks every worker the other "
                "surface's per-request hooks ride (#10720)")
            assert answer["value"] is True, answer
        finally:
            release.set()
            slow.join(30)
        assert store.released, (
            "the slow lookup was never released within 30 s — harness defect, "
            "so this run measured nothing")


# ── Signal set (delta 14) ───────────────────────────────────────────────────

class TestSignalSet:
    def test_signal_semantics(self):
        assert not is_suspended_signal("t1")
        mark_suspended("t1")
        assert is_suspended_signal("t1")
        clear_suspended("t1")
        assert not is_suspended_signal("t1")
        mark_suspended("")  # empty team id never marks
        assert not is_suspended_signal("")


# ── FakeControlPlane migration-0015 emulation (delta 9) ────────────────────

class TestFakeTrigger:
    def _provision(self, fake, org_id, lookup):
        fake.rpc("provision_team", {
            "p_user_id": None, "p_identity": f"id-{lookup[:6]}",
            "p_org_id": org_id, "p_org_name": org_id,
            "p_api_key": f"tt_{lookup}", "p_key_hash": "kh",
            "p_lookup_hash": lookup, "p_graph_name": f"org_{org_id}",
            "p_email": f"{lookup}@x.co", "p_key_prefix": org_id[:8],
        })

    def test_provision_records_key_create(self):
        fake = FakeControlPlane()
        self._provision(fake, "t1", "aaaa1111")
        events = [r for r in fake.tables["abuse_events"]
                  if r["event_type"] == "key_create"]
        assert len(events) == 1 and events[0]["org_id"] == "t1"

    def test_reprovision_no_duplicate_event(self):
        fake = FakeControlPlane()
        self._provision(fake, "t1", "aaaa1111")
        self._provision(fake, "t1", "aaaa1111")  # ON CONFLICT DO NOTHING
        events = [r for r in fake.tables["abuse_events"]
                  if r["event_type"] == "key_create"]
        assert len(events) == 1

    def test_bootstrap_mints_excluded(self):
        fake = FakeControlPlane()
        fake.query("api_keys", method="POST", json_body={
            "id": "k1", "org_id": "t1", "created_via": "bootstrap"})
        assert fake.tables.get("abuse_events", []) == []
        fake.query("api_keys", method="POST", json_body={
            "id": "k2", "org_id": "t1", "created_via": "recovery"})
        events = [r for r in fake.tables["abuse_events"]
                  if r["event_type"] == "key_create"]
        assert len(events) == 1

    def test_suspend_rpc_toggles_state(self):
        fake = FakeControlPlane().seed("organizations", [{"id": "t1", "tier": "free"}])
        fake.rpc("abuse_suspend", {"p_org_id": "t1"})
        assert fake.tables["organizations"][0]["suspended_at"] is not None
        fake.rpc("abuse_unsuspend", {"p_org_id": "t1"})
        assert fake.tables["organizations"][0]["suspended_at"] is None
        assert fake.tables["organizations"][0].get("flagged_at") is None

    def test_supabase_store_over_fake(self):
        """SupabaseAbuseStore window_sum/flag/suspend over the fake plane."""
        from tortoise.abuse import SupabaseAbuseStore
        fake = FakeControlPlane().seed("organizations", [{"id": "t1", "tier": "free"}])
        store = SupabaseAbuseStore(fake)
        store.record_event("t1", "point_create", weight=300)
        store.record_event("t1", "point_create", weight=201)
        assert store.window_sum("t1", "point_create", 3600) == 501
        store.flag_org("t1", "point_create", {"count": 501})
        assert store.org_flagged_at("t1") is not None
        store.suspend_org("t1")
        assert store.org_suspended("t1")
        store.unsuspend_org("t1")
        assert not store.org_suspended("t1")
        alerts = store.recent_alerts("t1")
        assert alerts and alerts[0]["type"] in ("suspend", "flag")


# ── PostgREST order dialect at the store's call sites (#4037) ──────────────

class TestAbuseOrderParam:
    """#4037: ``SupabaseAbuseStore`` transmitted ``order="-created_at"``, which
    PostgREST rejects (``PGRST100`` / HTTP 400). Every consumer of these reads
    is fail-soft, so the 400 was swallowed — Stage-2 suspension never ran and
    ``/v1/team/alerts`` was permanently empty. The only coverage was over
    ``FakeControlPlane``, which implemented the SAME invalid ``-col`` dialect:
    the double was the mask, not the guard."""

    class _CapturingCP:
        def __init__(self):
            self.orders: list[str | None] = []

        def query(self, table, **kw):
            self.orders.append(kw.get("order"))
            # A row so `latest_flag_at` proceeds to its SECOND (newest-clear)
            # read — the early `if not rows: return None` would otherwise skip
            # that site, leaving it unpinned.
            return [{"created_at": "2026-01-01T00:00:00+00:00"}]

    def test_abuse_store_sends_the_postgrest_order_dialect(self):
        """Pin the transmitted ``order`` at the store's three descending
        sites. REDs per site when any is reverted to ``-created_at`` — the
        wire-param assertion a fake-based test could never make.

        #10156 added a FOURTH read to ``recent_alerts`` — the acknowledgement
        read. Round 3 gave it an ORDER as well (review nit: an unordered,
        unbounded `alert_ack` read relies on PostgREST's silent `max_rows` to
        stay finite, and if the bound ever bites it must bite on the OLDEST
        acknowledgement — an ack that falls out of the read reappears as a
        current row). So all four reads now carry an order, and the pin says so.
        """
        from tortoise.abuse import SupabaseAbuseStore
        cp = self._CapturingCP()
        store = SupabaseAbuseStore(cp)
        store.latest_flag_at("t1", "point_create")  # newest flag + newest clear
        store.recent_alerts("t1")
        assert cp.orders == ["created_at.desc"] * 4, cp.orders
        assert not any(o and o.startswith("-") for o in cp.orders)

    def test_captured_abuse_order_is_accepted_by_the_fake(self):
        """Oracle cross-check (#4037): feed the CAPTURED wire string into the
        real ``FakeControlPlane`` and require (a) no raise and (b)
        newest-first. This is what ties the double's semantics to the
        client's wire form; a lane that changes production to a spelling the
        double rejects reds here."""
        from tests.fake_control_plane import FakeControlPlane
        from tortoise.abuse import SupabaseAbuseStore
        cp = self._CapturingCP()
        store = SupabaseAbuseStore(cp)
        store.latest_flag_at("t1", "point_create")
        store.recent_alerts("t1")

        fake = FakeControlPlane(tables={"abuse_events": [
            {"org_id": "t1", "event_type": "flag", "rule": "point_create",
             "created_at": "2026-01-01T00:00:00+00:00"},
            {"org_id": "t1", "event_type": "flag", "rule": "point_create",
             "created_at": "2026-03-01T00:00:00+00:00"},
        ]})
        # Every read #10156 makes is now ORDERED, including the acknowledgement
        # read (round 3 gave it `created_at.desc` + a bound, so a cut can only
        # ever drop the OLDEST acknowledgement). So this oracle cross-checks all
        # four wire strings — nothing is excluded from it any more, which is
        # strictly stronger than the count-pinned exclusion it replaces.
        assert None not in cp.orders, cp.orders
        for order in cp.orders:
            rows = fake.query("abuse_events", select=["created_at"],
                              order=order)
            assert rows, order
            assert rows[0]["created_at"] == "2026-03-01T00:00:00+00:00", order


# ── #3631: alert volume is bounded and gated on persistence ─────────────

class _FlagWriteFailingStore(MemoryAbuseStore):
    """flag_org always fails — the 2026-09-14 storm mechanism: the flag is
    never persisted, so latest_flag_at can never observe it."""

    def __init__(self):
        super().__init__()
        self.flag_attempts = 0

    def flag_org(self, org_id, rule, details=None, now=None):
        self.flag_attempts += 1
        raise RuntimeError("flag write failed")


class _FlakyFlagStore(MemoryAbuseStore):
    """flag_org fails for the first ``fail_times`` attempts, then works."""

    def __init__(self, fail_times):
        super().__init__()
        self.remaining = fail_times

    def flag_org(self, org_id, rule, details=None, now=None):
        if self.remaining > 0:
            self.remaining -= 1
            raise RuntimeError("flag write failed")
        super().flag_org(org_id, rule, details, now=now)


class _BlindReadStore(MemoryAbuseStore):
    """flag_org persists, but latest_flag_at ALWAYS raises — a write-healthy,
    read-blind store (read outage)."""

    def latest_flag_at(self, org_id, rule):
        raise RuntimeError("flag read failed")


class _StaleNoneStore(MemoryAbuseStore):
    """flag_org persists, but latest_flag_at always returns a stale ``None``
    (replica lag) — the issue's other named mechanism, and the case a
    raise-only guard used to miss."""

    def latest_flag_at(self, org_id, rule):
        return None


class _FlagClearFailingStore(MemoryAbuseStore):
    """`flag_clear` always raises — the episode-end write fails."""

    def flag_clear(self, org_id, rule, now=None):
        raise RuntimeError("clear write failed")


class _FakeResendResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"id": "msg_1"}


class TestFlagNotificationBudget:
    """#3631 (a)/(b): repeated evaluations of one episode cannot alert
    repeatedly, and a flag that was not persisted alerts at all."""

    def test_storm_in_one_window_notifies_once(self, notified):
        """Durable-path regression guard: with a healthy store the anchor
        itself bounds the alert (this is pre-existing behaviour, kept so a
        future change to _evaluate cannot silently reintroduce the storm)."""
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)
        for i in range(40):
            eng.record_point_create("t1", 100,
                                    now=T0 + timedelta(seconds=30 * (i + 1)))
        assert [c[0] for c in notified].count("abuse_flag") == 1

    def test_read_blind_store_does_not_refire_per_evaluation(self, notified):
        """(a): with the durable anchor unreadable, repeated evaluations of
        ONE episode must not alert per evaluation."""
        eng = AbuseEngine(_BlindReadStore())
        for i in range(50):
            eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=i))
        assert [c[0] for c in notified] == ["abuse_flag"]

    def test_stale_none_read_does_not_refire_per_evaluation(self, notified):
        """(a): a read that returns a stale ``None`` (replica lag — no
        exception) must be bounded exactly like a raising read. A guard
        conditioned on the read RAISING missed this and stormed."""
        eng = AbuseEngine(_StaleNoneStore())
        for i in range(50):
            eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=i))
        assert [c[0] for c in notified] == ["abuse_flag"]

    def test_claim_prune_respects_each_entrys_window(self):
        """R1 (1h) and R2 (24h) share the dedup map: a flood of expired
        short-window claims must not evict a still-live long-window claim."""
        eng = AbuseEngine(MemoryAbuseStore())
        now = T0
        eng._last_notified[("o", "key_create", "flag")] = now + timedelta(hours=24)
        for i in range(10_001):  # exceed the threshold; all already expired
            eng._last_notified[("o", f"r{i}", "flag")] = now - timedelta(seconds=1)
        assert eng._claim_notify("o", "point_create", "flag", now, 3600) is True
        # the 24h entry survived its own expiry, not the 1h caller's window
        assert ("o", "key_create", "flag") in eng._last_notified

    def test_new_episode_after_clean_window_alerts_again(self, notified):
        """The claim is per-EPISODE, not a wall-clock cooldown. A heavy event
        early plus a small one inside the window flags LATE, so the flag's
        claim outlives the window in which the heavy event ages out: a clean
        evaluation then ends the episode and the claim must be RELEASED, or the
        next (new) burst 1s later would be durably flagged but silent."""
        eng = AbuseEngine(MemoryAbuseStore())
        eng.record_point_create("t1", 500, now=T0)                    # no flag
        assert eng.record_point_create(
            "t1", 1, now=T0 + timedelta(seconds=3000)) == "flag"       # claim→3600s
        assert [c[0] for c in notified].count("abuse_flag") == 1
        # +3601: the 500-weight event ages out → clean → episode ends
        assert eng.record_point_create(
            "t1", 1, now=T0 + timedelta(seconds=3601)) is None
        # new burst 1s later is INSIDE the old claim's window, but a NEW episode
        assert eng.record_point_create(
            "t1", 501, now=T0 + timedelta(seconds=3602)) == "flag"
        assert [c[0] for c in notified].count("abuse_flag") == 2

    def test_clean_window_does_not_release_when_episode_end_fails(self):
        """A failed `flag_clear` must NOT re-arm the alert budget — a store
        failure must reduce alert volume, never increase it (#3631)."""
        store = _FlagClearFailingStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)          # flag + claim
        assert ("t1", "point_create", "flag") in eng._last_notified
        # the window is clean, but the episode-end write fails → no release
        assert eng.record_point_create(
            "t1", 1, now=T0 + timedelta(seconds=3601)) is None
        assert ("t1", "point_create", "flag") in eng._last_notified

    def test_no_notification_when_flag_not_persisted(self, notified):
        """(b): a store write failure emits ZERO abuse alerts — the pre-fix
        swallow notified on every evaluation (401 alerts in 3h)."""
        store = _FlagWriteFailingStore()
        eng = AbuseEngine(store)
        for i in range(20):
            eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=i))
        assert notified == []
        assert store.flag_attempts == 20  # the flag path WAS reached 20 times

    def test_notification_resumes_once_write_recovers(self, notified):
        """(b): suppressing while the write is broken must NOT permanently
        mute the alert — recovery resumes it exactly once."""
        store = _FlakyFlagStore(fail_times=3)
        eng = AbuseEngine(store)
        for i in range(3):
            eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=i))
        assert notified == []
        eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=3))
        assert [c[0] for c in notified] == ["abuse_flag"]
        assert store.latest_flag_at("t1", "point_create") is not None

    def test_review_alert_not_repeated_each_evaluation(self, notified):
        """(a): the stage-2 alert is bounded per window too — a sustained
        breach re-evaluates on every request.

        #5425: stage 2 now raises a human-review alert in place of the
        automatic suspend; the once-per-window budget is unchanged.
        """
        store = MemoryAbuseStore()
        eng = AbuseEngine(store)
        eng.record_point_create("t1", 501, now=T0)
        eng.record_point_create("t1", 501, now=T0 + timedelta(minutes=30))
        assert eng.record_point_create(
            "t1", 501, now=T0 + timedelta(minutes=90)) == "breach"
        for i in range(5):
            eng.record_point_create(
                "t1", 501, now=T0 + timedelta(minutes=91 + i))
        assert [c[0] for c in notified].count("abuse_review_needed") == 1
        assert [c[0] for c in notified].count("abuse_suspended") == 0


class TestAbuseStormDoesNotStarveTransactional:
    def test_invite_send_succeeds_during_abuse_storm(self, monkeypatch):
        """(c): the abuse path never consumes the Resend budget, so a storm
        cannot starve a transactional invite/OTP send."""
        import tortoise.notify as notify_mod
        from tortoise import email_notify as en

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
        monkeypatch.setenv("RESEND_API_KEY", "re_test")
        monkeypatch.delenv("RESEND_SEND_BUDGET_DAILY", raising=False)
        monkeypatch.delenv("RESEND_SEND_BUDGET_MONTHLY", raising=False)
        monkeypatch.setattr(notify_mod, "_skip_logged", set())
        monkeypatch.setattr(en, "_skip_logged", set())
        # monkeypatch (not bare assignment) so the budget globals are restored.
        monkeypatch.setattr(en, "_send_counts_day", 0)
        monkeypatch.setattr(en, "_send_counts_month", 0)
        monkeypatch.setattr(en, "_send_counts_day_period", "")
        monkeypatch.setattr(en, "_send_counts_month_period", "")

        telegram_sent: list[str] = []
        # Real notify_abuse (Telegram-only, #3639) — only the transport faked.
        monkeypatch.setattr(
            notify_mod, "telegram_send",
            lambda bot, chat, text, **k: telegram_sent.append(text))
        # The sync Resend path notify.py would use if the abuse leg were ever
        # restored: it must stay untouched for the whole storm.
        abuse_resend: list[str] = []
        monkeypatch.setattr(
            notify_mod.httpx, "post",
            lambda url, **kw: abuse_resend.append(url))

        eng = AbuseEngine(_StaleNoneStore())
        for i in range(60):
            eng.record_point_create("t1", 501, now=T0 + timedelta(seconds=i))
        assert len(telegram_sent) == 1  # bounded storm — not 60
        assert abuse_resend == [], "the abuse path must never touch Resend"

        posts: list[str] = []

        async def fake_post(self, url, **kwargs):
            posts.append(url)
            return _FakeResendResponse()

        monkeypatch.setattr(en.httpx.AsyncClient, "post", fake_post)

        async def _main():
            en.send_invite_email("Acme", "invitee@example.com", "member",
                                 "tok", "inv_1")
            await asyncio.sleep(0.05)
            if en._pending_email_tasks:
                await asyncio.wait(list(en._pending_email_tasks), timeout=1.0)

        asyncio.run(_main())
        assert posts == [en.RESEND_URL]
        assert en._send_counts_day == 1


# ── notify_abuse (Task 4) ───────────────────────────────────────────────────

class TestNotifyAbuse:
    def test_telegram_only_never_calls_resend(self, monkeypatch):
        """#3639: any Resend call from the abuse path is a regression.

        The abuse path is uncounted by the Resend send budget, so an email leg
        here can starve the transactional quota (401 abuse_flag emails in 3h
        drove two consecutive days to a reported 200% of the daily cap).
        """
        import tortoise.notify as notify

        resend_calls: list[tuple] = []
        monkeypatch.setattr(notify, "_send_resend",
                            lambda *a, **k: resend_calls.append(a))
        telegram_sent: list[str] = []
        monkeypatch.setattr(notify, "telegram_send",
                            lambda bot, chat, text, **k: telegram_sent.append(text))
        monkeypatch.setenv("RESEND_API_KEY", "re_test")
        monkeypatch.setenv("BILLING_NOTIFY_TO", "ops@premiselabs.co")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABCsecret")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "551595722")
        notify._skip_logged.clear()

        # every org shape (email set / NULL / absent) must behave identically.
        # #14407: three DIFFERENT subjects, because the delivery is now bounded
        # to one message per (kind, subject) per episode — three calls for ONE
        # org would (correctly) be one message, so distinct orgs are what this
        # test needs to prove the Resend-free property over three deliveries.
        for org in ({"org_id": "t1", "email": "owner@x.co"},
                    {"org_id": "t2", "email": None},
                    {"org_id": "t3"}):
            notify.notify_abuse("abuse_flag", org,
                                {"rule": "point_create", "count": 2826,
                                 "threshold": 500, "window_s": 3600})

        assert resend_calls == [], "abuse must never consume the Resend quota"
        assert len(telegram_sent) == 3
        assert all("abuse_flag" in t and "point_create" in t for t in telegram_sent)

    def test_never_raises_on_telegram_failure(self, monkeypatch):
        import tortoise.notify as notify

        def boom(*a, **k):
            raise RuntimeError("telegram down")

        monkeypatch.setattr(notify, "telegram_send", boom)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABCsecret")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "551595722")
        notify._skip_logged.clear()
        # Telegram is the ONLY channel now, so its failure must still not
        # propagate into the caller's request path.
        notify.notify_abuse("abuse_suspended", {"org_id": "t1"}, {"rule": "point_create"})

    def test_unknown_kind_ignored(self, monkeypatch):
        import tortoise.notify as notify
        resend_calls: list[tuple] = []
        telegram_calls: list[tuple] = []
        monkeypatch.setattr(notify, "_send_resend", lambda *a: resend_calls.append(a))
        monkeypatch.setattr(notify, "telegram_send", lambda *a, **k: telegram_calls.append(a))
        monkeypatch.setenv("RESEND_API_KEY", "re_test")
        monkeypatch.setenv("BILLING_NOTIFY_TO", "ops@x.co")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABCsecret")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "551595722")
        notify._skip_logged.clear()
        notify.notify_abuse("not_a_kind", {"org_id": "t1"}, {})
        assert resend_calls == []
        assert telegram_calls == []


# ── CLI SUSPENDED parse (Task 9) ────────────────────────────────────────────

class TestCliSuspendedParse:
    def test_parse_suspended_detail(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from tortoise.__main__ import _suspended_info
        body = json.dumps({"detail": {"code": "SUSPENDED",
                                      "message": "Team suspended.",
                                      "appeal_url": "https://x/appeal"}})
        info = _suspended_info(body)
        assert info is not None
        msg, url = info
        assert "Team suspended." in msg and url == "https://x/appeal"

    def test_parse_other_bodies(self):
        from tortoise.__main__ import _suspended_info
        assert _suspended_info(json.dumps({"detail": "Forbidden"})) is None
        assert _suspended_info(json.dumps({"detail": {"code": "OTHER"}})) is None
        assert _suspended_info("not json at all") is None
        assert _suspended_info("") is None


# ── Turnstile siteverify (Task 7) ───────────────────────────────────────────

class TestTurnstile:
    def test_fail_open_when_secret_unset(self, monkeypatch):
        import tortoise.hosted_api as ha
        monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
        called = []
        monkeypatch.setattr("httpx.post", lambda *a, **k: called.append(1))
        assert asyncio.run(ha._verify_turnstile(None, None)) is True
        assert called == []  # no siteverify call without a secret

    def test_fail_closed_on_missing_token(self, monkeypatch):
        import tortoise.hosted_api as ha
        monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sec")
        assert asyncio.run(ha._verify_turnstile(None, "1.2.3.4")) is False
        assert asyncio.run(ha._verify_turnstile("", "1.2.3.4")) is False

    def test_siteverify_success_and_failure(self, monkeypatch):
        import tortoise.hosted_api as ha
        monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sec")

        class Resp:
            def __init__(self, payload):
                self._p = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._p

        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: Resp({"success": True}))
        assert asyncio.run(ha._verify_turnstile("tok", None)) is True
        monkeypatch.setattr("httpx.post",
                            lambda *a, **k: Resp({"success": False}))
        assert asyncio.run(ha._verify_turnstile("tok", None)) is False

    def test_fail_closed_on_network_error(self, monkeypatch):
        import tortoise.hosted_api as ha
        monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sec")

        def boom(*a, **k):
            raise OSError("unreachable")

        monkeypatch.setattr("httpx.post", boom)
        assert asyncio.run(ha._verify_turnstile("tok", None)) is False


# ── #4872: the enforcement decision path's failures are observable ──────────

class _FaultStore:
    """A ``MemoryAbuseStore`` with a method forced to raise (#4872).

    ``tests/fake_control_plane.FakeControlPlane`` has no ``rpc()`` fault
    injector (``fail_query`` covers ``query()`` only, and nothing in this file
    guards against an unfired fault), so a store call must be faulted at the
    store method to reach the engine's handlers.

    ``times=None`` (the default) faults the method PERMANENTLY. ``times=1``
    faults it ONCE and then delegates to the real store — which is what lets a
    test observe what a failed call LEFT BEHIND (both "toward suspension" lanes
    are about retained state, not about the one return value) and still
    evaluate the same rule again. A permanent fault would still be firing on
    that follow-up, so the follow-up would fail for a reason unrelated to the
    retained state the test pins — a false RED, not a vacuous pass.
    """

    class _Boom(Exception):
        pass

    def __init__(self, method: str, message: str = "postgrest: PGRST202",
                 times: int | None = None):
        self._inner = MemoryAbuseStore()
        self._method = method
        self._exc = self._Boom(message)
        self._times = times
        self._fired = 0

    def __getattr__(self, name):
        if name == self._method:
            def boom(*_a, **_k):
                if self._times is not None and self._fired >= self._times:
                    return getattr(self._inner, name)(*_a, **_k)
                self._fired += 1
                raise self._exc
            return boom
        return getattr(self._inner, name)


class _RecordingOperatorStore:
    """Records ``(kind, subject, detail)`` from the operator-alert seam."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def open_incident_state(self, kind, org_id="", detail=None):
        self.calls.append((kind, org_id, dict(detail or {})))
        return OpenOutcome.FILED


@pytest.fixture
def operator_store(monkeypatch):
    """Install a recording store on ``operator_alert.alert_store``.

    The autouse ``tests/conftest.py::_operator_alert_isolation`` sets this seam
    to ``lambda: None``, so a dispatch test that does NOT patch it in-body
    passes VACUOUSLY. Every test below that asserts on a dispatch uses this.
    """
    store = _RecordingOperatorStore()
    monkeypatch.setattr(oa, "alert_store", lambda: store)
    return store


def _armed_org(store, org_id):
    """Seed one stage-2-eligible org: an old flag + continuity + a fresh breach.

    Flag 2h ago (> the 1h window), a continuity event inside the band, and a
    501-weight event in the current window. ``window_sum`` = 501 over the T0
    window (the T0-1h event sits exactly on the cutoff and is excluded).
    """
    store.record_event(org_id, abuse.EVENT_FLAG, rule=abuse.EVENT_POINT_CREATE,
                       created_at=T0 - timedelta(hours=2))
    store.record_event(org_id, abuse.EVENT_POINT_CREATE, weight=501,
                       created_at=T0)
    store.record_event(org_id, abuse.EVENT_POINT_CREATE, weight=1,
                       created_at=T0 - timedelta(hours=1))


class TestDecisionPathObservability:
    """#4872: every swallow on ``_evaluate``/``_flag`` reports to the operator.

    The mutation detector is ``_detail``: reverting a ``report_abuse_decision_
    fault(...)`` call leaves ``store.calls == []`` and REDs the lane's test.
    """

    def _engine(self, method: str,
                times: int | None = None) -> tuple[_FaultStore, AbuseEngine]:
        fs = _FaultStore(method, times=times)
        return fs, AbuseEngine(fs)

    def _detail(self, store: _RecordingOperatorStore) -> tuple[str, str, dict]:
        assert oa.join_operator_alerts() == 0
        assert len(store.calls) == 1, store.calls
        return store.calls[0]

    def test_window_sum_failure_reports_and_returns_none(self, operator_store):
        _fs, eng = self._engine("window_sum")
        assert eng._evaluate("org-1", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) is None
        kind, subject, detail = self._detail(operator_store)
        assert kind == oa.ABUSE_DECISION_FAULT_KIND
        assert subject == ""
        assert detail == {"lane": "window_sum", "error_type": "_Boom",
                          "rule": abuse.EVENT_POINT_CREATE,
                          "subject_org": "org-1", "fallback": "return_none"}

    def test_clean_window_episode_failure_reports(self, operator_store):
        _fs, eng = self._engine("latest_flag_at")
        # total 0 <= 500 → clean branch → the episode-end guard read raises
        assert eng._evaluate("org-2", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) is None
        _kind, _subject, detail = self._detail(operator_store)
        assert detail["lane"] == "clean_window_episode_end"
        assert detail["fallback"] == "return_none"

    def test_clean_window_guard_read_fault_leaves_the_episode_armed(
            self, operator_store):
        """The guard-read half of ``clean_window_episode_end``'s TOWARD lane.

        A failure here must NOT end the episode, and the fact asserted is the
        RETAINED STATE — the stale anchor survives and a later over-threshold
        evaluation on the SAME rule still suspends — not the lane token alone
        (which ``DECISION_FAULT_LANES`` restates back at itself). The fault is
        ONE-SHOT for exactly that reason: the follow-up evaluation must be able
        to read the anchor the failed call left behind.
        """
        fs, eng = self._engine("latest_flag_at", times=1)
        fs._inner.flag_org("org-12", abuse.EVENT_POINT_CREATE,
                           now=T0 - timedelta(hours=2))
        # Clean window (no point_create event) → the episode-end GUARD READ raises
        assert eng._evaluate("org-12", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) is None
        _kind, _subject, detail = self._detail(operator_store)
        assert detail["lane"] == "clean_window_episode_end"
        assert fs._inner.latest_flag_at(
            "org-12", abuse.EVENT_POINT_CREATE) is not None  # anchor SURVIVED
        # Independent fact: the surviving anchor is load-bearing — a LATER
        # over-threshold evaluation on the same rule still reaches STAGE 2
        # (a re-flag would return "flag"). #5425: stage 2 alerts, never suspends.
        fs._inner.record_event("org-12", abuse.EVENT_POINT_CREATE, weight=501,
                               created_at=T0)
        fs._inner.record_event("org-12", abuse.EVENT_POINT_CREATE, weight=1,
                               created_at=T0 - timedelta(hours=1))
        assert eng._evaluate("org-12", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"
        assert fs._inner.org_suspended("org-12") is False

    def test_clean_window_clear_write_fault_leaves_the_episode_armed(
            self, operator_store):
        """The clear-WRITE half of the lane — the sub-case no test exercised.

        The pre-existing ``test_clean_window_episode_failure_reports`` faults
        the guard READ with NO flag seeded, so the clear write is unreachable.
        Here a flag IS seeded, so the clean branch reaches the write, the write
        raises, and the episode must stay ARMED: the return is ``None``, the
        anchor survives, and a later over-threshold evaluation still suspends.
        """
        fs, eng = self._engine("flag_clear")
        fs._inner.flag_org("org-13", abuse.EVENT_POINT_CREATE,
                           now=T0 - timedelta(hours=2))
        assert fs._inner.latest_flag_at(
            "org-13", abuse.EVENT_POINT_CREATE) is not None
        # Clean window → guard read succeeds → the CLEAR WRITE raises
        assert eng._evaluate("org-13", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) is None
        _kind, _subject, detail = self._detail(operator_store)
        assert detail["lane"] == "clean_window_episode_end"
        assert fs._inner.latest_flag_at(
            "org-13", abuse.EVENT_POINT_CREATE) is not None  # anchor SURVIVED
        fs._inner.record_event("org-13", abuse.EVENT_POINT_CREATE, weight=501,
                               created_at=T0)
        fs._inner.record_event("org-13", abuse.EVENT_POINT_CREATE, weight=1,
                               created_at=T0 - timedelta(hours=1))
        assert eng._evaluate("org-13", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"
        assert fs._inner.org_suspended("org-13") is False

    def test_anchor_read_failure_reflags_and_reports(self, operator_store):
        fs, eng = self._engine("latest_flag_at")
        fs._inner.record_event("org-3", abuse.EVENT_POINT_CREATE, weight=501,
                               created_at=T0)
        assert eng._evaluate("org-3", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "flag"
        _kind, _subject, detail = self._detail(operator_store)
        assert detail["lane"] == "latest_flag_at"
        assert detail["fallback"] == "reflag"
        assert fs._inner.org_flagged_at("org-3") is not None  # re-flag landed

    def test_continuity_read_failure_still_proceeds_to_the_escalation(
            self, operator_store):
        """The one lane that fails TOWARD the escalation (``continuity_true``).

        #5425: the escalation is now a human-review alert rather than an
        irreversible suspension, so this lane is no longer "fails toward the
        irreversible action" — but the fail-DIRECTION is unchanged and is
        still what the assertion pins.
        """
        fs, eng = self._engine("rule_event_between")
        _armed_org(fs._inner, "org-4")
        assert eng._evaluate("org-4", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"
        _kind, _subject, detail = self._detail(operator_store)
        assert detail["lane"] == "rule_event_between"
        assert detail["fallback"] == "continuity_true"
        assert fs._inner.org_suspended("org-4") is False
        assert [r for r in fs._inner.rows
                if r["event_type"] == abuse.EVENT_REVIEW] != []

    def test_stage_two_never_calls_suspend_org(self, operator_store):
        """#5425: the engine has NO automatic suspension path.

        ``_FaultStore("suspend_org")`` RAISES if the engine ever calls
        ``store.suspend_org``. An armed org evaluated at stage 2 therefore
        proves the deletion by ABSENCE: the lane never fires, no fault is
        reported, and the account is left alone for a human to review.
        """
        fs, eng = self._engine("suspend_org")
        _armed_org(fs._inner, "org-5")
        assert eng._evaluate("org-5", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"
        assert operator_store.calls == []        # the suspend lane never fired
        assert oa.join_operator_alerts() == 0
        assert fs._inner.org_suspended("org-5") is False
        assert is_suspended_signal("org-5") is False
        assert [r for r in fs._inner.rows
                if r["event_type"] == abuse.EVENT_SUSPEND] == []
        # ...but the human signal DID fire — that is the whole replacement.
        assert [r for r in fs._inner.rows
                if r["event_type"] == abuse.EVENT_REVIEW] != []

    def test_flag_write_failure_reports(self, operator_store):
        fs, eng = self._engine("flag_org")
        fs._inner.record_event("org-6", abuse.EVENT_POINT_CREATE, weight=501,
                               created_at=T0)
        assert eng._evaluate("org-6", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "flag"
        kind, _subject, detail = self._detail(operator_store)
        assert kind == oa.ABUSE_ENFORCEMENT_FAULT_KIND
        assert detail["lane"] == "flag_org"
        assert detail["fallback"] == "return_flag"

    def test_one_incident_for_a_shared_substrate_fault(self, operator_store):
        """Two orgs, one cause → ONE platform incident, not N per-org."""
        fs = _FaultStore("window_sum")
        eng = AbuseEngine(fs)
        eng._evaluate("org-a", abuse.EVENT_POINT_CREATE, 500, 3600, T0)
        eng._evaluate("org-b", abuse.EVENT_POINT_CREATE, 500, 3600, T0)
        assert oa.join_operator_alerts() == 0
        assert len(operator_store.calls) == 1
        kind, subject, detail = operator_store.calls[0]
        assert kind == oa.ABUSE_DECISION_FAULT_KIND
        assert subject == ""                      # platform sentinel
        assert detail["subject_org"] == "org-a"   # first org: evidence, not scope

    def test_report_never_raises_when_the_alert_plane_raises(
            self, monkeypatch):
        fs, eng = self._engine("rule_event_between")
        _armed_org(fs._inner, "org-7")

        def raising_operator(*_a, **_k):
            raise RuntimeError("alert plane down")

        monkeypatch.setattr(oa, "alert_operator", raising_operator)
        assert eng._evaluate("org-7", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"
        assert fs._inner.org_suspended("org-7") is False

    def test_report_never_raises_when_store_resolution_fails(
            self, monkeypatch):
        fs, eng = self._engine("rule_event_between")
        _armed_org(fs._inner, "org-8")

        def raising_store():
            raise RuntimeError("no alert channel")

        monkeypatch.setattr(oa, "alert_store", raising_store)
        assert eng._evaluate("org-8", abuse.EVENT_POINT_CREATE,
                             500, 3600, T0) == "breach"

    def test_detail_never_carries_the_exception_message(self, operator_store):
        leak = "SENTINEL-LEAK-TOKEN"
        fs = _FaultStore("window_sum", leak)
        eng = AbuseEngine(fs)
        eng._evaluate("org-9", abuse.EVENT_POINT_CREATE, 500, 3600, T0)
        assert oa.join_operator_alerts() == 0
        assert len(operator_store.calls) == 1
        detail = operator_store.calls[0][2]
        assert leak not in json.dumps(detail)
        assert detail["error_type"] == "_Boom"

    def test_error_record_is_the_residual_without_an_alert_channel(
            self, caplog, monkeypatch):
        monkeypatch.setattr(oa, "alert_store", lambda: None)
        fs, eng = self._engine("rule_event_between")
        _armed_org(fs._inner, "org-10")
        with caplog.at_level(logging.ERROR, logger="tortoise.abuse"):
            assert eng._evaluate("org-10", abuse.EVENT_POINT_CREATE,
                                 500, 3600, T0) == "breach"
        errors = [r.getMessage() for r in caplog.records
                  if r.levelno == logging.ERROR]
        assert any("rule_event_between" in m and "#4872" in m for m in errors)
        # the record names the RESOLVED kind, not a generic "DECISION FAULT"
        assert any("kind=ABUSE_DECISION_FAULT" in m for m in errors)

    def test_traceback_is_bounded_but_the_record_keeps_firing(
            self, caplog, monkeypatch):
        """#4872 amplification guard: the stack is bounded, the residual is not."""
        monkeypatch.setattr(oa, "alert_store", lambda: None)
        abuse._fault_traceback_at.clear()
        try:
            _fs, eng = self._engine("window_sum")
            with caplog.at_level(logging.ERROR, logger="tortoise.abuse"):
                for _ in range(3):
                    eng._evaluate("org-11", abuse.EVENT_POINT_CREATE,
                                  500, 3600, T0)
            errors = [r for r in caplog.records
                      if r.levelno == logging.ERROR]
            assert len(errors) == 3          # every occurrence is still recorded
            assert sum(1 for r in errors if r.exc_info) == 1  # stack once
            assert all("kind=ABUSE_DECISION_FAULT" in r.getMessage()
                       for r in errors)
        finally:
            abuse._fault_traceback_at.clear()

    def test_traceback_window_boundary(self):
        """The gate's window and its per-lane keying, at the exact boundary.

        Exercises the ``now`` seam directly, so the 60s constant is pinned by
        value instead of by "the dict was cleared".
        """
        abuse._fault_traceback_at.clear()
        try:
            assert abuse._fault_traceback_due("window_sum", now=100.0) is True
            assert abuse._fault_traceback_due("window_sum",
                                              now=159.99) is False
            assert abuse._fault_traceback_due("window_sum", now=160.0) is True
            # keyed PER LANE: another lane is not suppressed by this one
            assert abuse._fault_traceback_due("flag_org", now=100.5) is True
        finally:
            abuse._fault_traceback_at.clear()

    def test_lane_inventory_matches_the_declared_kinds(self):
        kinds = {kind for kind, _fb in abuse.DECISION_FAULT_LANES.values()}
        assert kinds == {oa.ABUSE_DECISION_FAULT_KIND,
                         oa.ABUSE_ENFORCEMENT_FAULT_KIND}
        assert abuse._UNKNOWN_LANE_KIND in kinds

    @staticmethod
    def _method(tree, name):
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        raise AssertionError(name)

    def test_declared_lanes_match_the_source_call_sites(self):
        """Completeness fence: no swallow on the decision path is unwired.

        Two independent assertions: (1) EVERY ``except`` handler inside
        ``AbuseEngine._evaluate``/``_flag`` calls ``report_abuse_decision_fault``
        — so an ADDED uninstrumented swallow REDs, which is the defect #4872 is
        about; (2) the emitted lane tokens equal ``DECISION_FAULT_LANES``
        exactly once each — so a renamed token REDs.
        """
        src = Path(abuse.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        emitted: list[str] = []
        unwired: list[str] = []
        for fn in ("_evaluate", "_flag"):
            for node in ast.walk(self._method(tree, fn)):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == "report_abuse_decision_fault"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)):
                    emitted.append(node.args[0].value)
                if isinstance(node, ast.ExceptHandler) and not any(
                        isinstance(c, ast.Call)
                        and isinstance(c.func, ast.Name)
                        and c.func.id == "report_abuse_decision_fault"
                        for c in ast.walk(node)):
                    unwired.append(f"{fn}:{node.lineno}")
                # `with contextlib.suppress(Exception):` is the evasion FORM
                # of the same swallow, and `contextlib` is used in this very
                # module — so a try/except-only fence would leave the
                # "every swallow is wired" claim false.
                if isinstance(node, ast.With) and any(
                        isinstance(item.context_expr, ast.Call)
                        and ((isinstance(item.context_expr.func, ast.Attribute)
                              and item.context_expr.func.attr == "suppress")
                             or (isinstance(item.context_expr.func, ast.Name)
                                 and item.context_expr.func.id == "suppress"))
                        for item in node.items):
                    unwired.append(f"{fn}:{node.lineno} (contextlib.suppress)")
        assert unwired == [], (
            "uninstrumented swallow on the abuse decision path: "
            + ", ".join(unwired))
        assert sorted(emitted) == sorted(abuse.DECISION_FAULT_LANES)
        assert len(emitted) == len(set(emitted))  # each lane wired exactly once
        # the four superseded debug swallows are gone from the source
        for dead in ("abuse window_sum failed", "abuse flag_clear failed",
                     "abuse suspend_team failed", "abuse flag_team failed"):
            assert dead not in src, dead


# ── #5493: rate-limit WINDOW knobs must never fail OPEN ────────────────────
#
# `_int_env` returns the parsed int for a digit string, so `TORTOISE_*_WINDOW_S=0`
# reaches a limiter as ``window_s=0``. The sliding-window test is
# ``now - t < window_s``: with 0 (or a negative) it is NEVER true, and the two
# limiter families then lose protection in two different shapes:
#   * hosted bucket limiter — prune THEN compare: the bucket is emptied on
#     every request, ``len(bucket) >= limit`` is never reached, and every
#     request is allowed, forever;
#   * in-process velocity trackers — prune, append, THEN compare: the bucket
#     collapses to this request's sample, so for the configured thresholds (>1)
#     the breach signal never fires, silently disabled.
# The window knobs therefore read through ``_window_env`` (default-fallback + a
# once-per-misconfig warning naming the variable). The THRESHOLD/limit knobs
# keep ``_int_env`` on purpose — a non-positive threshold is a legitimate
# fail-CLOSED deny-all (``len(bucket) >= 0`` is always true), so the floor
# belongs to the windows alone.

_ROOT = Path(__file__).resolve().parent.parent

# EVERY env-tunable rate-limit window knob in the product, with its default.
# A new window knob must be added here — test_every_window_site_is_covered
# fails until it is, so a site cannot be added unfloored (or floored-but-untested).
_WINDOW_KNOBS = [
    ("TORTOISE_ABUSE_POINT_WINDOW_S", 3600),
    ("TORTOISE_ABUSE_KEY_WINDOW_S", 86400),
    ("TORTOISE_ABUSE_READ_WINDOW_S", 300),
    ("TORTOISE_ABUSE_SIGNUP_WINDOW_S", 86400),
    ("TORTOISE_ABUSE_RECOVER_WINDOW_S", 86400),
    ("TORTOISE_SIGNUP_IP_WINDOW_S", 86400),
    ("TORTOISE_RECOVER_IP_WINDOW_S", 86400),
    ("TORTOISE_RECOVER_TOKEN_WINDOW_S", 3600),
    ("TORTOISE_INVITE_ACCEPT_TOKEN_WINDOW_S", 900),
    ("TORTOISE_INVITE_ACCEPT_IP_WINDOW_S", 3600),
    ("TORTOISE_INVITE_ACCEPT_GLOBAL_WINDOW_S", 3600),
    ("TORTOISE_INVITE_OTP_TOKEN_WINDOW_S", 900),
    ("TORTOISE_INVITE_OTP_IP_WINDOW_S", 3600),
    ("TORTOISE_INVITE_OTP_GLOBAL_WINDOW_S", 3600),
    ("TORTOISE_INVITE_RESEND_WINDOW_S", 86400),
    ("TORTOISE_CLAIM_WINDOW_S", 86400),
    # #14415: the batch drain's two `_S`-suffixed cadence knobs. They are window
    # shaped by the `_S` heuristic (a zero-length window re-drives the leftover
    # set on every tick / re-scans every tenant on every pass), so they read
    # through `_window_env` and are registered here with the defaults the code
    # ships — `TORTOISE_BATCH_RESCAN_S` defaults to the batch reclaim window.
    ("TORTOISE_BATCH_RETRY_S", 60),
    ("TORTOISE_BATCH_RESCAN_S", 900),
]

_WINDOW_FILES = ("tortoise/abuse.py", "tortoise/hosted_api.py")

# Product-wide scan (P2-1): the guard must NOT be a hardcoded file pair, or a
# window knob added in a new module ships unfloored. Reproduce the RED with a
# GENUINELY NEW module — `tortoise/window_probe_mut.py` holding `from
# tortoise.abuse import _int_env` + `_int_env("TORTOISE_MUT3_WINDOW_S", 900)`:
# `test_no_window_is_read_with_int_env` fails. Do NOT cite a LIVE module, as
# this comment used to (`tortoise/operator_alert.py`): it is tracked and
# imported at module scope by THIS test file, so a probe there raises at import
# and ERRORs the whole guard module instead of producing that RED.
# `_WINDOW_ENV_CALL` finds the floored accessor; `_INT_ENV_CALL` finds the raw
# one. `_WINDOWISH_NAME` is the naming heuristic: a var is window-shaped if it
# says WINDOW, or follows the `_S` seconds-suffix the window knobs use — so a
# knob "named without WINDOW" (`..._INTERVAL_S`, the other measured blind spot)
# is caught too.
_WINDOW_ENV_CALL = re.compile(r'_window_env\(\s*"([A-Z][A-Z0-9_]*)"')
_INT_ENV_CALL = re.compile(r'_int_env\(\s*"([A-Z][A-Z0-9_]*)"')
_WINDOWISH_NAME = re.compile(r"WINDOW|_S$")


def _tortoise_sources() -> list[Path]:
    """Every Python module in the product — the guard's true scope."""
    return sorted((_ROOT / "tortoise").rglob("*.py"))


class _FakeReq:
    """Minimal Starlette-Request stand-in: the limiters read only
    ``request.state.client_ip`` and ``request.client.host``."""

    class _Client:
        def __init__(self, host):
            self.host = host

    class _State:
        client_ip = None

    def __init__(self, host="1.2.3.4"):
        self.client = self._Client(host)
        self.state = self._State()


class _BucketRecorder:
    """Stands in for ``_check_ip_bucket_rate_limit`` and records the
    ``window_s`` each limiter family actually passes it."""

    def __init__(self):
        self.calls = []

    async def __call__(self, request, **kwargs):
        self.calls.append(kwargs)


class TestWindowFloor:
    """The accessor itself (#5493)."""

    @pytest.mark.parametrize("name,default", _WINDOW_KNOBS)
    def test_zero_window_falls_back_to_default_and_warns(
            self, name, default, monkeypatch, caplog):
        monkeypatch.setenv(name, "0")
        with caplog.at_level(logging.WARNING, logger="tortoise.abuse"):
            got = abuse._window_env(name, default)
        assert got == default and got > 0
        assert name in caplog.text  # the operator is told which knob was ignored

    def test_misconfig_warns_once_per_setting_not_per_read(
            self, monkeypatch, caplog):
        """#5493 review P2-3: the warning is per distinct MISCONFIG, not per
        READ. `TORTOISE_ABUSE_READ_WINDOW_S=0` read 1000x must emit ONE record
        — these accessors are request hot paths (the unauthenticated signup
        limiter re-reads its window 2-3x/request), so an unlatched warning lets
        traffic drive arbitrary log volume while the misconfig stands."""
        monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "0")
        with caplog.at_level(logging.WARNING, logger="tortoise.abuse"):
            for _ in range(1000):
                assert abuse._window_env(
                    "TORTOISE_ABUSE_READ_WINDOW_S", 300) == 300
        records = [r for r in caplog.records if "is not a valid rate-limit"
                   in r.getMessage()]
        assert len(records) == 1, (
            f"expected 1 warning for 1000 reads, got {len(records)}")

    def test_warn_latch_is_keyed_on_the_distinct_value(self, monkeypatch,
                                                       caplog):
        """A second DISTINCT misconfiguration is still surfaced — the latch is
        keyed on (name, raw value), not the name alone."""
        monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "0")
        with caplog.at_level(logging.WARNING, logger="tortoise.abuse"):
            abuse._window_env("TORTOISE_ABUSE_READ_WINDOW_S", 300)
            abuse._window_env("TORTOISE_ABUSE_READ_WINDOW_S", 300)
            monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "00")
            abuse._window_env("TORTOISE_ABUSE_READ_WINDOW_S", 300)
        records = [r for r in caplog.records if "is not a valid rate-limit"
                   in r.getMessage()]
        assert len(records) == 2, [r.getMessage() for r in records]

    @pytest.mark.parametrize("name,default", _WINDOW_KNOBS)
    def test_negative_window_falls_back_to_default_and_warns(
            self, name, default, monkeypatch, caplog):
        # `_int_env`'s isdigit() gate already treats a negative as unset; this
        # pins that the floor never turns "-1" into a positive-looking clamp —
        # and (#5493 review P2-1) that the operator is TOLD, rather than left
        # with the silent fallback the `.env.example` promise had claimed was
        # gone.
        monkeypatch.setenv(name, "-1")
        with caplog.at_level(logging.WARNING, logger="tortoise.abuse"):
            got = abuse._window_env(name, default)
        assert got == default and got > 0
        assert name in caplog.text

    def test_negative_window_warns_once_per_distinct_value(
            self, monkeypatch, caplog):
        """P2-1: a NEGATIVE window must warn (it used to fall back silently)
        and must share the SAME `(name, raw)` latch as the zero case — 1
        record for N reads, while a second distinct negative still warns."""
        monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "-7")
        with caplog.at_level(logging.WARNING, logger="tortoise.abuse"):
            for _ in range(50):
                assert abuse._window_env(
                    "TORTOISE_ABUSE_READ_WINDOW_S", 300) == 300
            monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "-8")
            assert abuse._window_env(
                "TORTOISE_ABUSE_READ_WINDOW_S", 300) == 300
        records = [r for r in caplog.records if "is not a valid rate-limit"
                   in r.getMessage()]
        assert len(records) == 2, [r.getMessage() for r in records]

    @pytest.mark.parametrize("name,default", _WINDOW_KNOBS)
    def test_positive_window_is_honoured(self, name, default, monkeypatch):
        monkeypatch.setenv(name, "17")
        assert abuse._window_env(name, default) == 17

    def test_unset_window_uses_default(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_ABUSE_READ_WINDOW_S", raising=False)
        assert abuse._window_env("TORTOISE_ABUSE_READ_WINDOW_S", 300) == 300

    def test_non_positive_default_cannot_reintroduce_zero(self, monkeypatch):
        # Defence in depth: even a caller who passes a non-positive default
        # cannot get a zero window back out of the accessor.
        monkeypatch.setenv("TORTOISE_X_WINDOW_S", "0")
        assert abuse._window_env("TORTOISE_X_WINDOW_S", 0) == 1

    def test_no_window_is_read_with_int_env(self):
        """No window-shaped env knob may be read with the UNFLOORED
        `_int_env`, anywhere in the product. Scans `tortoise/**/*.py` (not a
        hardcoded pair) using the WINDOW + `_S`-suffix heuristic, so it
        catches BOTH measured blind spots: a knob named without WINDOW
        (`..._INTERVAL_S`) and a knob added in a new module."""
        bad = []
        for path in _tortoise_sources():
            rel = str(path.relative_to(_ROOT))
            src = path.read_text(encoding="utf-8")
            for name in _INT_ENV_CALL.findall(src):
                if _WINDOWISH_NAME.search(name):
                    bad.append(f"{rel}: {name}")
        assert bad == [], (
            "window-shaped env read via the UNFLOORED _int_env: "
            + ", ".join(bad))

    def test_every_window_site_is_covered(self):
        """Every `_window_env` site in the PRODUCT must be listed in
        `_WINDOW_KNOBS`, and every module that reads a window through it must
        be a registered `_WINDOW_FILES` entry — so a new window knob (or a new
        module holding one) fails this test until it is floored AND listed."""
        found: set[str] = set()
        modules: set[str] = set()
        for path in _tortoise_sources():
            rel = str(path.relative_to(_ROOT))
            src = path.read_text(encoding="utf-8")
            found |= set(_WINDOW_ENV_CALL.findall(src))
            if "_window_env(" in src:
                modules.add(rel)
        assert found == {n for n, _ in _WINDOW_KNOBS}, (
            f"window knobs in source not in _WINDOW_KNOBS: "
            f"{found.symmetric_difference({n for n, _ in _WINDOW_KNOBS})}")
        assert modules == set(_WINDOW_FILES), (
            f"modules reading _window_env not in _WINDOW_FILES: "
            f"{modules.symmetric_difference(set(_WINDOW_FILES))}")


class TestWindowFloorBehaviour:
    """The floor must be load-bearing at every reader (abuse.py)."""

    def test_abuse_engine_windows_floor_zero(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_ABUSE_POINT_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_ABUSE_KEY_WINDOW_S", "0")
        eng = AbuseEngine(MemoryAbuseStore())
        assert eng.point_window_s() == 3600
        assert eng.key_window_s() == 86400

    def test_read_velocity_window_floors_zero(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_ABUSE_READ_WINDOW_S", "0")
        assert ReadVelocityTracker().window_s == 300

    def test_signup_velocity_zero_window_still_breaches(self, monkeypatch,
                                                        notified):
        # THE FAIL-OPEN, behaviourally: with window_s=0 the count bucket is
        # emptied on every record, so the 2nd mint never breaches. Floored, the
        # second mint still breaches (the farming signal is not silently lost).
        monkeypatch.setenv("TORTOISE_ABUSE_SIGNUP_WINDOW_S", "0")
        tr = SignupVelocityTracker(threshold=2)
        # Pin the SOURCE default: the param tests pass the list's default in,
        # so without this a call-site default change (86400 -> 1000) is green.
        assert tr.window_s == 86400
        assert tr.record_signup("1.2.3.4", org_id="t1", now=1000.0) is None
        assert tr.record_signup("1.2.3.4", org_id="t2", now=1001.0) == (
            "ip", "1.2.3.4")

    def test_recovery_velocity_zero_window_still_breaches(self, monkeypatch,
                                                          notified):
        monkeypatch.setenv("TORTOISE_ABUSE_RECOVER_WINDOW_S", "0")
        tr = abuse.RecoveryVelocityTracker(threshold=2)
        assert tr.window_s == 86400
        assert tr.record("1.2.3.4", org_id="t1", now=1000.0) is None
        assert tr.record("1.2.3.4", org_id="t2", now=1001.0) == (
            "ip", "1.2.3.4")


class TestHostedWindowFloor:
    """Every hosted limiter family must read its window through the floor:
    a zero env window must never reach `_check_ip_bucket_rate_limit` as 0."""

    def _recorder(self, monkeypatch):
        import tortoise.hosted_api as ha
        rec = _BucketRecorder()
        monkeypatch.setattr(ha, "_check_ip_bucket_rate_limit", rec)
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        return ha, rec

    def test_signup_window_floors_zero(self, monkeypatch):
        ha, rec = self._recorder(monkeypatch)
        monkeypatch.setenv("TORTOISE_SIGNUP_IP_WINDOW_S", "0")
        asyncio.run(ha._check_signup_ip_rate_limit(_FakeReq()))
        assert [c["window_s"] for c in rec.calls] == [86400]

    def test_recover_windows_floor_zero(self, monkeypatch):
        ha, rec = self._recorder(monkeypatch)
        monkeypatch.setenv("TORTOISE_RECOVER_IP_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_RECOVER_TOKEN_WINDOW_S", "0")
        asyncio.run(ha._check_recovery_rate_limit(_FakeReq(), token_hash="abc"))
        assert [c["window_s"] for c in rec.calls] == [86400, 3600]

    def test_invite_accept_windows_floor_zero(self, monkeypatch):
        ha, rec = self._recorder(monkeypatch)
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_WINDOW_S", "0")
        asyncio.run(ha._check_invite_accept_rate_limit(_FakeReq(), "tok"))
        assert [c["window_s"] for c in rec.calls] == [900, 3600, 3600]

    def test_invite_otp_windows_floor_zero(self, monkeypatch):
        ha, rec = self._recorder(monkeypatch)
        monkeypatch.setenv("TORTOISE_INVITE_OTP_TOKEN_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_INVITE_OTP_IP_WINDOW_S", "0")
        monkeypatch.setenv("TORTOISE_INVITE_OTP_GLOBAL_WINDOW_S", "0")
        asyncio.run(ha._check_invite_otp_rate_limit(_FakeReq(), "tok"))
        assert [c["window_s"] for c in rec.calls] == [900, 3600, 3600]

    def test_invite_resend_window_floors_zero(self, monkeypatch):
        ha, rec = self._recorder(monkeypatch)
        monkeypatch.setenv("TORTOISE_INVITE_RESEND_WINDOW_S", "0")
        asyncio.run(ha._check_invite_resend_rate_limit(_FakeReq(), "inv1"))
        assert [c["window_s"] for c in rec.calls] == [86400]


class TestThresholdAsymmetry:
    """The floor is window-only. A non-positive THRESHOLD is a legitimate
    fail-CLOSED deny-all and must keep its current semantics (#5493)."""

    def test_int_env_leaves_a_zero_threshold_at_zero(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_ABUSE_READ_THRESHOLD", "0")
        assert abuse._int_env("TORTOISE_ABUSE_READ_THRESHOLD", 100) == 0

    def test_zero_threshold_still_denies(self, monkeypatch, notified):
        # len(bucket) >= threshold is true from the first event -> deny.
        monkeypatch.setenv("TORTOISE_ABUSE_READ_THRESHOLD", "0")
        tr = ReadVelocityTracker()
        assert tr.threshold == 0
        assert tr.record_read("k1", "t1", now=1000.0) == ("key", "k1")

    def test_negative_threshold_is_treated_as_unset(self, monkeypatch):
        """Stated decision (#5493): a NEGATIVE threshold is unset (the
        pre-existing `_int_env` isdigit() gate) and yields the default. Left
        UNCHANGED: turning it into a deny would alter threshold semantics beyond
        the window floor, and no caller can express deny-all with a negative
        today (use 0).
        """
        monkeypatch.setenv("TORTOISE_ABUSE_READ_THRESHOLD", "-1")
        assert abuse._int_env("TORTOISE_ABUSE_READ_THRESHOLD", 100) == 100



class TestEveryAlertTypeHasACustomerMessage:
    """#5425 (reviewer C, round 6; strengthened round 7): nothing internal reaches
    the customer through the Security alerts list.

    WHY THIS EXISTS — the failure it already caused, twice. `recovery_velocity`
    was in `ALERT_TYPES` (so `recent_alerts` returns it) with no `_alert_dict`
    message, so the list rendered the bare TOKEN as both the heading and the
    body: "recovery_velocity — recovery_velocity". Round 6 mapped the message
    and this test could not see the other half, because (a) it rendered with
    `details={}`, so `EVENT_FLAG`'s f-string produced the literal placeholder
    "rule" instead of the real `point_create`, and (b) it only checked
    `message == type` — not that the token the dashboard prints as the HEADING
    is human. Round 7 found both: the enum was still the heading, and the flag
    message still embedded the internal rule name.

    The consumer is the session-authed, membership-gated GET /v1/team/alerts,
    rendered verbatim as "<label> — <message>". So every name in ALERT_TYPES
    needs a human label AND a human sentence, and neither may contain an
    internal token.
    """

    #: The internal rule names `flag_org` actually writes into `details` —
    #: realistic values, because the placeholder default hid this defect.
    INTERNAL_TOKENS = ("point_create", "key_create", "recovery_velocity")

    def _rendered(self):
        from tortoise import abuse as ab

        # `details` populated the way the real writers populate it: the flag
        # rows carry `rule`, the signup row carries count/ip.
        details = {"rule": "point_create", "count": 12, "ip": "203.0.113.7"}
        return {t: ab._alert_dict({"event_type": t, "details": details})
                for t in ab.ALERT_TYPES}

    def test_every_alert_type_renders_a_human_label_and_message(self):
        from tortoise import abuse as ab

        assert len(ab.ALERT_TYPES) >= 5, ab.ALERT_TYPES
        for expected in (ab.EVENT_FLAG, ab.EVENT_REVIEW, ab.EVENT_SUSPEND):
            assert expected in ab.ALERT_TYPES, expected

        rendered = self._rendered()
        token_leaks = []
        for t, row in rendered.items():
            assert isinstance(row["message"], str) and row["message"].strip(), t
            assert isinstance(row["label"], str) and row["label"].strip(), t
            for field in ("label", "message"):
                value = row[field]
                if value == t or any(tok in value for tok in self.INTERNAL_TOKENS):
                    token_leaks.append(f"{t}.{field}={value!r}")
            # The label is the HEADING the dashboard prints — an internal token
            # there is just as visible as one in the body.
            assert row["label"] != t, f"{t}: the heading renders the raw enum"
        assert not token_leaks, (
            "internal tokens reach the customer's Security alerts list: "
            f"{sorted(token_leaks)}")

    def test_the_render_is_not_vacuous_for_the_flag_rule(self):
        """The round-6 version passed while `point_create` was on screen.

        This pins the POPULATION that made it pass: `EVENT_FLAG` is rendered
        from a populated `details`, and the rule it carries is a real one. If a
        future edit makes the fixture empty again, this fails rather than
        quietly restoring a vacuous assertion.
        """
        from tortoise import abuse as ab

        row = self._rendered()
        flag = row[ab.EVENT_FLAG]
        assert flag["label"] != "flag", flag
        assert "point_create" not in flag["message"], (
            "the internal rule name is back in a customer-facing message")
