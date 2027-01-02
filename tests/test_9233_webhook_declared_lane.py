"""#9233 §17.1 — the webhook delivery store **declares** its write lane, so
closing the guarded write handle (#9124) does not silently disable webhooks.

`tortoise/webhook_delivery.py` is a graph-native durable store: `:ContextSubscription`
rows are registrations and `:DeliveryReceipt` rows record outbound HTTP attempts.
It reaches the projection's write handle (`proj.g.query`), and **no** journal record
describes what it writes — the same class as the `:EpMeta` epoch (`#9123`) and the
onboarding metadata (`#9121`). `#9124` closes that handle, so without a declaration
the hosted webhook surface (`hosted_api.create_subscription` →
`_webhook_delivery.create_subscription(sdk._get_proj(), …)`) is refused the moment
the guard is armed.

⛔ WHAT THIS SUITE PINS, AND WHY IT IS NOT VACUOUS. `#9124`'s guard is not on
`main` yet (it lands last, after its declaration children — this issue among
them). So `_instrument` reproduces the third door's *predicate* verbatim —
journal-backed + no declaration in flight + a mutating statement ⇒
`DirectCacheWriteRefused` — and installs it on `_GuardedGraph.query`. That is the
predicate `#9124` pins, so the two cannot disagree about what a declaration is,
and this issue's contract is executable now instead of blocked on a sibling.
`test_the_instrument_refuses_an_undeclared_write` is the control: without it every
"declared" assertion below would also pass on a guard that refuses nothing.

⛔ THE DECLARATION MUST NOT HIDE A REFUSAL. `_run` opens the lane, but the handlers
on the delivery path exist for ORDINARY failures (the index DDL's "already
exists", the delivered receipt, the receipt prune, the dispatcher's cursor and
failure writes) and a broad `except Exception` there would count a refused
statement as a completed write: measured before the fix, a refused cursor write
returned `{'delivered': 1, …}` with `cursor == 0`, re-POSTing the same event on
every pass forever (and `max_attempts` can never trip, because the success path
never calls `_mark_failed`). Every one of those handlers re-raises a refusal
ahead of its broad clause, and `test_every_ordinary_failure_handler_on_the_write_path_re_raises_refusals`
+ `test_every_dispatch_write_is_refusal_armed` keep the set closed.

⛔ THE DECLARATION IS NOT A DURABILITY UPGRADE, and this suite says so rather
than implying it: `test_a_rebuild_does_not_restore_the_store` runs a REAL
`rebuild_all` and pins that subscriptions are gone afterwards. Recovery for this
class is re-registration, exactly as before — the declaration says *where the
write lives*, not that the write is now replayable.

MUTATION for the declaration tests: drop the `_cache_write_authorized` wrapper in
`webhook_delivery._run`. `test_every_webhook_write_declares_its_lane` fails with
the list of undeclared statements, and `test_the_armed_guard_does_not_refuse_the_product`
fails inside the write itself.
"""
from __future__ import annotations

import ast
import builtins
import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from tests._declared_lane_probe import (
    LaneProbe,
    assert_no_foreign_undeclared,
)
from tortoise.hosted_coordination import CoordinationUnavailable
from tortoise.projection import (
    DirectCacheWriteRefused,
    _statement_writes,
)

MODULE = Path(__file__).resolve().parent.parent / "tortoise" / "webhook_delivery.py"

#: The classes this lane declares. A label outside this set means the lane is
#: wider than the declaration claims — the class check, not the (deliberately
#: conservative) statement classifier, is what keeps it narrow.
_DECLARED_LABELS = frozenset({"ContextSubscription", "DeliveryReceipt"})

#: Every function of the module that issues a statement through the funnel
#: (`_run`), and how this suite covers it. `_EXERCISED_*` are called by the two
#: walks below; `_STATED_OTHERS` are reached from an exercised function, each
#: with the reason it needs no direct call.
_EXERCISED_WRITERS = frozenset({
    "ensure_subscription_schema", "create_subscription", "delete_subscription",
    "dispatch_pending",
})
_EXERCISED_READERS = frozenset({
    "get_subscription", "list_subscriptions", "count_subscriptions",
    "read_receipts",
})
_STATED_OTHERS = {
    "_write_receipt": "reached from _mark_delivered/_mark_failed, both exercised",
    "_mark_delivered": "reached from dispatch_pending, exercised on a 200",
    "_mark_failed": "reached from dispatch_pending, exercised on a 500",
    "_due_subscriptions": "reached from dispatch_pending before every delivery",
}

#: Functions that query a RAW graph handle (`graph`, not `proj.g`) — the sweep's
#: injected handle, which may be `db.select_graph(<name>)` and therefore carries
#: no §17.1 door at all. All three are READS; the pin is that they stay reads.
_RAW_HANDLE_READERS = frozenset({"event_head_seq", "due_subscription_count",
                                 "_events_head"})

#: Every function that REFERENCES the projection's handle (`proj.g` / `proj.db`)
#: in any role — receiver of a call, or an argument handed to a helper (which is
#: how `event_head_seq(proj.g)` reaches it). Pinned so a new handle-touching site
#: is a decision here rather than an invisible second writer.
_HANDLE_TOUCHING_FUNCTIONS = frozenset({
    "_run",                      # the funnel itself (2 call sites)
    "_due_subscriptions",        # head read + the due query
    "dispatch_pending",          # reads the head before dispatching
})


@pytest.fixture
def journal_path(tmp_path) -> Path:
    return tmp_path / "journal.jsonl"


@pytest.fixture
def sdk_with_journal(tmp_path, monkeypatch, journal_path):
    """A real SDK with a configured journal, so §17.1's guard is ARMED.

    The same shape `tests/test_9079_onboarding_declared_lane.py` uses: an
    explicit `db_path` keeps the fixture embedded when no URI is configured, and
    `event_log_path` is what arms the guard.
    """
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("TORTOISE_WEBHOOK_DISPATCH", raising=False)
    sdk = TortoiseSDK(str(tmp_path / "webhook9233.db"),
                      event_log_path=str(journal_path))
    try:
        yield sdk
    finally:
        sdk.close()


class _ScriptedTransport:
    """The transport seam `dispatch_pending` takes: one scripted reply per POST."""

    def __init__(self, script=()):
        self.script = list(script)
        self.calls: list[tuple[str, bytes, dict]] = []

    def post(self, url, body, headers):
        self.calls.append((url, body, headers))
        item = self.script.pop(0) if self.script else 200
        if item == "err":
            return None, "connection refused"
        return item, None


def _instrument(monkeypatch, *, refuse: bool | str, owner) -> LaneProbe:
    """Install #9124's predicate on `_GuardedGraph.query`, ATTRIBUTED to `owner`.

    The recorder is `tests/_declared_lane_probe.LaneProbe` (#9256): it records
    `_CACHE_WRITE_AUTHORIZED` AT THE WRITE — read inside the handle dispatch,
    which is where #9124's guard will read it, so "the write ran inside a
    declaration" is observed, not inferred from source — together with the
    identity of the PROJECTION whose handle issued the statement.

    ⛔ WHY IDENTITY (#9256). This is the suite the defect was FOUND in: the patch
    is on the CLASS (the handle is `__slots__`-restricted and read-only), so the
    recorder sees every projection in the process, and a peer projection's
    `_ensure_indexes` burst was attributed to the delivery store's writers. The
    attribution assertions read `probe.own()`; `probe.foreign()` is what keeps
    that filter from being a blindfold.

    `refuse` selects which mutating statements the guard REFUSES:
    ``False`` (refuse nothing — the recording mode), ``True`` (refuse every
    UNDECLARED write — #9124 armed), or a substring (refuse that statement
    whether or not a declaration is in flight — used to aim a refusal at ONE
    handler and prove the caller does not swallow it; the swallow is what makes a
    missing declaration silent, so the refusal must be simulable independent of
    the declaration being present). The refusal is never scoped to `owner`: a
    foreign handle's undeclared write is a real §17.1 violation and is refused.
    """
    return LaneProbe(owner).install(monkeypatch, refuse=refuse)


def _seed_stream(proj, n: int = 2) -> list[int]:
    """Seed ``n`` durable ``:GraphEvent`` rows — the stream dispatch reads.

    Written BEFORE the instrument is installed, through `event_store` (whose
    declaration is `EventAPI._emit`'s, not this lane's). It is the stream this
    module READS; writing it is not under test here.
    """
    from tortoise import event_store

    seqs = []
    for i in range(n):
        seq = event_store.next_seq(proj)
        event_store.append_event(
            proj, seq, "PointAdded",
            {"id": f"p-{seq}", "seq": seq, "payload": {"i": i}},
            event_id=f"evt-{seq}-{i}")
        seqs.append(seq)
    return seqs


def _walk_the_write_set(proj) -> str:
    """Every MUTATING writer of this lane, in a plausible endpoint order.

    Returns the subscription id used, so a caller can re-read it.
    """
    from tortoise import webhook_delivery as wd

    sub = wd.create_subscription(
        proj, url="https://hooks.example.com/cb", types=["PointAdded"],
        description="9233")
    # a successful delivery: _mark_delivered + _write_receipt(CREATE) + the prune
    wd.dispatch_pending(proj, transport=_ScriptedTransport([200]), batch=1)
    # a failed delivery: _mark_failed + _write_receipt(retrying)
    wd.dispatch_pending(proj, transport=_ScriptedTransport([500]), batch=1)
    # the delete door: two DETACH DELETE statements
    assert wd.delete_subscription(proj, sub["sub_id"]) is True
    return sub["sub_id"]


def _walk_the_read_set(proj) -> None:
    """Every READER of the lane — the other half of the AST census."""
    from tortoise import webhook_delivery as wd

    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb2",
                                 types=[], description="9233 reads")
    wd.get_subscription(proj, sub["sub_id"])
    wd.list_subscriptions(proj)
    wd.count_subscriptions(proj, include_disabled=True)
    wd.read_receipts(proj, sub["sub_id"])
    wd.due_subscription_count(proj.g)
    wd.event_head_seq(proj.g)
    wd.delete_subscription(proj, sub["sub_id"])


# ── the control: the instrument is a real guard ───────────────────────────

def test_the_instrument_refuses_an_undeclared_write(sdk_with_journal,
                                                    monkeypatch):
    """Without this, every "declared" assertion below would also pass on a guard
    that refuses nothing (the #7951 round-2 fail-open lesson).

    The statement is issued straight at the handle, outside any funnel, which is
    exactly what #9124 refuses.
    """
    proj = sdk_with_journal._get_proj()
    assert proj._journal_backed is True, (
        "the fixture did not arm §17.1 — an unarmed projection is outside the "
        "rule and every assertion in this file would be vacuous"
    )
    _instrument(monkeypatch, refuse=True, owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        proj.g.query("CREATE (x:Undeclared9233 {id: 'x'})")


# ── the declaration: every write of this lane runs inside it ──────────────

def test_every_webhook_write_declares_its_lane(sdk_with_journal, monkeypatch):
    """Was RED before this change: `_CACHE_WRITE_AUTHORIZED` was `None` at every
    one of these writes, so #9124's handle guard refuses the product's own
    webhook surface. MUTATION: drop the declaration in `_run` and this fails
    with a list of undeclared statements.
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    assert proj._journal_backed is True
    _seed_stream(proj, 2)

    probe = _instrument(monkeypatch, refuse=False, owner=proj)
    _walk_the_write_set(proj)

    writes = [(c, r) for c, r, w in probe.own() if w]
    assert len(writes) >= 6, (
        f"the writers issued {len(writes)} mutating statement(s); the walk no "
        "longer covers the delivery store's write set, so this pin went stale"
    )
    undeclared = [c for c, r in writes if r is None]
    assert not undeclared, (
        "these webhook writes reached the cache handle OUTSIDE any §17.1 "
        "declaration; #9124's guard will refuse them and the hosted door "
        f"reports a refusal as an ordinary failure: {undeclared}"
    )
    assert {r for _c, r in writes} == {wd.WEBHOOK_WRITE_LANE}, (
        "the lane must declare ONE name, so the guard and the refusal message "
        f"point at it; saw {sorted({r for _c, r in writes})}"
    )
    # ⛔ Attribution is not a blindfold (#9256): scoping this census to THIS
    # lane must not silence a PEER projection's UNDECLARED write — that is a
    # §17.1 violation on product code (`hosted_api._acquire_probe_sdk`), not
    # another lane's declaration to judge.
    assert_no_foreign_undeclared(probe)


def test_the_lane_name_is_pinned():
    """The declaration REASON is what the pin reads back at the write handle.

    It is not rendered into a refusal (`_cache_write_authorized`: a refusal fires
    precisely when the var is None, so there is no reason in flight to print) —
    which is why this is a name a TEST cites, not a message an operator sees.
    Read against a LITERAL, not against `wd.WEBHOOK_WRITE_LANE`: an expectation
    read from the code under test cannot fail when that code is renamed (#9233
    review P2).
    """
    from tortoise import webhook_delivery as wd

    assert wd.WEBHOOK_WRITE_LANE == "webhook.delivery-store", (
        "the lane name changed; update §17.1's carve-out paragraph and the "
        "tests/test_9079_* ledger with it, deliberately"
    )
    source = MODULE.read_text(encoding="utf-8")
    assert 'WEBHOOK_WRITE_LANE = "webhook.delivery-store"' in source, (
        "the lane constant is gone from the module source — the declaration "
        "no longer exists where the writer reads it"
    )
    assert "#9233" in source, (
        "the declaration must cite the issue that made the decision, so the "
        "choice is reviewable where the writer reads it"
    )


def test_the_armed_guard_does_not_refuse_the_product(sdk_with_journal,
                                                     monkeypatch):
    """The same walk with #9124's predicate REFUSING: it must complete.

    This is the issue's own indicator — "with the guard armed, the store's
    writes still land" — and it fails *inside* the write, not on a set
    comparison, so it cannot be satisfied by widening an assertion.
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    _instrument(monkeypatch, refuse=True, owner=proj)
    sub_id = _walk_the_write_set(proj)

    assert wd.get_subscription(proj, sub_id) is None, (
        "the walk's own delete did not land under the armed guard"
    )
    assert wd.list_subscriptions(proj) == [], (
        "a subscription survived the walk — the delete is the statement most "
        "likely to be refused after the write it depends on"
    )


def test_a_read_runs_unscoped(sdk_with_journal, monkeypatch):
    """The lane is opened for WRITES, not blanket-opened for the module.

    If `_run` declared every statement, the class check below would be the only
    thing keeping the lane narrow — and a read would be "declared", which is a
    claim this lane does not make.
    """
    proj = sdk_with_journal._get_proj()
    probe = _instrument(monkeypatch, refuse=False, owner=proj)
    _walk_the_read_set(proj)

    reads = [(c, r) for c, r, w in probe.own() if not w]
    assert reads, "the read walk issued no statement the classifier calls read-only"
    assert {r for _c, r in reads} == {None}, (
        "a read ran with a declaration in flight — `_run` must scope writes only"
    )


# ── the refusal must not be swallowed (P1) ────────────────────────────────

def test_a_refused_cursor_write_is_not_counted_as_delivered(
        sdk_with_journal, monkeypatch):
    """A refused cursor write must be LOUD, not a delivery.

    Measured before the fix: `dispatch_pending` caught the refusal in its
    `except Exception`, returned `{'delivered': 1, …}` with the cursor unmoved,
    and the same event was re-POSTed on every pass forever — `max_attempts` can
    never trip because the success path never calls `_mark_failed`. A §17.1
    refusal is not a subscriber failure, so it propagates.
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointAdded"], description="9233 refuse")

    transport = _ScriptedTransport([200])
    _instrument(monkeypatch, refuse="SET s.cursor=", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=transport)

    assert transport.calls, "the POST did not happen, so the refusal under test was not reached"
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0, (
        "the fixture refused the wrong statement — the cursor moved, so this "
        "test proves nothing about a refused cursor write"
    )


def test_a_cursor_failure_is_reported_as_failed_not_delivered(
        sdk_with_journal, monkeypatch):
    """The same counter, for an ORDINARY cursor failure (a graph hiccup, not a
    refusal). At-least-once says re-deliver, so the pass must not report the
    event as delivered: the summary is what a caller logs, and `delivered` with
    the cursor unmoved is the infinite re-POST of #9233 review P1 with a
    non-refusal cause."""
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    wd.create_subscription(proj, url="https://hooks.example.com/cb",
                           types=["PointAdded"], description="9233 hiccup")

    def _boom(*_a, **_kw):
        raise RuntimeError("graph hiccup on the cursor write")

    monkeypatch.setattr(wd, "_mark_delivered", _boom)
    summary = wd.dispatch_pending(proj, transport=_ScriptedTransport([200]))

    assert summary["delivered"] == 0, (
        "a pass whose cursor write failed reported a delivery — the caller's "
        f"log says the event landed when it will be re-POSTed: {summary}"
    )
    assert summary["failed"] >= 1, f"the failure is not counted at all: {summary}"


def test_dispatch_pending_passive_cursor_write_declares_its_lane(
        sdk_with_journal, monkeypatch):
    """`dispatch_pending`'s own `_run` (the all-passive page cursor advance)
    must open the webhook write lane like every other writer, and a passive row
    must never be POSTed."""
    from tortoise import event_store
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    assert proj._journal_backed is True
    sub = wd.create_subscription(proj, url="https://hooks.example.com/passive",
                                 types=[], description="9233 passive")
    seq = event_store.next_seq(proj)
    event_store.append_event(
        proj, seq, "CommitmentSupportMoved",
        {"id": f"passive-{seq}", "seq": seq}, f"passive-{seq}")

    probe = _instrument(monkeypatch, refuse=False, owner=proj)
    transport = _ScriptedTransport()
    summary = wd.dispatch_pending(proj, transport=transport, batch=1)

    assert transport.calls == [], "a passive row was POSTed"
    assert summary["delivered"] == 0 and summary["failed"] == 0, summary
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == seq, (
        "the passive page did not advance the cursor")
    passive_writes = [
        (c, r) for c, r, w in probe.own()
        if w and "WHERE s.cursor IS NULL OR s.cursor < $cursor" in c
    ]
    assert passive_writes, "the passive cursor write was not reached"
    assert all(r == wd.WEBHOOK_WRITE_LANE for _c, r in passive_writes), (
        f"the passive cursor write ran outside the webhook lane: {passive_writes}")
    assert_no_foreign_undeclared(probe)


def test_a_refused_passive_cursor_write_is_not_swallowed(
        sdk_with_journal, monkeypatch):
    """A §17.1 refusal of `dispatch_pending`'s passive cursor write propagates."""
    from tortoise import event_store
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/passive",
                                 types=[], description="9233 passive refuse")
    seq = event_store.next_seq(proj)
    event_store.append_event(
        proj, seq, "CommitmentSupportMoved",
        {"id": f"passive-{seq}", "seq": seq}, f"passive-{seq}")

    _instrument(monkeypatch,
                refuse="WHERE s.cursor IS NULL OR s.cursor < $cursor",
                owner=proj)
    transport = _ScriptedTransport()
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=transport, batch=1)

    assert transport.calls == [], "the POST happened, so the passive branch was not under test"
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0, (
        "the fixture refused the wrong statement — the cursor moved")


def test_a_coordination_refusal_on_the_passive_cursor_write_is_not_swallowed(
        sdk_with_journal, monkeypatch):
    """#17981 made `CoordinationUnavailable` a refusal on the write path too.

    The passive cursor branch only re-raised `DirectCacheWriteRefused`, so a lost
    shared-coordination lease was caught by `except Exception`, logged as a
    cursor hiccup, and swallowed — leaving the cursor unmoved while the pass
    reported no failure.
    """
    from tortoise import event_store
    from tortoise import webhook_delivery as wd
    from tortoise.hosted_coordination import CoordinationUnavailable

    proj = sdk_with_journal._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/passive",
                                 types=[], description="9233 passive lease")
    seq = event_store.next_seq(proj)
    event_store.append_event(
        proj, seq, "CommitmentSupportMoved",
        {"id": f"passive-{seq}", "seq": seq}, f"passive-{seq}")

    calls = {"n": 0}

    def _lease_lost():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise CoordinationUnavailable("shared coordination lease lost")

    # `create_subscription` populated the schema flag, so the dispatch-time
    # `ensure_subscription_schema` returns early and does NOT consume a lease
    # check — call #2 is the passive `_run`'s check_lease (the branch under test),
    # not an unrelated schema write outside the refusal-armed `try`.
    assert getattr(proj, wd._SCHEMA_ATTR, False) is True, (
        "schema caching changed: call #2 would no longer be the passive `_run`")

    monkeypatch.setattr(wd, "check_lease", _lease_lost)
    transport = _ScriptedTransport()
    with pytest.raises(CoordinationUnavailable):
        wd.dispatch_pending(proj, transport=transport, batch=1)

    assert calls["n"] == 2, (
        f"expected loop-top + passive `_run` lease checks, saw {calls['n']}")
    assert transport.calls == []
    assert wd.get_subscription(proj, sub["sub_id"])["cursor"] == 0, (
        "the passive cursor write landed before the lease check")


def test_a_refused_failure_write_is_not_swallowed(sdk_with_journal,
                                                  monkeypatch):
    """The FAILURE branch's refusal must be loud too.

    `_mark_failed` writes `SET s.attempts=…` and the next backoff. Swallowed, the
    attempt is never recorded: the subscription is immediately due again and
    `max_attempts` can never trip, so a dead endpoint is retried forever with no
    disable. The `refuse=True` walks cannot cover this (the declaration IS in
    flight there), so it is aimed here (#9233 review round 2).
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointAdded"], description="9233 attempts")

    _instrument(monkeypatch, refuse="SET s.attempts=", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=_ScriptedTransport([500]))

    assert wd.get_subscription(proj, sub["sub_id"])["attempts"] == 0, (
        "the fixture refused the wrong statement — the attempt landed, so this "
        "test proves nothing about a refused failure write"
    )


def test_an_undecryptable_secret_does_not_abort_the_rest_of_the_pass(
        sdk_with_journal, monkeypatch, caplog):
    """The DECRYPT branch's failure write is contained like the rejection branch's.

    That branch called `_mark_failed` OUTSIDE any handler, and the `for sub in
    subs:` loop has no enclosing try — so an ORDINARY failure of that write (a
    graph hiccup, not a refusal) escaped `dispatch_pending` and aborted delivery
    for every REMAINING subscription in the pass. That contradicts contract 3
    ("never raises for a subscriber, transport or graph failure") one call site
    away from the branch that did get the containment (#9233 review round 4).
    """
    import logging
    from datetime import UTC, datetime, timedelta

    from tortoise import crypto
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    wd.create_subscription(proj, url="https://hooks.example.com/undecryptable",
                           types=["PointAdded"], description="9233 no secret",
                           now=t0)
    second = wd.create_subscription(
        proj, url="https://hooks.example.com/fine", types=["PointAdded"],
        description="9233 fine", now=t0 + timedelta(seconds=1))

    real_decrypt = crypto.decrypt_token
    calls = {"n": 0}

    def _first_decrypt_fails(token):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("cannot decrypt (key rotated or unset)")
        return real_decrypt(token)

    def _failure_write_hiccups(*_a, **_kw):
        raise RuntimeError("graph hiccup on the failure write")

    monkeypatch.setattr(crypto, "decrypt_token", _first_decrypt_fails)
    monkeypatch.setattr(wd, "_mark_failed", _failure_write_hiccups)

    transport = _ScriptedTransport()
    with caplog.at_level(logging.WARNING, logger="tortoise.webhook_delivery"):
        summary = wd.dispatch_pending(proj, transport=transport)

    assert calls["n"] >= 2, (
        "the pass never reached the second subscription — the undecryptable-"
        f"secret branch ended it, which is the abort under test: {calls}"
    )
    assert summary["delivered"] == 2 and summary["failed"] == 0, (
        f"a contained failure write distorted the summary: {summary}"
    )
    assert wd.get_subscription(proj, second["sub_id"])["cursor"] == 2, (
        "the remaining subscription was not drained — the pass aborted"
    )
    messages = [r.getMessage() for r in caplog.records]
    assert any("failure write failed" in m for m in messages), (
        f"the contained failure write was not logged at all: {messages}"
    )


def test_a_refused_failure_write_on_the_decrypt_branch_is_not_swallowed(
        sdk_with_journal, monkeypatch):
    """The containment added above must not be a broad clause only: a §17.1
    REFUSAL of that same failure write still propagates.

    Stated pin, not a regression: pre-fix the refusal propagated too (the call
    had no handler at all), so this test's job is to hold the ARM in place once
    the ordinary failure is contained — losing it would silently re-open the
    swallow (#9233 review round 4).
    """
    from tortoise import crypto
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointAdded"], description="9233 decrypt")

    def _no_decrypt(_token):
        raise RuntimeError("cannot decrypt (key rotated or unset)")

    monkeypatch.setattr(crypto, "decrypt_token", _no_decrypt)
    transport = _ScriptedTransport([200])
    _instrument(monkeypatch, refuse="SET s.attempts=", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=transport)

    assert transport.calls == [], (
        "the POST happened, so the refusal under test was not the decrypt "
        "branch's failure write"
    )
    assert wd.get_subscription(proj, sub["sub_id"])["attempts"] == 0, (
        "the fixture refused the wrong statement — the attempt landed"
    )


def test_a_receipt_failure_does_not_un_deliver_the_event(
        sdk_with_journal, monkeypatch, caplog):
    """The cursor is the COMMIT POINT; the receipt is its audit.

    `_mark_delivered` advances the cursor first, so a receipt failure must be
    diagnosed as a RECEIPT failure and the delivery still count — the pre-fix
    code logged it as "cursor write failed", which reads as the opposite
    diagnosis. The counters alone cannot tell the two apart (both trees report
    `delivered`), so the log record is asserted too (#9233 review round 3).
    """
    import logging

    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 3)
    wd.create_subscription(proj, url="https://hooks.example.com/cb",
                           types=["PointAdded"], description="9233 receipt")

    def _no_receipt(*_a, **_kw):
        raise RuntimeError("receipt write hiccup")

    monkeypatch.setattr(wd, "_write_receipt", _no_receipt)
    with caplog.at_level(logging.WARNING, logger="tortoise.webhook_delivery"):
        summary = wd.dispatch_pending(proj, transport=_ScriptedTransport([200]))

    assert summary["failed"] == 0 and summary["delivered"] == 3, (
        "a receipt failure was reported as a failed delivery, so the batch "
        f"stalled on an already-committed event: {summary}"
    )
    messages = [r.getMessage() for r in caplog.records]
    assert any("delivered receipt not recorded" in m for m in messages), (
        f"the receipt failure was not diagnosed as one: {messages}"
    )
    assert not any("cursor write failed" in m for m in messages), (
        "a receipt failure is still logged as a CURSOR failure — the diagnosis "
        "is inverted, and a cursor failure is the one that must not be "
        f"swallowed: {messages}"
    )


def test_a_refused_delivered_receipt_write_is_not_swallowed(
        sdk_with_journal, monkeypatch):
    """The delivered-branch receipt CREATE re-raises a refusal.

    `_mark_delivered` tolerates an ORDINARY receipt failure (the cursor already
    committed) but a REFUSAL is not that: the statement never landed. Without the
    re-raise it becomes a warning + a counted delivery — the silent-loss shape
    #9233 exists to prevent, and a guard no test covered (#9233 review round 3).
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    sub = wd.create_subscription(proj, url="https://hooks.example.com/cb",
                                 types=["PointAdded"], description="9233 rcp")

    _instrument(monkeypatch, refuse="CREATE (r:DeliveryReceipt", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=_ScriptedTransport([200]))

    assert wd.read_receipts(proj, sub["sub_id"]) == [], (
        "the fixture refused the wrong statement — a receipt landed, so this "
        "test proves nothing about a refused receipt write"
    )


def test_a_refused_receipt_prune_is_not_swallowed(sdk_with_journal,
                                                  monkeypatch):
    """The prune's refusal re-raises too: it is the third handler on this path
    and the one `_run`'s docstring must be able to claim is covered."""
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    wd.create_subscription(proj, url="https://hooks.example.com/cb",
                           types=["PointAdded"], description="9233 prune")

    _instrument(monkeypatch, refuse="SKIP $keep DETACH DELETE r", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.dispatch_pending(proj, transport=_ScriptedTransport([200]))


def test_a_refused_index_ddl_does_not_cache_the_schema_flag(
        sdk_with_journal, monkeypatch):
    """`ensure_subscription_schema` swallows "the index already exists" on
    purpose; a REFUSAL is not that, and caching `_SCHEMA_ATTR` over one leaves
    the graph permanently unindexed behind a DEBUG line (#9233 review P1)."""
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    _instrument(monkeypatch, refuse="CREATE INDEX", owner=proj)
    with pytest.raises(DirectCacheWriteRefused):
        wd.create_subscription(proj, url="https://hooks.example.com/cb",
                               types=[], description="9233 ddl")

    assert getattr(proj, wd._SCHEMA_ATTR, False) is False, (
        "the schema flag was cached after a REFUSED DDL — the index will never "
        "be retried and nothing but a DEBUG line records it"
    )


# ── the class check: the lane is narrow ───────────────────────────────────

def _labels_written(statement: str) -> set[str]:
    """Every LABEL-POSITION token in a statement — node labels and relationship
    types, in the `(v:Label {…})`, `-[:REL]->` and backticked-variable spellings.

    Anchored on the label position (after `(` or `[`) so a property VALUE is not
    mistaken for a label; a backticked variable is accepted because an engine
    accepts it, and missing one is the fail-OPEN direction for a class check.
    """
    ident = r"(?:[A-Za-z_]\w*|`[^`]+`)"
    return {m.strip("`") for m in re.findall(
        rf"[(\[]\s*(?:{ident})?\s*:\s*[`\"']?({ident})", statement)}


def test_the_label_reader_reads_labels_and_not_property_values():
    """A class check is only as good as its reader, in both directions: a missed
    label is fail-OPEN; a property value read as a label is a false alarm that
    gets the check weakened."""
    cypher = (
        "MATCH (s:ContextSubscription {sub_id: $sid}) "
        "CREATE (r:DeliveryReceipt {status: 'delivered'}) "
        "MERGE (s)-[:DELIVERED_AS]->(r)"
    )
    assert _labels_written(cypher) == {
        "ContextSubscription", "DeliveryReceipt", "DELIVERED_AS"
    }, _labels_written(cypher)
    assert _labels_written("MATCH (`r`:DeliveryReceipt) RETURN 1") == {
        "DeliveryReceipt"}
    assert _labels_written("MATCH (Receipt {id: $i}) RETURN 1") == set()


def test_every_declared_statement_writes_only_declared_labels(
        sdk_with_journal, monkeypatch):
    """The class check, not the classifier, is what keeps this lane narrow: the
    classifier is deliberately conservative, so a statement it cannot read takes
    the declaration. Every label the DECLARED statements actually write must be
    one the declaration named."""
    proj = sdk_with_journal._get_proj()
    _seed_stream(proj, 2)
    probe = _instrument(monkeypatch, refuse=False, owner=proj)
    _walk_the_write_set(proj)

    declared = [c for c, r, w in probe.own() if w and r is not None]
    assert declared, "no declared statement was recorded — the walk is stale"

    # A LABEL-LESS write (`MATCH (n) DETACH DELETE n`, `CREATE (n {…})`) has an
    # empty label set, so the subset check below would pass it — the class check
    # is fail-open exactly where a bulk wipe lives (#9233 review round 2).
    label_less = [c for c in declared if not _labels_written(c)]
    assert not label_less, (
        "a declared statement writes NO named label (a bulk wipe or an "
        f"unlabelled create): {label_less}"
    )

    offenders = {c: _labels_written(c) for c in declared
                 if _labels_written(c) - _DECLARED_LABELS}
    assert not offenders, (
        "the webhook lane declares labels it does not own; either narrow the "
        f"declaration or name the class in it: {offenders}")
    # ⛔ The label check above is scoped to this lane by `probe.own()` (#9256);
    # this keeps a PEER projection's undeclared write from being filtered away
    # with it.
    assert_no_foreign_undeclared(probe)


# ── the census: nothing writes outside the funnel ─────────────────────────

def _module_tree() -> ast.Module:
    return ast.parse(MODULE.read_text())


def _enclosing_functions(tree: ast.Module) -> dict[int, str]:
    """Map every node id to the name of the INNERMOST function enclosing it.

    A plain `NodeVisitor` cannot answer this (it would have to record each child
    as it descends); the recursion carries the current name instead.
    """
    owner: dict[int, str] = {}

    def walk(node: ast.AST, current: str) -> None:
        name = current
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            name = node.name
        owner[id(node)] = name
        for child in ast.iter_child_nodes(node):
            walk(child, name)

    walk(tree, "<module>")
    return owner


def _root_name(node: ast.AST) -> str | None:
    """The ROOT identifier of an attribute/call chain (`proj.g.query(…)` -> proj)."""
    while True:
        if isinstance(node, ast.Call):
            node = node.func
            continue
        if isinstance(node, ast.Attribute):
            node = node.value
            continue
        if isinstance(node, ast.Name):
            return node.id
        return None


def test_every_handle_call_is_the_pinned_verb_set():
    """The census. `#9233` asks for a SINGLE funnel "so the census can pin it",
    and this is that pin — over EVERY verb, not just `query`.

    A write reaches `proj.g` through `query`, `_query`, `ro_query`,
    `execute_command("GRAPH.QUERY", …)`, `create_*`/`drop_*` — so a census that
    matched only `.query` would go blind exactly when the module was rewritten to
    use a different verb (#9233 review P2). The verb set is pinned instead: today
    this module only ever calls `query`, at two call sites, both inside `_run`.
    """
    tree = _module_tree()
    owner = _enclosing_functions(tree)

    verbs: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if _root_name(node.func) not in {"proj", "graph"}:
            continue
        chain = []
        cur: ast.AST = node.func
        while isinstance(cur, ast.Attribute):
            chain.append(cur.attr)
            cur = cur.value
        # only handle-rooted chains (`…g.verb(` / `…db.verb(`); `proj.rebuild_all()`
        # is the projection's own API, not the handle
        if not ({"g", "db"} & set(chain)):
            continue
        verbs.setdefault(node.func.attr, set()).add(owner.get(id(node), "<module>"))

    assert verbs == {"query": {"_run"}}, (
        "the handle is no longer reached only through `_run` with `query`: "
        f"{ {v: sorted(f) for v, f in verbs.items()} }. Every statement this "
        "module issues must be classified and (when mutating) declared — route "
        "it through `_run` or pin the new site with its reason"
    )


def test_every_handle_reference_is_pinned():
    """`proj.g` / `proj.db` can also travel as an ARGUMENT (`event_head_seq(proj.g)`),
    where the writing happens inside the callee and no receiver scan can see it.
    Pin every enclosing function that touches the handle at all."""
    tree = _module_tree()
    owner = _enclosing_functions(tree)

    sites = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr in {"g", "db"}
                and isinstance(node.value, ast.Name) and node.value.id == "proj"):
            sites.add(owner.get(id(node), "<module>"))

    assert sites == set(_HANDLE_TOUCHING_FUNCTIONS), (
        "the set of functions that touch the projection's handle changed: "
        f"{sorted(sites)} — `_HANDLE_TOUCHING_FUNCTIONS` is the pin; a new one "
        "must be routed through `_run` (or stated, if it only READS)"
    )


def _render_fstring(node: ast.expr) -> str | None:
    """Evaluate a Cypher f-string against the MODULE's own namespace.

    Without this, a site whose statement is built from `_DUE_PREDICATE` /
    `_BEHIND_PREDICATE` is skipped by the scan — and that is the site the sweep
    runs per tenant graph per interval, i.e. exactly the one a vacuous census
    must not lose (#9233 review P2).
    """
    from tortoise import webhook_delivery as wd

    try:
        return eval(compile(ast.Expression(body=node), "<census>", "eval"),
                    vars(wd))
    except Exception:  # a site we cannot render is reported, not skipped
        return None


def test_raw_handle_queries_are_the_pinned_read_only_set():
    """`graph.query` (the SWEEP's injected handle, which may be
    `db.select_graph(<name>)` and sits below the door entirely) is allowed — but
    every such site must stay a READ, and the set is pinned so a new one is a
    decision rather than a silent bypass.

    Every site's statement is classified, INCLUDING the f-string one: a site that
    cannot be rendered fails here rather than being skipped."""
    tree = _module_tree()
    owner = _enclosing_functions(tree)

    sites: set[str] = set()
    unrendered: list[str] = []
    statements: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "query":
            continue
        if _root_name(node.func) != "graph":
            continue
        fn = owner.get(id(node), "<module>")
        sites.add(fn)
        literal = node.args[0] if node.args else None
        rendered = (literal.value if isinstance(literal, ast.Constant)
                    and isinstance(literal.value, str)
                    else _render_fstring(literal) if literal is not None else None)
        if rendered is None:
            unrendered.append(fn)
        else:
            statements.append(rendered)

    assert not unrendered, (
        "a raw-handle site's statement could not be rendered, so its read-only "
        f"claim is unverified — {unrendered}"
    )
    assert sites == set(_RAW_HANDLE_READERS), (
        f"raw-handle query sites changed: {sorted(sites)} — `_RAW_HANDLE_READERS` "
        "is the pin; a new one needs a reason and, if it MUTATES, it does not "
        "belong on a raw handle at all"
    )
    mutating = [s for s in statements if _statement_writes(s)]
    assert not mutating, (
        "a raw-handle query MUTATES; the raw handle carries no §17.1 door, so "
        f"this write is undeclarable by construction: {mutating}"
    )


def _funnel_callers(tree: ast.Module) -> set[str]:
    owner = _enclosing_functions(tree)
    callers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "_run":
            callers.add(owner.get(id(node), "<module>"))
    return callers


def test_every_funnel_caller_is_covered_or_stated():
    """AST vs the two walks: a NEW `_run`-calling function fails here instead of
    being silently uncovered — which is what makes the declaration's "the class
    check is the counterweight" claim true rather than aspirational."""
    callers = _funnel_callers(_module_tree())

    covered = (_EXERCISED_WRITERS | _EXERCISED_READERS | set(_STATED_OTHERS))
    assert callers == covered, (
        "the funnel's caller set drifted from what this suite covers/excuses: "
        f"unseen={sorted(callers - covered)} stale={sorted(covered - callers)}"
    )


def test_the_funnel_census_rejects_a_new_uncovered_caller():
    """Negative control: a new `_run` caller that is not in the covered set is
    still reported as unseen."""
    tree = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def create_subscription(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def unseen_writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n")
    callers = _funnel_callers(tree)
    covered = (_EXERCISED_WRITERS | _EXERCISED_READERS | set(_STATED_OTHERS))
    assert callers - covered == {"unseen_writer"}, (
        "a new uncovered `_run` caller would pass the census: "
        f"unseen={sorted(callers - covered)}")


def _statement_text(call: ast.Call) -> str | None:
    """The literal statement a `_run`-shaped call passes, or `None` if unknowable.

    The statement is the first ARGUMENT THAT IS A STRING — `_run(proj, cypher,
    params)` puts the projection first, so reading `args[0]` would render `proj`.
    A `JoinedStr` is RENDERED against the module's own namespace (the same
    `_render_fstring` the raw-handle pin uses), so the `_DUE_PREDICATE`
    statements still classify as reads. An interpolated part that cannot be
    rendered (`f"... {update_clause}"` with a local) has no knowable text, and
    `None` is then treated as MUTATING — the pin fails closed rather than
    dropping the interpolation and calling a writer read-only. The same holds
    for an argument that is a variable (`ensure_subscription_schema`'s loop
    `stmt`).
    """
    for arg in call.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.JoinedStr):
            if any(isinstance(v, ast.FormattedValue) for v in arg.values):
                return _render_fstring(arg)
            parts = [v.value for v in arg.values
                     if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            return " ".join(parts)
    return None


def _write_path_functions(tree: ast.Module) -> frozenset[str]:
    """Functions that issue a MUTATING statement through `_run` — derived.

    Uses `_statement_writes`, the same predicate `_run` gates on, so the pin and
    the funnel cannot disagree about what a write is. A statement that cannot be
    rendered (a local-variable interpolation, `ensure_subscription_schema`'s
    loop `stmt`) fails CLOSED into this set, so a read-only caller with an
    unrenderable f-string (`count_subscriptions`) is conservatively treated as
    a writer; that only tightens the swallow pin (it must arm any handler it
    has). A module-constant f-string renders, so a read-only caller like
    `_due_subscriptions` stays out.
    """
    out = {"_run"}
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_run"):
                continue
            text = _statement_text(node)
            if text is None or _statement_writes(text):
                out.add(fn.name)
                break
    return frozenset(out)


def _try_body_ids(node: ast.Try) -> set[int]:
    """Ids of every node in a `try`'s GUARDED body — not `else`/`finally`.

    A raise inside `finally:` is NOT caught by that `try`'s handlers, so a
    line-range containment test would let a call there count as guarded and pass
    the pin on code that violates its own contract (#9233 review round 4).
    """
    ids: set[int] = set()
    for stmt in node.body:
        for child in ast.walk(stmt):
            ids.add(id(child))
    return ids


def _handler_type_names(node: ast.expr | None) -> set[str]:
    """Every exception-class name a handler's `type` expression can match.

    Official `ast` grammar: `ExceptHandler(expr? type, identifier? name, stmt* body)`;
    the type expression is a `Name` (`DirectCacheWriteRefused`), an `Attribute`
    (`projection.DirectCacheWriteRefused`), or a `Tuple` of them. Tuple `elts`
    can nest in the AST, but CPython rejects a nested tuple when MATCHING the
    handler (`TypeError: catching classes that do not inherit from
    BaseException`), so the names are still collected for coverage detection
    while `_invalid_handler_type` makes the shape unable to ARM a try.
    """
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.Tuple):
        names: set[str] = set()
        for elt in node.elts:
            names |= _handler_type_names(elt)
        return names
    return set()


#: Builtin type names that are NOT `BaseException` subclasses (derived, never a
#: hand-typed list). A handler naming one (`except object:`, `except int:`)
#: raises `TypeError` while MATCHING and replaces the refusal instead of
#: propagating it, so it can never arm a try — the same shape as a literal.
_NON_EXCEPTION_BUILTINS = frozenset(
    name for name, obj in vars(builtins).items()
    if isinstance(obj, type) and not issubclass(obj, BaseException))


class _AliasMap(dict):
    """Alias map plus shape facts about assignment aliases.

    `invalid`: names whose assigned VALUE has an except-type shape CPython
    rejects at matching time (a nested tuple, a list, a literal, a
    non-exception builtin, a union/binop expression). `tuple_aliases`: names
    whose value is a (flat) tuple, so using such a name as an ELEMENT of another
    tuple nests the tuple at runtime (`except (REFUSALS,)`) and is likewise
    invalid. A bare CALL RHS is deliberately NOT here: it might return a class
    at runtime, so it stays opaque-but-armable (fail-closed on refusals).
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.invalid: set[str] = set()
        self.tuple_aliases: set[str] = set()


def _invalid_handler_type(node: ast.expr | None, aliases=None) -> bool:
    """Is this handler `type` a shape CPython rejects at exception matching?

    `except ((A, B), C):` parses, but its tuple member is a tuple — not an
    exception class — so matching any exception raises `TypeError` instead of
    running the handler; the same holds for a tuple member that is any other
    non-name expression (`except (DirectCacheWriteRefused, None):`), or a
    TUPLE ALIAS used as a tuple element (`except (REFUSALS,)`). Such a clause
    can never propagate the refusal it names, so it must not arm a try (and
    must still be reported as unarmed). Only `Name`, `Attribute`, and a flat
    `Tuple` of them can resolve to an exception class here, so anything else
    is fail-closed.
    """
    if node is None:
        return False
    invalid = getattr(aliases, "invalid", set())
    tuple_aliases = getattr(aliases, "tuple_aliases", set())
    if isinstance(node, ast.Tuple):
        for elt in node.elts:
            if isinstance(elt, ast.Tuple) or _invalid_handler_type(elt, aliases):
                return True
            if (isinstance(elt, ast.Name) and elt.id in tuple_aliases) or \
               (isinstance(elt, ast.Attribute) and elt.attr in tuple_aliases):
                return True
        return False
    if isinstance(node, ast.Name):
        return node.id in invalid or node.id in _NON_EXCEPTION_BUILTINS
    if isinstance(node, ast.Attribute):
        return node.attr in invalid or node.attr in _NON_EXCEPTION_BUILTINS
    return True


#: The refusal classes the write path must re-raise ahead of any broad clause.
_REQUIRED_REFUSALS = frozenset({
    "DirectCacheWriteRefused", "CoordinationUnavailable",
})

#: The names that catch (near-)everything, REFUSALS INCLUDED. The exception
#: GROUP names are deliberately NOT here: a plain refusal is not an
#: `ExceptionGroup`, so `except ExceptionGroup: ...` lets it fall through to the
#: next clause — treating it as broad would credit a later swallowing handler.
_BROAD_NAMES = frozenset({"Exception", "BaseException"})

#: Every ANCESTOR class name of each refusal class (derived from the imported
#: classes, never a hand-typed list): `except RuntimeError:` (or `except
#: Exception:`) catches the refusal too, so a catcher that names an ancestor is
#: treated as a catcher of that refusal — it must bare-raise to be armed. Only
#: `BaseException` subclasses count: `object` is in every MRO but catching it is
#: a `TypeError`, not a catch.
_REFUSAL_ANCESTORS: dict[str, frozenset[str]] = {
    cls.__name__: frozenset(
        base.__name__ for base in cls.__mro__[1:]
        if isinstance(base, type) and issubclass(base, BaseException))
    for cls in (DirectCacheWriteRefused, CoordinationUnavailable)
}


def _expr_canonical_names(node: ast.expr | None,
                          aliases: dict[str, frozenset[str]]) -> frozenset[str]:
    """Canonical class names an expression resolves to through `aliases`.

    A `Name` resolves through the alias map (`REFUSALS` -> both required
    classes, `Refused` -> one); an `Attribute` resolves by its attribute name
    (`mod.DirectCacheWriteRefused`); a `Tuple` is the union of its elements.
    """
    if isinstance(node, ast.Name):
        return aliases.get(node.id, frozenset({node.id}))
    if isinstance(node, ast.Attribute):
        return aliases.get(node.attr, frozenset({node.attr}))
    if isinstance(node, ast.Tuple | ast.List):
        names: set[str] = set()
        for elt in node.elts:
            names |= _expr_canonical_names(elt, aliases)
        return frozenset(names)
    return frozenset()


def _assignment_shape(value: ast.expr, aliases: _AliasMap) -> tuple[bool, bool]:
    """(shape_valid, is_tuple) for an assignment VALUE used as an except type.

    A flat tuple of class names is valid; a nested tuple (including a tuple
    ALIAS used as an element) or any non-class expression is a `TypeError` at
    matching time. `is_tuple` lets a chained alias carry the tuple shape.
    """
    invalid = aliases.invalid
    tuple_aliases = aliases.tuple_aliases
    if isinstance(value, ast.Name):
        return ((value.id not in invalid
                 and value.id not in _NON_EXCEPTION_BUILTINS),
                (value.id in tuple_aliases))
    if isinstance(value, ast.Attribute):
        return ((value.attr not in invalid
                 and value.attr not in _NON_EXCEPTION_BUILTINS),
                (value.attr in tuple_aliases))
    if isinstance(value, ast.List):
        # A list is never a valid exception type at matching time (TypeError),
        # even though it is ordered like a tuple: invalid, and tuple-shaped so
        # a chained alias/element use stays fail-closed.
        return False, True
    if isinstance(value, ast.Tuple):
        ok = True
        for elt in value.elts:
            if isinstance(elt, ast.Tuple):
                ok = False
            elif isinstance(elt, ast.Name):
                ok = (ok and elt.id not in invalid
                      and elt.id not in tuple_aliases
                      and elt.id not in _NON_EXCEPTION_BUILTINS)
            elif isinstance(elt, ast.Attribute):
                ok = (ok and elt.attr not in invalid
                      and elt.attr not in tuple_aliases
                      and elt.attr not in _NON_EXCEPTION_BUILTINS)
            else:
                ok = False
        return ok, True
    return False, False



def _definitely_not_class(node: ast.expr) -> bool:
    """Is this RHS value KNOWN to be something no `except` clause can catch?

    A literal (`R = None`, `R = 42`, `R = "x"`, `R = {}`), a comprehension, a
    LIST (never a valid exception type), a TUPLE with a known non-class member
    (`except (A, None)` is a `TypeError`), or an OPERATOR expression (`A | B`
    is a `types.UnionType`, not a class) can never match, so `except R:` raises
    `TypeError` while matching and replaces the refusal — the alias must be
    INVALID, not merely opaque. A bare CALL (`R = tuple([...])`) is left
    opaque-but-armable: it could return a class at runtime, so it still fails
    closed on refusals without being rejected outright.
    """
    if isinstance(
        node, ast.Constant | ast.Dict | ast.Set | ast.List | ast.ListComp
        | ast.SetComp | ast.DictComp | ast.GeneratorExp | ast.JoinedStr
        | ast.BinOp | ast.UnaryOp | ast.BoolOp | ast.Compare | ast.Lambda):
        return True
    if isinstance(node, ast.Tuple):
        return any(_definitely_not_class(elt) for elt in node.elts)
    return False


def _expr_is_resolvable(node: ast.expr) -> bool:
    """Does this expression have a statically nameable exception-class shape?

    `Name`/`Attribute` resolve by name; a `Tuple`/`List` only resolves when
    EVERY element does. Any other shape (`Call`, `Subscript`, `BinOp`, ...) is
    opaque: its runtime value could be a refusal class or an ancestor, so an
    alias bound to it must fail closed (`_REQUIRED_REFUSALS`) rather than be
    read as an unrelated class that turns the pin off.
    """
    if isinstance(node, ast.Name | ast.Attribute):
        return True
    if isinstance(node, ast.Tuple | ast.List):
        return all(_expr_is_resolvable(elt) for elt in node.elts)
    return False


def _assignment_target_names(target: ast.expr) -> list[str]:
    """Every name an assignment target binds (`Name`, attribute attr, tuple)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [target.attr]
    if isinstance(target, ast.Starred):
        return _assignment_target_names(target.value)
    if isinstance(target, ast.Tuple | ast.List):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_assignment_target_names(elt))
        return names
    return []


def _assignment_bindings(target: ast.expr,
                         value: ast.expr | None
                         ) -> list[tuple[str, ast.expr | None]]:
    """(name, value-expression) pairs an assignment binds.

    A `None` value means OPAQUE (fail-closed): a starred or length-mismatched
    unpacking binds names whose runtime value cannot be paired to an element.
    """
    if isinstance(target, ast.Name | ast.Attribute):
        return [(name, value) for name in _assignment_target_names(target)]
    if isinstance(target, ast.Tuple | ast.List):
        if (isinstance(value, ast.Tuple | ast.List)
                and len(target.elts) == len(value.elts)
                and not any(isinstance(elt, ast.Starred)
                            for elt in target.elts)):
            pairs: list[tuple[str, ast.expr | None]] = []
            for t, v in zip(target.elts, value.elts, strict=True):
                pairs.extend(_assignment_bindings(t, v))
            return pairs
        return [(name, None) for name in _assignment_target_names(target)]
    if isinstance(target, ast.Starred):
        return [(name, None) for name in _assignment_target_names(target)]
    return []


def _refusal_aliases(tree: ast.Module) -> dict[str, frozenset[str]]:
    """Local names that resolve to a refusal class, an ancestor, or a broad one.

    Covers `from ... import Class [as X]`, plain assignments
    (`Refused = DirectCacheWriteRefused`, `Refused = mod.DirectCacheWriteRefused`),
    TUPLE aliases (`REFUSALS = (CoordinationUnavailable,
    DirectCacheWriteRefused)` then `except REFUSALS:`), tuple/list unpacking
    (`COORD, DIRECT = ...`), walrus bindings, and attribute assignment targets
    (`E.REFUSALS = ...`) in both module-level and function-local scopes;
    attribute references (`module.Class`) match through the attribute name and
    the canonical class name. Aliasing an ANCESTOR or a BROAD name resolves the
    same way, so `except E: pass` cannot hide a swallowed refusal behind a
    rename or a shared constant. An assignment whose RHS cannot be statically
    resolved (`tuple([...])`, a call, a starred unpacking) fails CLOSED by
    aliasing the name to `_REQUIRED_REFUSALS` — a handler naming it is at risk
    for every refusal instead of silently unrelated. Each local name maps to
    the SET of canonical names it resolves to (a tuple alias carries more than
    one).
    """
    known = set(_REQUIRED_REFUSALS) | set(_BROAD_NAMES)
    for ancestors in _REFUSAL_ANCESTORS.values():
        known |= set(ancestors)
    aliases = _AliasMap({name: frozenset({name}) for name in known})

    bindings: list[tuple[str, ast.expr | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name in known:
                    aliases[bound] = frozenset({alias.name})
                elif alias.name in _NON_EXCEPTION_BUILTINS:
                    # `from builtins import object as O` binds a non-class; an
                    # `except O:` is a matching-time TypeError, never an arm.
                    aliases.invalid.add(bound)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                bindings.extend(_assignment_bindings(target, node.value))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                bindings.extend(_assignment_bindings(node.target, node.value))
        elif isinstance(node, ast.NamedExpr):
            bindings.extend(_assignment_bindings(node.target, node.value))
        elif isinstance(node, ast.AugAssign | ast.For | ast.AsyncFor):
            bindings.extend(
                (n, None) for n in _assignment_target_names(node.target))
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    bindings.extend(
                        (n, None)
                        for n in _assignment_target_names(item.optional_vars))
        elif isinstance(node, ast.comprehension):
            bindings.extend(
                (n, None) for n in _assignment_target_names(node.target))
        elif (isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar)
              and node.name):
            bindings.append((node.name, None))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bindings.append((node.rest, None))
        elif isinstance(node, ast.arg):
            bindings.append((node.arg, None))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                bindings.append((bound, None))
                # An imported binding is a MODULE, never an exception class:
                # `except mod:` raises TypeError while matching.
                aliases.invalid.add(bound)

    # MONOTONIC fixed point: each name's canonical set only GROWS (and the
    # shape sets only ever ADD members), so a rename cycle or alternating
    # assignments (`Refused = A; Refused = B`) terminate, and an assignment
    # to a seeded class name (`Exception = RuntimeError`) cannot shrink it
    # out of the broad/refusal/ancestor classification.
    changed = True
    while changed:
        changed = False
        for name, value in bindings:
            if value is None or not _expr_is_resolvable(value):
                # Opaque binding (`tuple([...])`, a call, a starred or
                # length-mismatched unpacking): fail CLOSED by treating the
                # name as a catcher of every required refusal. A bare raise
                # under it is still a real re-raise, so it stays armable.
                resolved = frozenset(_REQUIRED_REFUSALS)
                merged = aliases.get(name, frozenset()) | resolved
                if aliases.get(name) != merged:
                    aliases[name] = merged
                    changed = True
                # Unknown shape may be a flat tuple: as a tuple ELEMENT
                # (`except (R,)`) it would nest and be a TypeError, so it must
                # not arm a tuple clause. Direct `except R: raise` stays valid.
                if name not in aliases.tuple_aliases:
                    aliases.tuple_aliases.add(name)
                    changed = True
                # A known non-class literal (`R = None`) can never match: a
                # handler naming it is a TypeError at matching time, never an
                # arm — unlike a call, which might still return a class.
                if (value is not None and _definitely_not_class(value)
                        and name not in aliases.invalid):
                    aliases.invalid.add(name)
                    changed = True
                continue
            resolved = frozenset(_expr_canonical_names(value, aliases) & known)
            shape_valid, is_tuple = _assignment_shape(value, aliases)
            merged = aliases.get(name, frozenset()) | resolved
            if merged and aliases.get(name) != merged:
                aliases[name] = merged
                changed = True
            if not shape_valid and name not in aliases.invalid:
                aliases.invalid.add(name)
                changed = True
            if is_tuple and name not in aliases.tuple_aliases:
                aliases.tuple_aliases.add(name)
                changed = True
    return aliases


def _handler_target_refusals(node: ast.expr | None,
                            aliases: dict[str, frozenset[str]]) -> set[str]:
    """Refusal classes a handler NAMES or inherits, even in an invalid shape.

    A nested exception tuple or any other non-class expression (Python 3.12
    union expression, literal, call) is a `TypeError` at matching time, so the
    refusal it would otherwise catch never propagates: EVERY required refusal is
    at risk, not only the names it happens to spell. An ancestor name
    (`RuntimeError`) catches the refusal at runtime even though it never names
    it, so it puts the class in play too. Used to decide which classes a handler
    puts in play, never to credit one as a re-raise arm.
    """
    if _invalid_handler_type(node, aliases):
        return set(_REQUIRED_REFUSALS)
    targets: set[str] = set()
    for name in _handler_type_names(node):
        for canonical in aliases.get(name, frozenset({name})):
            if canonical in _REQUIRED_REFUSALS:
                targets.add(canonical)
                continue
            targets |= {cls for cls, ancestors in _REFUSAL_ANCESTORS.items()
                        if canonical in ancestors}
    return targets


def _handler_refusal_classes(node: ast.expr | None,
                             aliases: dict[str, frozenset[str]]) -> set[str]:
    """Canonical refusal classes this handler's `type` actually catches.

    A nested-tuple type catches nothing (it raises `TypeError`), so it returns
    no classes: the site stays reported rather than certified.
    """
    if _invalid_handler_type(node, aliases):
        return set()
    return _handler_target_refusals(node, aliases)


def _refusal_arm_classes(handler: ast.ExceptHandler,
                         aliases: dict[str, frozenset[str]]) -> set[str]:
    """Required refusal classes this handler re-raises with a bare `raise`."""
    if not _has_bare_raise(handler.body):
        return set()
    return _handler_refusal_classes(handler.type, aliases)


def _unarmed_refusals(handlers: list[ast.ExceptHandler],
                      aliases: dict[str, frozenset[str]]) -> set[str]:
    """Required refusal classes this try swallows or fails to re-raise.

    ORDER MATTERS: a broad `except Exception` placed BEFORE the refusal arm
    swallows the refusal at runtime even though the arm exists in the same try.
    Per class, the FIRST handler that can catch it decides: a bare-raise refusal
    arm covers it; a broad clause or a catcher that does not bare-raise leaves
    it unarmed. A class no handler can catch (and no broad clause catches) is not
    at risk and is not reported.
    """
    first_broad = next(
        (i for i, h in enumerate(handlers) if _is_broad_handler(h, aliases)),
        None)
    scan = handlers if first_broad is None else handlers[:first_broad]
    # A broad clause that itself UNCONDITIONALLY bare-raises propagates every
    # refusal it catches, so it is a valid arm — the same shape
    # `_refusal_arm_classes` credits for `except Exception: raise`.
    broad_arm = (first_broad is not None
                 and _has_bare_raise(handlers[first_broad].body)
                 and not _invalid_handler_type(handlers[first_broad].type,
                                               aliases))
    missing: set[str] = set()
    for cls in _REQUIRED_REFUSALS:
        at_risk = first_broad is not None
        covered = broad_arm
        for handler in scan:
            if cls not in _handler_target_refusals(handler.type, aliases):
                continue
            at_risk = True
            covered = (_has_bare_raise(handler.body)
                       and not _invalid_handler_type(handler.type, aliases))
            break
        if at_risk and not covered:
            missing.add(cls)
    return missing


def _try_is_refusal_armed(handlers: list[ast.ExceptHandler],
                          aliases: dict[str, frozenset[str]]) -> bool:
    """Every required refusal class is covered by a bare-raise arm ahead of any
    broad clause — or by that broad clause itself when it bare-raises.

    FIRST CATCHER WINS, per class: a refusal-catching clause that swallows
    SHADOWS a later bare-raise arm for the same class (the later one is dead
    code), so the union of every arm in the try would be a false pass.
    """
    first_broad = next(
        (i for i, h in enumerate(handlers) if _is_broad_handler(h, aliases)),
        len(handlers))
    broad_arm = (first_broad < len(handlers)
                 and _has_bare_raise(handlers[first_broad].body)
                 and not _invalid_handler_type(handlers[first_broad].type,
                                               aliases))
    covered: set[str] = set()
    for cls in _REQUIRED_REFUSALS:
        decided = False
        for handler in handlers[:first_broad]:
            if cls not in _handler_target_refusals(handler.type, aliases):
                continue
            decided = True
            if (_has_bare_raise(handler.body)
                    and not _invalid_handler_type(handler.type, aliases)):
                covered.add(cls)
            break
        if not decided and broad_arm:
            covered.add(cls)
    return _REQUIRED_REFUSALS.issubset(covered)


#: The reachable TERMINATIONS of a block, as a set — one term per path.
#: `"raise"`: that path re-raises the refusal bare. `"exit"`: that path leaves the
#: handler without propagating it (`break`/`return`/`continue`/`raise OtherError`)
#: — the swallow. `"fall"`: that path reaches the end of the block and the handler
#: completes normally — also the swallow.
_RAISE_T = "raise"
_EXIT_T = "exit"
_FALL_T = "fall"


def _block_terms(stmts) -> frozenset[str]:
    """The set of reachable terminations of a statement list, in order.

    PATH-SENSITIVE on purpose: a bare `raise` re-raises only when control
    actually REACHES it, and the handler is armed only when EVERY path through
    it does. A set (not a single outcome) is what makes a CONDITIONAL exit
    visible: `if flag: break` followed by `raise` terminates in `{"exit",
    "raise"}` — one path scatters the refusal — so the handler is unarmed
    (#18130 review: a `break` before the schema handler's bare raise left the
    index unbuilt while this pin still called the handler armed).
    """
    cur: frozenset[str] = frozenset({_FALL_T})
    for stmt in stmts:
        if _FALL_T not in cur:
            break                  # nothing after this statement is reachable
        cur = (cur - {_FALL_T}) | _stmt_terms(stmt)
    return cur


def _stmt_terms(stmt) -> frozenset[str]:
    if isinstance(stmt, ast.Raise):
        if stmt.exc is None and stmt.cause is None:
            return frozenset({_RAISE_T})
        return frozenset({_EXIT_T})   # `raise OtherError` replaces the refusal
    if isinstance(stmt, ast.Return | ast.Break | ast.Continue):
        return frozenset({_EXIT_T})
    if isinstance(stmt, ast.If):
        # No `else` means the false path falls through to the next statement.
        return (_block_terms(stmt.body)
                | (_block_terms(stmt.orelse) if stmt.orelse
                   else frozenset({_FALL_T})))
    if isinstance(stmt, ast.With | ast.AsyncWith):
        # A context manager can SUPPRESS the in-flight exception on exit
        # (`with contextlib.suppress(Exception): raise` swallows the refusal),
        # so a raise inside a `with` NEVER credits a handler as armed. The body
        # terms are still unioned so an exit inside it stays visible in a
        # `finally:` probe.
        return _block_terms(stmt.body) | frozenset({_FALL_T})
    if isinstance(stmt, ast.For | ast.AsyncFor | ast.While):
        # A loop may execute zero times (so its bare raise does not cover the
        # path) but an EXIT inside it — or in its `else:` — is a real exit, so
        # surface it for the `finally:` probe.
        terms = _block_terms(stmt.body) | frozenset({_FALL_T})
        if stmt.orelse:
            terms |= _block_terms(stmt.orelse)
        return terms
    if isinstance(stmt, ast.Match):
        # Without an unguarded wildcard case a value can fall through, and a
        # guarded `case _ if flag` can fail its guard.
        exhaustive = (stmt.cases
                      and any(isinstance(c.pattern, ast.MatchAs)
                              and c.pattern.pattern is None
                              and c.guard is None for c in stmt.cases)
                      and not any(c.guard is not None for c in stmt.cases))
        terms: frozenset[str] = frozenset()
        for case in stmt.cases:
            terms |= _block_terms(case.body)
        return terms if exhaustive else terms | {_FALL_T}
    if isinstance(stmt, ast.Try | ast.TryStar):
        # A `finally` that EXITS discards the in-flight exception (the refusal),
        # so it overrides whatever the body did. A bare `raise` in `finally`
        # re-raises the IN-FLIGHT exception — which is only the refusal when the
        # body did not replace it — so the body's own terms still decide.
        # Otherwise a `try` with handlers or an `else` can swallow on its own,
        # so it stays fail-closed (unarmed).
        if stmt.finalbody and _EXIT_T in _block_terms(stmt.finalbody):
            return frozenset({_EXIT_T})
        if stmt.handlers or stmt.orelse:
            # Fail-closed for ARMING (a handler or `else` can complete
            # normally), but an exit inside the body, a handler, or the `else`
            # is still surfaced so a `finally:` probe sees it.
            terms = _block_terms(stmt.body) | frozenset({_FALL_T})
            for handler in stmt.handlers:
                terms |= _block_terms(handler.body)
            if stmt.orelse:
                terms |= _block_terms(stmt.orelse)
            return terms
        return _block_terms(stmt.body)
    # Loops may execute zero times or `break` out, and a nested function's
    # `raise` is not this handler's; both credit nothing.
    return frozenset({_FALL_T})


def _has_bare_raise(stmts) -> bool:
    """Does EVERY path through this handler block reach a bare `raise`?

    `ast.Raise.exc is None and cause is None` is the AST shape of bare `raise`;
    any other termination (`exit` or `fall`) on ANY path makes it unarmed.
    """
    return _block_terms(stmts) == frozenset({_RAISE_T})


def _is_broad_handler(handler: ast.ExceptHandler,
                      aliases: dict[str, frozenset[str]] | None = None) -> bool:
    """Does this clause catch (near-)everything, REFUSALS included?

    A bare `except:`, `except Exception`, `except BaseException`, and a tuple
    that contains any of them (`except (Exception, OSError):`) — including
    attribute spellings, nested tuples, and aliased imports/assignments
    (`aliases`). The exception GROUP names are not broad here: they do not catch
    a plain refusal.
    """
    if handler.type is None:
        return True
    aliases = aliases or {}
    names: set[str] = set()
    for name in _handler_type_names(handler.type):
        names |= aliases.get(name, frozenset({name}))
    return bool(names & _BROAD_NAMES)


def _try_finally_exits(node: ast.Try | ast.TryStar) -> bool:
    """Does this try's own `finally:` exit (`return`/`break`/`continue`, or
    `raise Other`)? CPython DISCARDS the in-flight exception then, so a refusal
    propagating out of the body or a handler is swallowed one level up — the
    same shape `_stmt_terms` rejects inside a handler body.
    """
    return bool(node.finalbody) and _EXIT_T in _block_terms(node.finalbody)


def _with_ancestor_ids(fn: ast.AST) -> set[int]:
    """Ids of every node inside a `with`/`async with` in this function subtree.

    A context manager can suppress the in-flight refusal on exit
    (`with contextlib.suppress(Exception): try: writer() except ...: raise`),
    so a try nested under a `with` is never credited as guarding a write — the
    same rule `_stmt_terms` applies to a `with` inside a handler body.
    """
    ids: set[int] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.With | ast.AsyncWith):
            for child in ast.walk(node):
                if child is not node:
                    ids.add(id(child))
    return ids


def _write_path_call_ids(stmts, write_path) -> set[int]:
    """Ids of the write-path calls (`_run` or a derived writer) in a block."""
    ids: set[int] = set()
    for stmt in stmts:
        for child in ast.walk(stmt):
            if (isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Name)
                    and child.func.id in write_path):
                ids.add(id(child))
    return ids


def _swallowing_write_path_handlers(
        tree: ast.Module) -> tuple[list[str], frozenset[str]]:
    """Write-path try blocks that swallow a required refusal."""
    write_path = _write_path_functions(tree)
    aliases = _refusal_aliases(tree)
    offenders: list[str] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        inside_with = _with_ancestor_ids(fn)
        protected: set[int] = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Try | ast.TryStar):
                protected |= _try_body_ids(node)
            if not isinstance(node, ast.Try | ast.TryStar):
                continue
            call_ids = _write_path_call_ids(node.body, write_path)
            if not call_ids:
                continue        # not a write-path handler
            # `except*` wraps a plain refusal in an ExceptionGroup, so a bare
            # `raise` there is NOT the refusal the upstream arms catch; a `with`
            # (around the try OR around the write inside it) can have the
            # refusal suppressed on exit.
            if (isinstance(node, ast.TryStar)
                    or id(node) in inside_with
                    or bool(call_ids & inside_with)
                    or _try_finally_exits(node)
                    or _unarmed_refusals(node.handlers, aliases)):
                offenders.append(f"{fn.name}:{node.lineno}")
        # A write-path call wrapped in a `with` and sitting in NO try body at
        # all: the context manager can suppress the refusal with no arm anywhere.
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in write_path
                    and id(node) in inside_with
                    and id(node) not in protected):
                offenders.append(f"{fn.name}:{node.lineno}")
    return offenders, write_path


def _call_names(stmts) -> set[str]:
    names: set[str] = set()
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                names.add(node.func.id)
    return names


def test_every_ordinary_failure_handler_on_the_write_path_re_raises_refusals():
    """`_run`'s docstring claims EVERY ordinary-failure handler on this path
    re-raises a refusal ahead of its broad clause — executable here, not prose.

    The claim used to carry a count of two handlers while five existed, which is
    how an audit reads "covered" without looking at the prune / receipt /
    `_mark_failed` sites. The count is gone; this pin is what makes the
    replacement sentence checkable (#9233 review round 4). The write-path set is
    DERIVED from the classifier, so a new writer is inspected the moment it
    exists rather than when someone remembers to add it here.

    MUTATION: delete a `DirectCacheWriteRefused`/`CoordinationUnavailable`
    re-raise arm (the prune's, or `_mark_delivered`'s receipt), reorder a broad
    clause ahead of the arm, or change a broad clause to `except (Exception,
    OSError):` — this test names the site.
    """
    tree = _module_tree()
    offenders, write_path = _swallowing_write_path_handlers(tree)

    assert not offenders, (
        "a handler on the write path swallows a refusal — it must re-raise "
        "`DirectCacheWriteRefused` and `CoordinationUnavailable` ahead of its "
        f"broad clause: {offenders} "
        f"(derive-checked write path: {sorted(write_path)})"
    )


def test_every_dispatch_write_is_refusal_armed():
    """The dispatch LOOP must not let an ordinary failure end the pass, and must
    not let a refusal be swallowed: every `_mark_*` call and the passive-page
    `_run` cursor write in `dispatch_pending` sits inside a `try` BODY that
    carries the refusal arm (a call in the same try's `finally:` is not guarded
    — a raise there bypasses its handlers).

    RED before the fix: the undecryptable-secret branch's `_mark_failed` call had
    no `try` at all, so a graph hiccup there escaped the loop and aborted every
    remaining subscription (#9233 review round 4).
    """
    tree = _module_tree()
    aliases = _refusal_aliases(tree)
    dispatch = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "dispatch_pending")
    guarded: set[int] = set()
    inside_with = _with_ancestor_ids(dispatch)
    for node in ast.walk(dispatch):
        if isinstance(node, ast.Try) and _try_is_refusal_armed(
                node.handlers, aliases) and not _try_finally_exits(node) \
                and id(node) not in inside_with:
            guarded |= _try_body_ids(node)

    unguarded = [
        f"{node.func.id}:{node.lineno}"
        for node in ast.walk(dispatch)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"_mark_failed", "_mark_delivered", "_run"}
        and (id(node) not in guarded or id(node) in inside_with)
    ]
    assert not unguarded, (
        "a dispatch write is outside every refusal-armed try: an ordinary "
        "failure there aborts the rest of the pass, and a refusal there is "
        f"swallowed: {unguarded}"
    )


def test_the_refusal_arm_detector_handles_tuples_and_rejects_disguised_swallows():
    """Positive and negative controls for the AST matcher itself.

    Positive: `except (CoordinationUnavailable, DirectCacheWriteRefused): raise`
    (#17981's shape), attribute spellings, and aliased imports are refusal arms
    for BOTH required classes. Negative: a tuple that omits a required class, a
    nested exception tuple (a `TypeError` at matching time, never a re-raise), a
    handler that catches the refusal without a REACHABLE unconditional bare
    `raise` (logs, passes, `raise OtherError`, `break` before the raise, or an
    `if flag: raise` with no `else`), or a broad clause placed before the arm
    does NOT arm the try.
    """
    def _handlers(source: str) -> tuple[list[ast.ExceptHandler], dict[str, str]]:
        tree = ast.parse(source)
        handlers = [n for n in ast.walk(tree)
                    if isinstance(n, ast.ExceptHandler)]
        return handlers, _refusal_aliases(tree)

    for source, expected in (
        ("try:\n pass\nexcept DirectCacheWriteRefused:\n raise\n",
         {"DirectCacheWriteRefused"}),
        # a `finally: raise` re-raises the refusal when the body kept it intact
        ("try:\n pass\nexcept (CoordinationUnavailable, "
         "DirectCacheWriteRefused):\n try:\n  raise\n finally:\n  raise\n",
         set(_REQUIRED_REFUSALS)),
        ("try:\n pass\nexcept projection.DirectCacheWriteRefused:\n raise\n",
         {"DirectCacheWriteRefused"}),
        ("try:\n pass\nexcept (CoordinationUnavailable, "
         "DirectCacheWriteRefused):\n raise\n",
         set(_REQUIRED_REFUSALS)),
        # an exhaustive `if`/`else` where BOTH paths bare-raise is a re-raise
        ("try:\n pass\nexcept (CoordinationUnavailable, "
         "DirectCacheWriteRefused):\n if flag:\n  raise\n else:\n  raise\n",
         set(_REQUIRED_REFUSALS)),
        ("from tortoise.projection import DirectCacheWriteRefused as Refused\n"
         "from tortoise.hosted_coordination import CoordinationUnavailable as CU\n"
         "try:\n pass\nexcept (CU, Refused):\n raise\n",
         set(_REQUIRED_REFUSALS)),
        # an ANCESTOR of both refusals catches them too, so a bare raise there
        # is a real arm (the swallowed form is in the negative list below)
        ("try:\n pass\nexcept RuntimeError:\n raise\n",
         set(_REQUIRED_REFUSALS)),
        # `Exception` is an ancestor of both refusals, so a bare raise under a
        # tuple naming it re-raises them (it is not a "missing" arm)
        ("try:\n pass\nexcept (Exception, CoordinationUnavailable):\n raise\n",
         set(_REQUIRED_REFUSALS)),
    ):
        handlers, aliases = _handlers(source)
        assert _refusal_arm_classes(handlers[0], aliases) == expected, source

    for source in (
        # tuple that omits DirectCacheWriteRefused — catches only the other class
        "try:\n pass\nexcept (CoordinationUnavailable, ValueError):\n raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, ValueError, OSError):"
        "\n raise\n",
    ):
        handlers, aliases = _handlers(source)
        assert _refusal_arm_classes(
            handlers[0], aliases) == {"CoordinationUnavailable"}, source

    # Every one of these must yield EMPTY coverage — asserting only "not both"
    # would let a matcher that accepts any `raise` or descends into nested
    # functions pass vacuously.
    for source in (
        # a nested exception tuple is a TypeError at matching time
        "try:\n pass\nexcept ((CoordinationUnavailable, "
        "DirectCacheWriteRefused), ValueError):\n raise\n",
        # a non-class member in the tuple is ALSO a TypeError at matching time
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused, None):\n raise\n",
        # a superclass catcher that SWALLOWS a refusal is not an arm
        "try:\n pass\nexcept RuntimeError:\n pass\n",
        # a union-expression handler type is a TypeError at matching time
        "try:\n pass\nexcept (CoordinationUnavailable | "
        "DirectCacheWriteRefused):\n raise\n",
        # a suppressing context manager swallows the refusal inside the `with`
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        " with contextlib.suppress(Exception):\n  raise\n",
        # the raise is syntactically present but UNREACHABLE
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n break\n raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n return\n raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n continue\n raise\n",
        # a CONDITIONAL exit before the raise swallows it on that path
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n if flag:\n  break\n raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n if flag:\n  return\n raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n if flag:\n  raise OtherError\n raise\n",
        # a `finally` that exits discards the in-flight refusal
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n try:\n  raise\n finally:\n  return\n",
        # a CONDITIONAL raise does not cover the false path
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n if flag:\n  raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n if flag:\n  raise\n else:\n  pass\n",
        # a guarded wildcard match is not exhaustive
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n match v:\n  case _ if flag:\n   raise\n",
        # a `finally: raise` re-raises the IN-FLIGHT exception, so a body that
        # raised something else (or a call that might) still swallows the refusal
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n try:\n  raise OtherError\n"
        " finally:\n  raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n try:\n  cleanup()\n"
        " finally:\n  raise\n",
        "try:\n pass\nexcept DirectCacheWriteRefused:\n pass\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n logger.warning('swallowed')\n",
        "try:\n pass\nexcept DirectCacheWriteRefused:\n"
        " raise RuntimeError('replaced')\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n raise RuntimeError('replaced')\n",
        "try:\n pass\nexcept DirectCacheWriteRefused:\n"
        " def inner():\n  raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n def inner():\n  raise\n",
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n try:\n  cleanup()\n"
        " except Exception:\n  raise\n",
    ):
        handlers, aliases = _handlers(source)
        # One fixture per case: a missing comma silently glues two literals into
        # one source and the extra case stops being executed (round-3 finding).
        assert sum(isinstance(n, ast.Try | ast.TryStar)
                   for n in ast.parse(source).body) == 1, (
            f"fixture merged two cases — check for a missing comma: {source!r}")
        assert _refusal_arm_classes(handlers[0], aliases) == set(), source

    # Explicit bare-raise controls: unqualified `raise` is accepted, `raise E` is not.
    handlers, _ = _handlers(
        "try:\n pass\nexcept DirectCacheWriteRefused:\n raise\n")
    assert _has_bare_raise(handlers[0].body)
    handlers, _ = _handlers(
        "try:\n pass\nexcept DirectCacheWriteRefused:\n raise RuntimeError()\n")
    assert not _has_bare_raise(handlers[0].body)

    # A refusal-only handler that swallows instead of bare-raising is unarmed
    # even without a broad clause (both a two-class wrong-raise and a pass).
    handlers, aliases = _handlers(
        "try:\n pass\nexcept DirectCacheWriteRefused:\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == {"DirectCacheWriteRefused"}
    assert not _try_is_refusal_armed(handlers, aliases)
    handlers, aliases = _handlers(
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n raise RuntimeError('replaced')\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    assert not _try_is_refusal_armed(handlers, aliases)

    # A refusal catcher that swallows SHADOWS a later bare-raise arm for the
    # same class — the later handler is dead code, so the try is NOT armed.
    handlers, aliases = _handlers(
        "try:\n pass\n"
        "except (CoordinationUnavailable, DirectCacheWriteRefused):\n pass\n"
        "except (CoordinationUnavailable, DirectCacheWriteRefused):\n raise\n")
    assert not _try_is_refusal_armed(handlers, aliases)
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)

    # A superclass catcher that swallows a refusal is reported for BOTH classes.
    handlers, aliases = _handlers(
        "try:\n pass\nexcept RuntimeError:\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    assert not _try_is_refusal_armed(handlers, aliases)

    # A union-expression handler type is a TypeError at matching time: it puts
    # EVERY required refusal at risk even if it names one of them.
    handlers, aliases = _handlers(
        "try:\n pass\nexcept (CoordinationUnavailable | "
        "DirectCacheWriteRefused):\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    assert not _try_is_refusal_armed(handlers, aliases)

    # ... including when the broad/ancestor name is ALIASED on import.
    handlers, aliases = _handlers(
        "from builtins import Exception as E\n"
        "try:\n pass\nexcept E:\n pass\n")
    assert _is_broad_handler(handlers[0], aliases)
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    handlers, aliases = _handlers(
        "from builtins import RuntimeError as RTE\n"
        "try:\n pass\nexcept RTE:\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)

    # ... and when a plain ASSIGNMENT aliases the class (chained too).
    handlers, aliases = _handlers(
        "Refused = CoordinationUnavailable\nAlias = Refused\n"
        "try:\n pass\nexcept Alias:\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == {"CoordinationUnavailable"}
    handlers, aliases = _handlers(
        "Broad = Exception\n"
        "try:\n pass\nexcept Broad:\n pass\n")
    assert _is_broad_handler(handlers[0], aliases)
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)

    # A TUPLE alias used as a tuple element is a nested tuple at runtime: the
    # handler is a TypeError at match time and must NOT be credited as an arm.
    handlers, aliases = _handlers(
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "OUTER = (REFUSALS,)\n"
        "try:\n pass\nexcept OUTER:\n raise\n")
    assert _refusal_arm_classes(handlers[0], aliases) == set()
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    handlers, aliases = _handlers(
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "try:\n pass\nexcept (REFUSALS,):\n raise\n")
    assert _refusal_arm_classes(handlers[0], aliases) == set()
    # ... including through an ATTRIBUTE-spelled tuple alias (and a chain):
    handlers, aliases = _handlers(
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "OUTER = mod.REFUSALS\n"
        "try:\n pass\nexcept (OUTER,):\n raise\n")
    assert _refusal_arm_classes(handlers[0], aliases) == set()
    handlers, aliases = _handlers(
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "OUTER = mod.REFUSALS\nC = OUTER\n"
        "try:\n pass\nexcept (C,):\n raise\n")
    assert _refusal_arm_classes(handlers[0], aliases) == set()

    # A rename cycle among SEEDED class names must TERMINATE (monotone fixed
    # point) and must not shrink a seeded name out of broad detection.
    handlers, aliases = _handlers(
        "Exception = RuntimeError\nRuntimeError = BaseException\n"
        "BaseException = Exception\n"
        "try:\n pass\nexcept Exception:\n pass\n")
    assert _is_broad_handler(handlers[0], aliases)
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)

    # A broad clause that itself bare-raises propagates the refusal, so it is
    # credited by BOTH predicates (no self-contradiction with
    # `_refusal_arm_classes`'s acceptance of `except Exception: raise`).
    handlers, aliases = _handlers("try:\n pass\nexcept Exception:\n raise\n")
    assert _unarmed_refusals(handlers, aliases) == set()
    assert _try_is_refusal_armed(handlers, aliases)
    handlers, aliases = _handlers(
        "try:\n pass\nexcept (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n pass\nexcept Exception:\n raise\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    assert not _try_is_refusal_armed(handlers, aliases)

    # A tuple omitting DirectCacheWriteRefused before a broad clause leaves that
    # refusal class unarmed — the pin still reports it.
    handlers, aliases = _handlers(
        "try:\n pass\nexcept (CoordinationUnavailable, ValueError):\n raise\n"
        "except Exception:\n pass\n")
    assert _unarmed_refusals(handlers, aliases) == {"DirectCacheWriteRefused"}
    assert not _try_is_refusal_armed(handlers, aliases)

    # Broad-except ordering: a broad clause BEFORE the arm swallows the refusal.
    handlers, aliases = _handlers(
        "try:\n pass\nexcept Exception:\n pass\n"
        "except (CoordinationUnavailable, DirectCacheWriteRefused):\n raise\n")
    assert _unarmed_refusals(handlers, aliases) == set(_REQUIRED_REFUSALS)
    assert not _try_is_refusal_armed(handlers, aliases)

    # broad-except swallowing is still recognized as broad
    for source in (
        "try:\n pass\nexcept:\n pass\n",
        "try:\n pass\nexcept Exception:\n pass\n",
        "try:\n pass\nexcept (Exception, OSError):\n pass\n",
        "try:\n pass\nexcept builtins.BaseException:\n pass\n",
    ):
        handlers, _ = _handlers(source)
        assert _is_broad_handler(handlers[0]), source

    handlers, _ = _handlers(
        "try:\n pass\nexcept DirectCacheWriteRefused:\n raise\n")
    assert not _is_broad_handler(handlers[0])


def test_the_write_path_pin_rejects_swallowing_and_accepts_tuple_arms():
    """Negative control on the derived write-path pin: broad-except swallowing,
    a tuple that omits either required refusal, a non-bare raise, and a broad
    clause placed BEFORE the refusal arm are all reported; the `#17981` tuple
    arm (and the two separate arms) are accepted."""
    prefix = (
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n")
    swallowing = ast.parse(
        prefix + "    except Exception:\n        pass\n")
    offenders, _ = _swallowing_write_path_handlers(swallowing)
    assert offenders == ["caller:5"], offenders

    # A tuple arm that omits DirectCacheWriteRefused does not arm the try; the
    # broad clause still swallows the refusal, so the site is reported.
    incomplete_tuple = ast.parse(
        prefix + "    except (CoordinationUnavailable, ValueError):\n"
        "        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(incomplete_tuple)[0] == ["caller:5"]

    # Losing the CoordinationUnavailable arm re-opens the exact #18130 bug.
    missing_coordination = ast.parse(
        prefix + "    except DirectCacheWriteRefused:\n        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(missing_coordination)[0] == ["caller:5"]

    # Catching the refusal without a bare `raise` does not arm the try either,
    # with or without a following broad clause.
    non_bare_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        pass\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(non_bare_raise)[0] == ["caller:5"]
    refusal_only_swallow = ast.parse(
        prefix + "    except DirectCacheWriteRefused:\n        pass\n")
    assert _swallowing_write_path_handlers(refusal_only_swallow)[0] == ["caller:5"]

    # `raise OtherError` replaces the exception instead of re-raising it.
    wrong_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        raise RuntimeError('replaced')\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(wrong_raise)[0] == ["caller:5"]
    refusal_only_wrong_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        raise RuntimeError('replaced')\n")
    assert _swallowing_write_path_handlers(refusal_only_wrong_raise)[0] == [
        "caller:5"]

    # The raise must be REACHABLE and UNCONDITIONAL: a `break` before it exits
    # the loop and swallows the refusal (the exact mutation that left the index
    # DDL refused while `ensure_subscription_schema` set its schema flag).
    unreachable_raise = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def caller(proj):\n"
        "    for stmt in ('a', 'b'):\n"
        "        try:\n"
        "            writer(proj)\n"
        "        except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "            break\n"
        "            raise\n")
    assert _swallowing_write_path_handlers(unreachable_raise)[0] == [
        "caller:6"], _swallowing_write_path_handlers(unreachable_raise)

    conditional_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        if flag:\n"
        "            raise\n")
    assert _swallowing_write_path_handlers(conditional_raise)[0] == ["caller:5"]

    # A CONDITIONAL exit before the arm swallows the refusal on that path.
    conditional_exit = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        if flag:\n"
        "            return\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(conditional_exit)[0] == ["caller:5"]

    # `finally` exiting on the way out discards the in-flight refusal.
    finally_return = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        try:\n"
        "            raise\n"
        "        finally:\n"
        "            return\n")
    assert _swallowing_write_path_handlers(finally_return)[0] == ["caller:5"]

    nested_tuple_arm = ast.parse(
        prefix + "    except ((CoordinationUnavailable, "
        "DirectCacheWriteRefused), ValueError):\n        raise\n")
    assert _swallowing_write_path_handlers(nested_tuple_arm)[0] == ["caller:5"]

    # A superclass catcher swallows both refusals (`RuntimeError` is their MRO
    # ancestor); a bare raise under it propagates them and is armed.
    superclass_swallow = ast.parse(
        prefix + "    except RuntimeError:\n        pass\n")
    assert _swallowing_write_path_handlers(superclass_swallow)[0] == [
        "caller:5"]
    superclass_armed = ast.parse(
        prefix + "    except RuntimeError:\n        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(superclass_armed)[0] == []

    # `except*` wraps a plain refusal in an ExceptionGroup and swallows it.
    try_star_swallow = ast.parse(
        prefix + "    except* Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(try_star_swallow)[0] == ["caller:5"]
    # Even a bare `raise` in `except*` re-raises an ExceptionGroup (not the
    # refusal class the upstream arms catch), so it never counts as an arm.
    try_star_raise = ast.parse(
        prefix + "    except* (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n")
    assert _swallowing_write_path_handlers(try_star_raise)[0] == ["caller:5"]

    # A try nested under a `with` can have its refusal suppressed on exit
    # (`with contextlib.suppress(Exception): try: writer() except ...: raise`).
    with_wrapped = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def caller(proj):\n"
        "    with contextlib.suppress(Exception):\n"
        "        try:\n"
        "            writer(proj)\n"
        "        except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "            raise\n")
    assert _swallowing_write_path_handlers(with_wrapped)[0] == ["caller:6"]

    # An assignment alias of a refusal class is resolved, so it cannot hide a
    # swallow behind a local rename.
    assign_alias = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "Refused = CoordinationUnavailable\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except Refused:\n"
        "        pass\n")
    assert _swallowing_write_path_handlers(assign_alias)[0] == ["caller:6"]

    # An exception-GROUP clause does NOT catch a plain refusal, so an arm there
    # lets the refusal fall through to the following swallowing clause.
    group_arm_then_swallow = ast.parse(
        prefix + "    except ExceptionGroup:\n        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(group_arm_then_swallow)[0] == [
        "caller:5"]
    # ... and `object` is not a catchable exception class at all (`TypeError`).
    object_arm_then_swallow = ast.parse(
        prefix + "    except object:\n        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(object_arm_then_swallow)[0] == [
        "caller:5"]
    # A handler type that is a NON-EXCEPTION builtin (`except object:`) raises
    # `TypeError` while matching, replacing the refusal: it is never an arm and
    # is always reported, even with no following broad clause.
    for builtin_arm_src in ("    except object:\n        pass\n",
                            "    except int:\n        raise\n",
                            "    except type:\n        pass\n"):
        builtin_clause = ast.parse(prefix + builtin_arm_src)
        assert _swallowing_write_path_handlers(builtin_clause)[0] == [
            "caller:5"], builtin_arm_src
    # ... and through an alias of the builtin.
    builtin_alias = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "R = object\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except R:\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(builtin_alias)[0] == ["caller:6"]
    # A group clause alone is NOT a swallow: the plain refusal propagates out.
    group_swallow = ast.parse(
        prefix + "    except ExceptionGroup:\n        pass\n")
    assert _swallowing_write_path_handlers(group_swallow)[0] == []

    # A suppressing context manager around the WRITE (inside an armed try, or
    # with no try at all) swallows the refusal before/without the arm.
    with_around_write = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n".rstrip() +
        "\n" +
        "def caller2(proj):\n"
        "    try:\n"
        "        with contextlib.suppress(Exception):\n"
        "            writer(proj)\n"
        "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(with_around_write)[0] == [
        "caller2:10"]
    with_around_write_no_try = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def caller(proj):\n"
        "    with contextlib.suppress(Exception):\n"
        "        writer(proj)\n")
    assert _swallowing_write_path_handlers(with_around_write_no_try)[0] == [
        "caller:6"]

    # A broad clause BEFORE the arm swallows the refusal at runtime.
    wrong_order = ast.parse(
        prefix + "    except Exception:\n        pass\n"
        "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n")
    assert _swallowing_write_path_handlers(wrong_order)[0] == ["caller:5"]

    # A broad clause that ITSELF unconditionally bare-raises propagates the
    # refusal — it is an arm, not a swallow (the ancestor shape above agrees).
    broad_bare_raise = ast.parse(
        prefix + "    except Exception:\n        raise\n")
    assert _swallowing_write_path_handlers(broad_bare_raise)[0] == []
    # ... but a refusal catcher that swallows still shadows it.
    shadowed_broad_arm = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        pass\n"
        "    except Exception:\n        raise\n")
    assert _swallowing_write_path_handlers(shadowed_broad_arm)[0] == [
        "caller:5"]

    # A `finally:` that EXITS discards the in-flight refusal one level up, so the
    # try is a swallow even with a refusal arm in its handlers (and even with no
    # handlers at all).
    finally_exit = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n"
        "    finally:\n        return\n")
    assert _swallowing_write_path_handlers(finally_exit)[0] == ["caller:5"]
    finally_exit_no_handlers = ast.parse(
        prefix + "    finally:\n        break\n")
    assert _swallowing_write_path_handlers(finally_exit_no_handlers)[0] == [
        "caller:5"]
    # An exit hidden in a LOOP inside `finally:` still discards the refusal.
    finally_loop_exit = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n"
        "    finally:\n        for x in y:\n            return\n")
    assert _swallowing_write_path_handlers(finally_loop_exit)[0] == ["caller:5"]
    # ... and one hidden in a nested try/except inside `finally:`.
    finally_nested_try_exit = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n"
        "    finally:\n        try:\n            return\n"
        "        except Exception:\n            pass\n")
    assert _swallowing_write_path_handlers(finally_nested_try_exit)[0] == [
        "caller:5"]
    # ... and one in a loop's `else:` inside `finally:`.
    finally_loop_else_exit = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n"
        "    finally:\n        for x in y:\n            pass\n"
        "        else:\n            return\n")
    assert _swallowing_write_path_handlers(finally_loop_else_exit)[0] == [
        "caller:5"]
    # A bare `raise` in `finally:` re-raises the in-flight refusal — armed.
    finally_bare_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n"
        "    finally:\n        raise\n")
    assert _swallowing_write_path_handlers(finally_bare_raise)[0] == []

    # A context manager suppressing the exception and a union-expression type
    # (TypeError at matching time) swallow the refusal and are reported.
    suppressed_raise = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n"
        "        with contextlib.suppress(Exception):\n            raise\n")
    assert _swallowing_write_path_handlers(suppressed_raise)[0] == ["caller:5"]
    union_swallow = ast.parse(
        prefix + "    except (CoordinationUnavailable | "
        "DirectCacheWriteRefused):\n        pass\n")
    assert _swallowing_write_path_handlers(union_swallow)[0] == ["caller:5"]

    armed = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n".rstrip() +
        "\n    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(armed)[0] == []

    armed_separate = ast.parse(
        prefix + "    except DirectCacheWriteRefused:\n        raise\n"
        "    except CoordinationUnavailable:\n        raise\n"
        "    except Exception:\n        pass\n")
    assert _swallowing_write_path_handlers(armed_separate)[0] == []

    armed_no_broad = ast.parse(
        prefix + "    except (CoordinationUnavailable, "
        "DirectCacheWriteRefused):\n        raise\n".rstrip() + "\n")
    assert _swallowing_write_path_handlers(armed_no_broad)[0] == []

    armed_separate_no_broad = ast.parse(
        prefix + "    except DirectCacheWriteRefused:\n        raise\n"
        "    except CoordinationUnavailable:\n        raise\n")
    assert _swallowing_write_path_handlers(armed_separate_no_broad)[0] == []

    # Assignment aliases must resolve too: a shared tuple constant
    # (`REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)`) or a
    # plain `Refused = DirectCacheWriteRefused` used as `except REFUSALS:` would
    # otherwise resolve to an unknown name and turn the whole pin off.
    tuple_alias_swallow = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except REFUSALS:\n"
        "        pass\n")
    assert _swallowing_write_path_handlers(tuple_alias_swallow)[0] == ["caller:6"]

    tuple_alias_armed = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except REFUSALS:\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(tuple_alias_armed)[0] == []

    single_alias_swallow = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "def caller(proj):\n"
        "    Refused = DirectCacheWriteRefused\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except Refused:\n"
        "        pass\n")
    assert _swallowing_write_path_handlers(single_alias_swallow)[0] == ["caller:6"]

    # A module-level alias to an attribute spelling resolves through the attr.
    attr_alias_swallow = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "Refused = projection.DirectCacheWriteRefused\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except Refused:\n"
        "        pass\n")
    assert _swallowing_write_path_handlers(attr_alias_swallow)[0] == [
        "caller:6"]

    # A TUPLE alias used as a tuple element (or chained inside a tuple) is a
    # nested tuple at runtime — a TypeError at matching time — so it must be
    # reported, never credited as an armed handler.
    nested_tuple_alias = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "OUTER = (REFUSALS,)\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except OUTER:\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(nested_tuple_alias)[0] == [
        "caller:7"]
    nested_tuple_alias_literal = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "REFUSALS = (CoordinationUnavailable, DirectCacheWriteRefused)\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except (REFUSALS,):\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(nested_tuple_alias_literal)[0] == [
        "caller:6"]


    # Alias shapes the resolver cannot name statically FAIL CLOSED instead of
    # resolving to "unrelated class" and turning the pin off: a call RHS, a
    # tuple-unpacking target, a walrus binding, and an attribute assignment.
    for label, alias_src, exc_name in (
        ("call-rhs", "REFUSALS = tuple([CoordinationUnavailable, "
                     "DirectCacheWriteRefused])\n", "REFUSALS"),
        ("unpack", "COORD, DIRECT = CoordinationUnavailable, "
                   "DirectCacheWriteRefused\n", "COORD"),
        ("walrus", "(Refused := DirectCacheWriteRefused)\n", "Refused"),
        ("attr-assign", "E = object(); E.REFUSALS = (CoordinationUnavailable, "
                        "DirectCacheWriteRefused)\n", "E.REFUSALS"),
        ("aug-assign", "R = (); R += (CoordinationUnavailable, "
                       "DirectCacheWriteRefused)\n", "R"),
        ("for-target", "for R in (CoordinationUnavailable, "
                       "DirectCacheWriteRefused): pass\n", "R"),
        ("with-target", "with ctx() as R: pass\n", "R"),
        ("comprehension", "[R for R in (CoordinationUnavailable, "
                          "DirectCacheWriteRefused)]\n", "R"),
        ("match-mapping", "match v:\n    case {**R}:\n        pass\n", "R"),
        ("param", "def helper(R): pass\n", "R"),
    ):
        source = (
            "def _run(proj, cypher): pass\n"
            "def writer(proj):\n"
            "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
            + alias_src +
            "def caller(proj):\n"
            "    try:\n"
            "        writer(proj)\n"
            f"    except {exc_name}:\n"
            "        pass\n")
        try_line = next(
            n.lineno for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Try))
        assert _swallowing_write_path_handlers(ast.parse(source))[0] == [
            f"caller:{try_line}"], label
        # ... and a bare raise under that same opaque clause is still armed.
        assert source.endswith("        pass\n"), label
        armed_source = source[: -len("        pass\n")] + "        raise\n"
        assert _swallowing_write_path_handlers(ast.parse(armed_source))[0] == [], \
            label

    # A renamed non-exception builtin import (`from builtins import object as
    # O`) is a matching-time TypeError, never an arm — directly or inside a
    # mixed refusal tuple; and an imported module binding is not a class either.
    imported_nonclass_prefix = (
        "from builtins import object as O\n" + prefix)
    for handler_src in (
        "    except O:\n        raise\n",
        "    except (CoordinationUnavailable, DirectCacheWriteRefused, O):\n"
        "        raise\n",
    ):
        imported_nonclass = ast.parse(imported_nonclass_prefix + handler_src)
        assert _swallowing_write_path_handlers(imported_nonclass)[0] == [
            "caller:6"], handler_src
    shadowed_broad = ast.parse(
        "from builtins import object as Exception\n" + prefix
        + "    except Exception:\n        raise\n")
    assert _swallowing_write_path_handlers(shadowed_broad)[0] == ["caller:6"]
    imported_module = ast.parse(
        "import R\n" + prefix + "    except R:\n        raise\n")
    assert _swallowing_write_path_handlers(imported_module)[0] == ["caller:6"]

    # An opaque alias used as a TUPLE ELEMENT (`except (R,)`) is a nested
    # tuple at runtime, so it must not arm — while the direct `except R: raise`
    # positive control above stays accepted.
    opaque_tuple_element = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "R = tuple([CoordinationUnavailable, DirectCacheWriteRefused])\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except (R,):\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(opaque_tuple_element)[0] == [
        "caller:6"]

    # A LIST RHS is never a valid exception type at matching time (TypeError):
    # it must not arm, whether used directly or through a chain.
    list_rhs = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj):\n"
        "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
        "R = [CoordinationUnavailable, DirectCacheWriteRefused]\n"
        "def caller(proj):\n"
        "    try:\n"
        "        writer(proj)\n"
        "    except R:\n"
        "        raise\n")
    assert _swallowing_write_path_handlers(list_rhs)[0] == ["caller:6"]

    # A literal RHS (`R = None`) is KNOWN to be a non-class: `except R:` raises
    # `TypeError` while matching, so it must never arm a try — a call RHS
    # (`tuple([...])`) stays armable above because it can still return a class.
    for literal in ("None", "42", "'x'", "{}"):
        literal_alias = ast.parse(
            "def _run(proj, cypher): pass\n"
            "def writer(proj):\n"
            "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
            f"R = {literal}\n"
            "def caller(proj):\n"
            "    try:\n"
            "        writer(proj)\n"
            "    except R:\n"
            "        raise\n")
        assert _swallowing_write_path_handlers(literal_alias)[0] == [
            "caller:6"], literal

    # A COMPOSITE RHS whose member is a known non-class (`R = (A, None)`, a
    # list, a union expression) is the same TypeError as the literal case, not
    # an opaque-but-armable call.
    for composite in ("(DirectCacheWriteRefused, None)",
                      "[DirectCacheWriteRefused, None]", "[1]", "(1,)",
                      "'a' + 'b'", "1 + 1", "-1", "not flag",
                      "CoordinationUnavailable | DirectCacheWriteRefused"):
        composite_alias = ast.parse(
            "def _run(proj, cypher): pass\n"
            "def writer(proj):\n"
            "    _run(proj, 'CREATE (s:ContextSubscription)')\n"
            f"R = {composite}\n"
            "def caller(proj):\n"
            "    try:\n"
            "        writer(proj)\n"
            "    except R:\n"
            "        raise\n")
        assert _swallowing_write_path_handlers(composite_alias)[0] == [
            "caller:6"], composite

    # A writer whose mutating statement comes from an INTERPOLATION must stay
    # in the write path: an unrenderable f-string is unknowable, not read-only.
    interpolated_writer = ast.parse(
        "def _run(proj, cypher): pass\n"
        "def writer(proj, update_clause):\n"
        "    _run(proj, f'MATCH (s:ContextSubscription) {update_clause}')\n"
        "def caller(proj, update_clause):\n"
        "    try:\n"
        "        writer(proj, update_clause)\n"
        "    except Exception:\n"
        "        pass\n")
    assert _swallowing_write_path_handlers(interpolated_writer)[0] == [
        "caller:5"]

    # The DERIVED write-path set fails closed: every declared writer is in it,
    # an unrenderable local-variable interpolation stays in it (fail-closed),
    # and a module-constant f-string still renders as the read it is.
    write_path = _write_path_functions(_module_tree())
    assert write_path >= _EXERCISED_WRITERS, sorted(write_path)
    assert "count_subscriptions" in write_path
    assert "_due_subscriptions" not in write_path, sorted(write_path)

    # Alternating aliases must CONVERGE (union-only fixed point); a
    # last-write-wins loop would spin forever and hang CI instead of failing.
    alternating = ast.parse(
        "Refused = DirectCacheWriteRefused\n"
        "Refused = CoordinationUnavailable\n")
    assert _refusal_aliases(alternating)["Refused"] == _REQUIRED_REFUSALS

# ── the never-raises CONTRACT statements name their one exception ──────────

HOSTED_API = Path(__file__).resolve().parent.parent / "tortoise" / "hosted_api.py"

#: Every place a caller READS this lane's best-effort contract, `(module, function)`.
#: `dispatch_pending` now has ONE exception CLASS (the write-guard refusal and
#: the shared-coordination refusal), so each of these statements must name both:
#: a reader who trusts an unconditional "never raises" adds a call site with no
#: refusal arm, which is the drift the `#9233` raise path exists to remove (review
#: round 5 — the sweep pass kept the stale "the same best-effort one
#: `dispatch_pending` keeps").
_NEVER_RAISES_CONTRACT_SITES = (
    ("webhook_delivery", "dispatch_pending"),
    ("webhook_delivery", "_status_code"),
    ("hosted_api", "_dispatch_webhooks"),
    ("hosted_api", "_webhook_retry_sweep_pass"),
)


def _module_path(name: str) -> Path:
    return {"webhook_delivery": MODULE, "hosted_api": HOSTED_API}[name]


#: The UNCONDITIONAL half of the contract — a sentence that says a failure cannot
#: escape. Every paragraph carrying one of these must name the carve-out in the
#: SAME paragraph.
_UNCONDITIONAL_CONTRACT_PHRASES = (
    "never raise", "never propagate", "does not raise", "doesn't raise",
    "cannot raise", "cannot escape", "non-raising",
)

#: A POINTER, not an unconditional claim: `dispatch_pending`'s own first line is
#: "Best-effort: see the ONE exception." — it states the contract without
#: re-stating it, so demanding the carve-out there is a false red. It still
#: counts as "this docstring states a contract", which is what the census asserts.
_CONTRACT_POINTERS = ("best-effort",)

_CONTRACT_PHRASES = _UNCONDITIONAL_CONTRACT_PHRASES + _CONTRACT_POINTERS

#: The carve-out tokens: BOTH refusal classes that propagate out of the store.
_CARVE_OUT_TOKENS = ("directcachewriterefused", "coordinationunavailable")


def _paragraphs(doc: str) -> list[str]:
    return [p for p in re.split(r"\n\s*\n", doc) if p.strip()]


def _has_any_phrase(paragraph: str, phrases) -> bool:
    lowered = paragraph.lower().replace("\u2019", "'")
    return any(phrase in lowered for phrase in phrases)


def _is_contract_paragraph(paragraph: str) -> bool:
    """Does this paragraph state the best-effort contract at all?"""
    return _has_any_phrase(paragraph, _CONTRACT_PHRASES)


def _is_unconditional_contract_paragraph(paragraph: str) -> bool:
    """Does this paragraph make the STRONG claim (a failure cannot escape)?"""
    return _has_any_phrase(paragraph, _UNCONDITIONAL_CONTRACT_PHRASES)


def _states_carve_out(paragraph: str) -> bool:
    lowered = paragraph.lower().replace("\u2019", "'")
    return all(token in lowered for token in _CARVE_OUT_TOKENS)


def _missing_carve_out(doc: str) -> bool:
    """True when `doc` makes an unconditional never-raises claim in a paragraph
    that does not name the §17.1 refusal.

    Paragraph-scoped on purpose: a document-wide search passes the exact shape
    this pin exists to catch — an unconditional "never raises" sentence whose
    carve-out sits in some OTHER paragraph (measured: "See the module header
    for the §17.1 write-lane declaration" beside it went green).

    `all()` over the STRONG paragraphs, not `any()` over all of them
    (#9233 review round 7): with the weak pointer phrases mixed in, `any()` let
    an unconditional contract paragraph coexist with a carve-out paragraph
    elsewhere — the same hole one paragraph over. A paragraph that merely points
    at the exception ("Best-effort: see the ONE exception.") is not held to the
    carve-out, because it does not make the claim — that is the split that keeps
    the pin honest without false-redding real prose.
    """
    strong = [p for p in _paragraphs(doc) if _is_unconditional_contract_paragraph(p)]
    if not strong:
        return False        # no strong claim here — the census asserts one exists
    return any(not _states_carve_out(p) for p in strong)


def _function_docstring(tree: ast.Module, name: str) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return ast.get_docstring(node)
    return None


def test_the_contract_pin_reads_paragraphs_not_the_whole_docstring():
    """The checker this census rests on, pinned POSITIVELY in both directions.

    Two failure modes had to be closed on the checker itself (#9233 review
    rounds 6-7): a document-wide search passes the pre-fix shape (an
    unconditional claim whose caveat is parked in another paragraph), and a
    hard-coded phrase list reds a correct reword. Each case below is asserted to
    take the branch it is named for — an assertion that can only pass through
    the "nothing stated" early return would prove nothing, which is exactly what
    the first cut of the middle case did.
    """
    # (a) the pre-fix SHAPE: claim stated, carve-out only in a NEIGHBOUR
    neighbour = (
        "Push pending events. NEVER raises.\n\n"
        "See the module header for the §17.1 write-lane declaration: a\n"
        "DirectCacheWriteRefused or CoordinationUnavailable refusal propagates.\n")
    assert _is_unconditional_contract_paragraph(_paragraphs(neighbour)[0])
    assert _states_carve_out(neighbour), (
        "the neighbouring paragraph names BOTH refusals, so a whole-document "
        "search treats the doc as caveated — only then does this fixture "
        "distinguish paragraph scope")
    assert _missing_carve_out(neighbour), (
        "a carve-out in a neighbouring paragraph must not satisfy the pin")

    # (b) a REWORD that keeps the carve-out where it belongs — must pass, and
    #     must have been a live case (it carries a strong phrase of its own)
    reword = (
        "This pass contains every delivery and graph failure per graph, including\n"
        "a §17.1 ``DirectCacheWriteRefused`` and a shared-lease\n"
        "``CoordinationUnavailable`` from the dispatch, so the loop cannot escape it.\n")
    assert _is_unconditional_contract_paragraph(reword), (
        "the reword case carries no unconditional contract phrase, so it can "
        "only pass through the nothing-stated branch — it would not prove the "
        "checker accepts a reword")
    assert not _missing_carve_out(reword), (
        "a correct reword that names the refusals in the same paragraph must pass")
    assert _missing_carve_out(
        reword.replace("§17.1 ", "").replace(
            "DirectCacheWriteRefused", "it").replace(
            "CoordinationUnavailable", "it")), (
        "the same reword with its carve-out stripped must RED — otherwise the "
        "case above passes for the wrong reason")
    assert _missing_carve_out(
        reword.replace("§17.1 ", "").replace(
            "CoordinationUnavailable", "it")), (
        "naming only DirectCacheWriteRefused must RED — both refusal classes "
        "propagate out of the store")
    assert _missing_carve_out(
        reword.replace("§17.1 ", "").replace(
            "DirectCacheWriteRefused", "it")), (
        "naming only CoordinationUnavailable must RED — both refusal classes "
        "propagate out of the store")

    # (c) a strong claim in ONE paragraph and the carve-out in another (the
    #     residual hole `any()` left open) — must red even though a contract
    #     paragraph does name the refusal
    elsewhere = (
        "Never raises for a subscriber or transport failure.\n\n"
        "Best-effort containment: a §17.1 ``DirectCacheWriteRefused`` or\n"
        "shared-lease ``CoordinationUnavailable`` propagates out of the store,\n"
        "per graph.\n")
    assert _states_carve_out(elsewhere), (
        "the neighbouring paragraph names BOTH refusals so a whole-document "
        "search would call this doc caveated")
    assert _missing_carve_out(elsewhere), (
        "an unconditional claim whose carve-out lives in a DIFFERENT paragraph "
        "must red — that is the hole `any()` left open")

    # (d) a pointer without the strong claim is not held to the carve-out
    pointer = "Push pending events. Best-effort: see the ONE exception.\n"
    assert not _is_unconditional_contract_paragraph(pointer)
    assert not _missing_carve_out(pointer)

    # (e) a docstring that states no contract at all is not this pin's business
    assert not _missing_carve_out("Coerce a value.\n")


def test_every_never_raises_contract_statement_names_the_refusal_carve_out():
    """The raise path this lane added is not optional reading: every statement of
    the best-effort contract must carry the carve-out, not just the module header.

    RED before the fix: `_webhook_retry_sweep_pass`'s docstring justified its own
    containment with "the same best-effort one ``dispatch_pending`` keeps" — a
    contract `dispatch_pending` no longer keeps — so the one sentence a future
    call site author reads asserted the wrong invariant. The census is DERIVED
    from a stated list rather than grepped, it refuses to pass on a docstring
    that states no contract at all (an emptied docstring is not a fix), and it
    requires the carve-out in the CONTRACT'S OWN paragraph —
    `test_the_contract_pin_reads_paragraphs_not_the_whole_docstring` is what
    proves the checker really is paragraph-scoped.
    """
    trees = {name: ast.parse(_module_path(name).read_text())
             for name in {m for m, _ in _NEVER_RAISES_CONTRACT_SITES}}
    offenders: list[str] = []
    for module, fn in _NEVER_RAISES_CONTRACT_SITES:
        doc = _function_docstring(trees[module], fn)
        assert doc, f"{module}.{fn} lost its docstring — the contract is unstated"
        # BOTH liveness checks, and the STRONG one is the load-bearing one: a bare
        # pointer ("Best-effort: see the ONE exception.") satisfies
        # `_is_contract_paragraph`, so without the second assert a site could drop
        # its unconditional sentence, keep the pointer, and this census would go
        # green while guarding nothing there (#9233 review round 8, ISSUE 1).
        assert [p for p in _paragraphs(doc) if _is_contract_paragraph(p)], (
            f"{module}.{fn} no longer states a best-effort contract; if the "
            "contract moved, update _NEVER_RAISES_CONTRACT_SITES rather than "
            "leaving a stale sentence behind")
        assert [p for p in _paragraphs(doc)
                if _is_unconditional_contract_paragraph(p)], (
            f"{module}.{fn} makes no UNCONDITIONAL claim any more, so the "
            "carve-out pin guards nothing at this site: a bare pointer phrase "
            "(`best-effort`) satisfies the check above. Either restore the "
            "never-raises sentence or drop the site from "
            "_NEVER_RAISES_CONTRACT_SITES")
        if _missing_carve_out(doc):
            offenders.append(f"{module}.{fn}")

    assert not offenders, (
        "these statements assert an unconditional never-raises contract while "
        "`dispatch_pending` re-raises `DirectCacheWriteRefused` and "
        "`CoordinationUnavailable`: "
        f"{offenders} — name BOTH refusal classes as the ONE exception class"
    )


# ── what the declaration does NOT claim ───────────────────────────────────

def test_a_rebuild_does_not_restore_the_store(sdk_with_journal, journal_path,
                                              monkeypatch):
    """This is a DECLARATION, not a durability upgrade.

    A `:ContextSubscription` is graph-native operational state with no journal
    record describing it, so a `rebuild` from the record alone cannot restore it.
    Recovery for this class is re-registration. A REAL `rebuild_all` is run here:
    wiping the graph would pass whether or not anything was journalled, which is
    the property this test claims to pin (#9233 review P2).
    """
    from tortoise import webhook_delivery as wd

    proj = sdk_with_journal._get_proj()
    sub = wd.create_subscription(proj, url="https://hooks.example.com/keep",
                                 types=[], description="9233 rebuild")
    assert wd.get_subscription(proj, sub["sub_id"]) is not None

    _instrument(monkeypatch, refuse=False, owner=proj)
    proj.rebuild_all(str(journal_path.parent), confirm_destructive=True)

    assert wd.get_subscription(proj, sub["sub_id"]) is None, (
        "the store was restored by a rebuild, so this pin no longer describes "
        "recovery for this class — re-read the declaration before deleting it"
    )
