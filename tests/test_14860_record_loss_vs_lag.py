"""#14860 — LOST vs LAGGING, and the bounded retry that keeps a refusal from
being data loss with a log line.

THE DEFECT. #14002 took the JSONL off the hosted write path: on a cut-over graph
the caller no longer appends, so a refused record write reaches NEITHER store and
there is no journal line for any replay to find. Before that cutover every
refusal was structurally LAG — the line existed and a replay healed it. One
counter token (``write_failed``) carried both worlds, so the hosted app could
report ``record_write_failures: {write_failed: 23}`` over 23 records that were
GONE, and nothing on the payload said so.

WHAT THESE LEGS PIN, one per acceptance bullet:

* **the split** — a refusal on a cut-over write (``journal_skipped``: the caller
  did not append) is counted ``lost``; the same failure on a journaled write is
  ``lagging``. Both keep their reason label, so ``/health`` can say WHICH rows
  are unrecoverable and why.
* **the total does not lie** — ``record_write_failure_counts()`` (the history
  every existing reader keys on) still answers reason → total ACROSS the new
  label. A two-label family read by the one-sample-per-label helper would have
  dropped one class silently (#5045's class, one label on).
* **the recovery path** — a forced RETRYABLE abort (``40001``/``40P01``/``57014``:
  the server aborted the transaction and rolled the counter back with it) is
  retried inside the write and SUCCEEDS, and a recovered write is never counted
  as a failure at all. That is the falsifier: a refusal either retries to success
  or is counted — never silently dropped.
* **the bound** — a persisting retryable failure exhausts
  ``LIVE_WRITE_MAX_ATTEMPTS`` and is counted ONCE, as ``lost`` on the cut-over
  arm, with ``retrying``/``exhausted`` on the retry channel.
* **no blanket retry** — a non-retryable failure (a CHECK over the record's own
  data, a plan refusal, a missing migration) is NOT retried: one attempt, one
  refusal, no extra transactions.
* **``/health``** — the block distinguishes ``lost`` from ``lagging`` per label
  and names the newest refusal's class, so a red deployment is readable without
  a guess.

Everything here is DB-FREE: ``record_writer.write_records`` is the seam the door
calls, and these legs substitute it. The two-store, real-Postgres proof for the
non-ULID id this issue's log lines correlate with lives in
``tests/test_14860_non_ulid_id_two_stores.py``.
"""

from __future__ import annotations

import pytest

from tortoise import monitoring
from tortoise import record_writer as rw

#: A grammar-valid DSN nobody reaches: every leg below substitutes the seam with
#: ``write_records``, so no socket is opened. It only has to satisfy
#: ``record_writer.record_dsn``'s arming rules (scheme + host).
DSN = "postgresql://probe:probe@record.invalid:5432/probe"

TENANT = ("org-14860", "graph-14860")


def _record() -> dict:
    """One `PointAdded`, shape-identical to a capture's (content-addressed id)."""
    return {"type": "PointAdded", "ts": "2026-11-29T00:00:00Z",
            "id": "pt_da39a3ee5e6b4b0d3255bfef95601890",
            "point": {"id": "pt_da39a3ee5e6b4b0d3255bfef95601890",
                      "content": "the record owns the ordinal",
                      "pointKind": "claim"}}


class _Boom(Exception):
    """A statement failure: executed, and refused by the record itself."""


class _Aborted(Exception):
    """A SERVER-ABORTED transaction — ``40P01``, the retryable class."""

    pgcode = "40P01"


class _Applied:
    """The successful seam answer: no connection, so the door commits nothing."""

    connection = None
    applied = False
    first_seq = 1
    last_seq = 1


@pytest.fixture()
def armed(monkeypatch):
    """Armed, with a valid tenant — the door's two preconditions, no I/O."""
    monkeypatch.setenv(rw.RECORD_DSN_ENV, DSN)
    monkeypatch.delenv(rw.RECORD_SINGLE_TENANT_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    monkeypatch.setattr(rw, "_breaker_open_until", 0.0, raising=False)
    # No backoff wall clock: the bound is what this suite asserts, not the sleep.
    monkeypatch.setattr(rw, "LIVE_WRITE_RETRY_BACKOFF_SECONDS", 0.0)
    return monkeypatch


@pytest.fixture()
def counts():
    """A delta reader — the counters are process-global and never reset."""
    before_failures = dict(monitoring.record_write_failure_counts())
    before_split = monitoring.record_write_failure_durability_counts()
    before_retries = monitoring.record_write_retry_outcome_counts()
    monitoring.clear_record_last_refusal()

    def _read() -> dict:
        after_failures = dict(monitoring.record_write_failure_counts())
        after_split = monitoring.record_write_failure_durability_counts()
        after_retries = monitoring.record_write_retry_outcome_counts()
        return {
            "failures": {k: after_failures.get(k, 0) - before_failures.get(k, 0)
                         for k in after_failures},
            "lost": _delta_split(before_split, after_split, "lost"),
            "lagging": _delta_split(before_split, after_split, "lagging"),
            "unstated": _delta_split(before_split, after_split, "unstated"),
            "retries": {k: after_retries.get(k, 0) - before_retries.get(k, 0)
                        for k in after_retries},
        }
    return _read


def _delta_split(before: dict, after: dict, bucket: str) -> dict:
    old, new = before.get(bucket, {}), after.get(bucket, {})
    return {k: new.get(k, 0) - old.get(k, 0)
            for k in set(old) | set(new) if new.get(k, 0) - old.get(k, 0)}


def _non_zero(mapping: dict) -> dict:
    return {k: v for k, v in mapping.items() if v}


# ── 1. LOST vs LAGGING, one refusal, two consequences ──────────────────────

@pytest.mark.parametrize(
    "seq, journal_skipped, bucket",
    # ⛔ BOTH ARMS MUST REACH THE SEAM (#14860 round-4 review P3). A
    # `journal_skipped=False` write with `seq=None` is refused EARLIER, by
    # `position_unverifiable` — so an earlier cut of this leg injected its
    # failure into a seam that was never called (measured: `seam_calls=0`), and
    # its docstring claimed a comparison it did not make. The journaled arm
    # therefore carries the ordinal the append would have reported.
    [(None, True, "lost"), (7, False, "lagging")])
def test_a_refusal_is_LOST_with_no_journal_line_and_LAGGING_with_one(
        armed, counts, seq, journal_skipped, bucket):
    """The SAME failure, counted in the class its write can be healed in.

    ``journal_skipped`` is the door's own fact that the caller did not append —
    on a cut-over graph (#14002) that is the whole difference between "a replay
    owns this row" and "nothing will ever write it". One token carried both
    before this leg, which is why 23 lost records read like 23 slow ones.
    """
    seam_calls: list[int] = []

    def _refuse(*_a, **_kw):
        seam_calls.append(1)
        raise _Boom("23514: new row for relation \"point\" violates a CHECK")

    armed.setattr(rw, "write_records", _refuse)

    result = rw.write_live_record(_record(), tenant=TENANT, seq=seq,
                                  allocate=True, journal_skipped=journal_skipped)

    assert seam_calls == [1], (
        "the injected failure never reached the seam, so this leg would be "
        "asserting a counter written by a DIFFERENT arm than the one it names")
    assert result is not None and result.refusal == "write_failed", result
    delta = counts()
    assert _non_zero(delta["failures"]) == {"write_failed": 1}, delta
    assert _non_zero(delta[bucket]) == {"write_failed": 1}, (
        f"the refusal was not counted as {bucket}: {delta}")
    other = "lagging" if bucket == "lost" else "lost"
    assert _non_zero(delta[other]) == {}, (
        f"one refusal landed in BOTH classes — {other} holds {delta[other]}")
    # The reason label is untouched: the class is published BESIDE the history.
    assert monitoring.record_refusing()["durability"] == bucket, (
        "the window verdict does not name the newest refusal's class")


def test_the_history_still_answers_reason_to_TOTAL_across_durability(armed,
                                                                    counts):
    """``record_write_failure_counts()`` sums the classes; it does not pick one.

    The family gained a second label, and its reader was
    ``_collect_by_label`` — which keeps ONE sample per label value, i.e. it would
    report whichever class came first in the export and silently drop the other.
    A reader that keeps every existing caller's meaning must SUM; this leg fails
    if it ever stops.
    """
    monitoring.record_record_write_failure("write_failed", lost=True)
    monitoring.record_record_write_failure("write_failed", lost=False)
    delta = counts()["failures"]
    assert delta["write_failed"] == 2, (
        f"the total dropped a class: {delta} — a two-label family read "
        "one-sample-per-label")


def test_the_class_is_NOT_guessed_when_the_site_cannot_answer():
    """Unstated is its own class — never folded into ``lagging``.

    Folding it would be the one direction that hides loss: a site that says
    nothing has not said "recoverable". No production site needs the class today
    — the SDK's three reasons all state theirs (``no_journal`` and a journal-less
    ``malformed_dsn`` are LOST) — but the set stays CLOSED so the next site that
    cannot answer has an honest home instead of a guess.
    """
    monitoring.record_record_write_failure("no_journal")
    assert monitoring.record_write_failure_durability_counts()["unstated"], (
        "an unclassed refusal was dropped instead of published")


def test_the_class_is_mapped_from_the_FACT_and_the_set_is_closed():
    """One home for the translation, and the set ``/health`` zero-pads from.

    A caller states what it knows (`is there a journal line?`); it never spells
    a label. That is what keeps a site from inventing a fourth class the health
    block cannot pad, and it is why the mapping is a function here rather than a
    string literal at each of the nine call sites.
    """
    assert monitoring.record_write_durability(True) == "lost"
    assert monitoring.record_write_durability(False) == "lagging"
    assert monitoring.record_write_durability(None) == "unstated"
    assert set(monitoring.RECORD_WRITE_DURABILITIES) == {
        "lost", "lagging", "unstated"}


# ── 2. The recovery path: a bounded retry inside the write ─────────────────

def test_a_forced_retryable_refusal_RETRIES_to_success_and_is_not_a_failure(
        armed, counts):
    """THE FALSIFIER (#14860 acceptance 2).

    A ``40P01`` abort leaves the transaction gone and the counter rolled back
    with it, so the retry is idempotent — and until this change nothing
    retried, on the one arm where the caller cannot re-emit (no journal line).
    A retry that SUCCEEDS must leave the failure counters untouched: the record
    WAS written.
    """
    attempts: list[int] = []

    def _seam(*_a, **_kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise _Aborted("deadlock detected")
        return _Applied()

    armed.setattr(rw, "write_records", _seam)

    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None, result
    assert getattr(result, "refusal", None) is None, result
    assert len(attempts) == 2, f"expected one retry, saw {len(attempts)} attempts"
    delta = counts()
    assert _non_zero(delta["failures"]) == {}, (
        f"a RECOVERED write was counted as a failure: {delta}")
    assert _non_zero(delta["lost"]) == {}, delta
    assert _non_zero(delta["retries"]) == {"retrying": 1, "recovered": 1}, delta


def test_the_retry_is_BOUNDED_and_an_exhausted_write_is_counted_ONCE_as_lost(
        armed, counts):
    """The bound, and the counting rule that keeps it honest.

    ``LIVE_WRITE_MAX_ATTEMPTS`` caps the work; the refusal is counted ONCE — not
    once per attempt — so the counter still means "records", never "transactions".
    """
    attempts: list[int] = []

    def _always(*_a, **_kw):
        attempts.append(1)
        raise _Aborted("canceling statement due to statement timeout")

    armed.setattr(rw, "write_records", _always)

    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    assert len(attempts) == rw.LIVE_WRITE_MAX_ATTEMPTS, (
        f"the retry was not bounded: {len(attempts)} attempts")
    delta = counts()
    assert _non_zero(delta["failures"]) == {"write_failed": 1}, (
        f"one record was counted {delta['failures']} times")
    assert _non_zero(delta["lost"]) == {"write_failed": 1}, delta
    assert _non_zero(delta["retries"]) == {
        "retrying": rw.LIVE_WRITE_MAX_ATTEMPTS - 1, "exhausted": 1}, delta


def test_a_NON_retryable_failure_is_not_retried(armed, counts):
    """A refusal that can never succeed must not cost three transactions.

    A CHECK violation, a plan refusal, a missing migration and a refused role
    are all re-raised on the FIRST attempt: retrying them would reach the same
    refusal twice more, invisibly, and would teach an operator that the retry
    channel fires on defects that are not contention.
    """
    attempts: list[int] = []

    def _refuse(*_a, **_kw):
        attempts.append(1)
        raise _Boom('23514: violates check constraint "chk_point_baseline_complete"')

    armed.setattr(rw, "write_records", _refuse)

    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    assert len(attempts) == 1, f"a terminal failure was retried: {len(attempts)}"
    assert _non_zero(counts()["retries"]) == {}, "the retry channel counted a terminal failure"


def test_the_retryable_class_is_read_from_the_DRIVER_not_the_message():
    """``classify`` reads ``pgcode``; a lookalike message must not qualify.

    Retrying on text would fire on a record whose payload happens to contain the
    words — the same rule ``_journal_collision_cause`` states — and here the cost
    of a false positive is two extra aborted transactions per record.
    """
    assert rw._retryable_cause(_Aborted("deadlock detected")) == "deadlock_detected"

    class _Lookalike(Exception):
        pass

    assert rw._retryable_cause(
        _Lookalike("deadlock detected: 40P01 serialization_failure")) is None


def test_the_retry_fires_on_the_REAL_wrapped_chain(armed, counts):
    """The production depth, not a bare exception at depth 1 (#14860 review P3-2).

    The class is 2-3 frames down in production: the driver's ``40P01`` →
    ``record_projection.RecordStatementError(…) from exc`` → the writer's
    ``RecordWriteError(…) from exc``. Every other retry leg here substitutes a
    BARE exception, so a mutated ``depth=1`` (or one extra wrap in the seam)
    would silently stop the retry firing on the exact defect this change closes
    and NOTHING would red. This leg builds the real chain and drives the door.
    """
    from tortoise import record_projection as rp

    attempts: list[int] = []

    class _Deadlock(Exception):
        pgcode = "40P01"

    def _seam(*_a, **_kw):
        attempts.append(1)
        if len(attempts) == 1:
            try:
                raise _Deadlock("deadlock detected")
            except _Deadlock as driver_exc:
                try:
                    raise rp.RecordStatementError(
                        "statement 2/3 failed") from driver_exc
                except rp.RecordStatementError as statement_exc:
                    raise rw.RecordWriteError(
                        "the record write failed after 1 journal record(s) "
                        "were materialized from position 1"
                    ) from statement_exc
        return _Applied()

    armed.setattr(rw, "write_records", _seam)
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and getattr(result, "refusal", None) is None, result
    assert len(attempts) == 2, (
        f"the retry did not fire through the REAL chain ({len(attempts)} "
        "attempts) — a bare-exception test cannot see this")
    assert _non_zero(counts()["retries"]) == {"retrying": 1, "recovered": 1}


def test_the_wiring_gate_holds_the_RETRY_WRAPPER_to_forwarding_the_flags(
        tmp_path):
    """The gate's new half, measured on a MUTANT (#14860).

    ``write_live_record`` no longer calls ``write_records`` directly — the retry
    wrapper is the only frame between the door and the seam. A wrapper that binds
    a flag and drops it would otherwise pass every position/allocate rule (they
    are about the DOOR's bindings) while writing nothing on a cut-over graph: the
    same false PASS #12894 review cycle 3 measured, one frame in. So the rule is
    run against a mutated COPY, and it must RED on each dropped flag.
    """
    import importlib.util
    from pathlib import Path

    tools = Path(__file__).resolve().parent.parent / "tools"
    spec = importlib.util.spec_from_file_location(
        "record_wiring_check_14860", tools / "record_wiring_check.py")
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    source_path = tools.parent / "tortoise" / "record_writer.py"
    source = source_path.read_text(encoding="utf-8")
    # The real tree must be clean first, or the mutants below prove nothing.
    assert gate.retry_wrapper_forwards_the_seam_flags() == [], (
        "the retry wrapper does not forward the seam flags on THIS tree")

    seam = ("                position=position, first_seq=first_seq, "
            "allocate=allocate)")
    mutations = {
        "allocate": (seam, "                position=position, "
                            "first_seq=first_seq, allocate=False)"),
        "position": (seam, "                position=True, "
                            "first_seq=first_seq, allocate=allocate)"),
        "first_seq": (seam, "                position=position, first_seq=1, "
                             "allocate=allocate)"),
    }
    for flag, (old, new) in mutations.items():
        assert old in source, (
            f"the {flag} mutation no longer matches the tree — it has drifted "
            "and must be re-pointed at the code it describes")
        mutated = source.replace(old, new, 1)
        problems = gate.retry_wrapper_forwards_the_seam_flags(mutated)
        assert problems, (
            f"the gate passed a retry wrapper that drops `{flag}` — a flag "
            "bound at the door and discarded one frame in")


# ── 3. /health distinguishes the two, per label ────────────────────────────

def test_health_publishes_LOST_and_LAGGING_per_label_and_names_the_newest(
        armed, counts, monkeypatch):
    """Acceptance 1, on the surface an operator curls.

    ``record_write_failures`` keeps its shape (reason → total, the history) and
    the split rides beside it. The newest refusal's class is published as
    ``degraded_durability`` so a red deployment is readable without guessing, and
    the retry channel rides in the same snapshot.
    """
    from tortoise import hosted_api

    # The counters are process-global and cumulative, so this leg starts from a
    # known zero — the same isolation its siblings assert as a DELTA.
    monitoring.clear_record_write_failure_counters()
    monitoring.clear_record_last_refusal()
    monitoring.record_record_write_failure("write_failed", lost=True)
    monitoring.record_record_write_failure("plan_refused", lost=False)
    monitoring.record_write_retry("deadlock_detected", "recovered")

    monkeypatch.delenv(rw.RECORD_DSN_ENV, raising=False)
    block = hosted_api._record_health()

    split = block["record_write_failures_durability"]
    assert set(split) == set(monitoring.RECORD_WRITE_DURABILITIES), (
        f"the closed class set is not zero-padded: {sorted(split)}")
    assert split["lost"].get("write_failed") == 1, split
    assert split["lagging"].get("plan_refused") == 1, split
    # The history still totals across the classes.
    assert block["record_write_failures"]["write_failed"] == 1
    assert block["record_write_failures"]["plan_refused"] == 1
    assert block["record_write_retries"].get("recovered") == 1, block[
        "record_write_retries"]
    # The newest refusal here is the `plan_refused`, so the window verdict names
    # lagging; the point is that it names ONE of the two rather than nothing.
    assert block["degraded"] is True
    assert block["degraded_durability"] == "lagging", block["degraded_durability"]
    assert block["ok"] is False, "a refusal inside the window must not read ok"

def test_health_seeds_the_new_keys_NULL_on_a_failed_snapshot(monkeypatch):
    """The #9548 missing-key class, for the two keys this change adds.

    A key assigned only in the success arm is ABSENT exactly when the snapshot
    failed, and an absent ``record_write_failures_durability`` reads as "nothing
    was lost".
    """
    from tortoise import hosted_api

    def _boom():
        raise RuntimeError("counter snapshot unavailable")

    monkeypatch.setattr(monitoring, "record_write_failure_counts", _boom)
    block = hosted_api._record_health()

    assert block["counters_error"], block
    assert block["record_write_failures_durability"] is None, block[
        "record_write_failures_durability"]
    # #12822 review: this arm — the one a REAL counter-read failure reaches — is
    # where the missing-key class bites hardest, so both new keys are asserted
    # here and not only on the seam-unimportable arm above.
    assert block["record_write_failure_causes"] is None, block[
        "record_write_failure_causes"]
    assert block["degraded_cause"] is None, block["degraded_cause"]
    assert block["record_write_retries"] is None, block["record_write_retries"]
    assert block["record_write_failures"] is None


# ── 4. WHY the write failed — the cause the counter could not be asked (#12822)
#
# `write_failed` is ONE token over a connect fault, a statement fault and a failed
# `commit()`, whose remedies are three different things. Until this channel the
# class existed only in the WARNING line, i.e. in the platform's log: #12822 spent
# six turns blocked on one `flyctl logs` grep, and #15094's own suggested scope is
# this field. These legs pin the channel, not the diagnosis.

class AdminShutdown(Exception):
    """The DRIVER's class for ``57P01``, by name — the token the map must carry.

    ⛔ Named the way ``psycopg2`` names it, which is NOT ``OperationalError``.
    psycopg2 maps every SQLSTATE to its CamelCase POSTGRES CONDITION name
    (``psycopg2.errors.lookup(code)``) and raises THAT for a coded error, so the
    NAME must be the condition class for the code it carries: ``lookup("57P01")``
    is ``AdminShutdown`` (a subclass of ``OperationalError``), ``lookup("42703")``
    is ``UndefinedColumn`` (a subclass of ``ProgrammingError``), ``lookup("57014")``
    is ``QueryCanceled``. The bare ``OperationalError`` is what a CONNECT-side
    failure raises, with no ``pgcode`` at all.

    ⚠️ A fake named after the DB-API class while carrying a ``pgcode`` — or named
    after one condition class while carrying ANOTHER's code, which this branch
    produced once as ``AdminShutdown/42703`` (caught in review, never on
    ``main``) — confirms a token the driver never emits, which is the defect this
    naming exists to prevent: the map's whole purpose is to name what an
    operator would grep for. And no driver class at all belongs on the
    ``plan_refused`` arm, which runs before any statement (see ``_plan_arm``
    below).
    """

    def __init__(self, message: str, pgcode: str) -> None:
        super().__init__(message)
        self.pgcode = pgcode


def test_the_COUNTED_refusal_names_the_failing_class_and_sqlstate(armed, counts):
    """The whole point: the counter can now be ASKED, on the REAL wrap depth.

    Production's class is 2-3 frames down (driver → ``RecordStatementError`` →
    ``RecordWriteError``), so the cause must come from the INNERMOST frame that
    carries a SQLSTATE: the outer name describes the wrap, and a leg that raises
    a bare driver error would not see the difference.
    """
    from tortoise import record_projection as rp

    def _seam(*_a, **_kw):
        try:
            raise AdminShutdown("server closed the connection unexpectedly",
                                "57P01")
        except AdminShutdown as driver_exc:
            try:
                raise rp.RecordStatementError("statement 1/3 failed") from driver_exc
            except rp.RecordStatementError as statement_exc:
                raise rw.RecordWriteError(
                    "the record write failed after 1 journal record(s)") \
                    from statement_exc

    armed.setattr(rw, "write_records", _seam)
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    assert monitoring.record_refusing()["cause"] == "AdminShutdown/57P01", (
        "the refusal does not name the failing class + SQLSTATE, so the counter "
        f"still cannot be asked: {monitoring.record_refusing()}")
    assert counts()["failures"] == {"write_failed": 1}
    causes = monitoring.record_write_failure_cause_counts()
    assert causes.get("AdminShutdown/57P01"), (
        f"the cause map did not record the class: {causes}")


def test_the_CALLER_facing_refusal_carries_the_same_cause(armed):
    """The per-call outcome names WHY this write failed (#12822/#15094).

    The ``/health`` aggregate counters cannot attribute ONE failed operation, so
    a caller that only sees ``refusal='write_failed'`` cannot tell a statement
    fault from a constraint violation or a connect fault. The cause the counter
    records on the refusal must ride the outcome the door hands back, and the
    ``WriteNotLandedError`` detail renders it for the caller.
    """
    from tortoise import record_projection as rp
    from tortoise.live_write import not_landed_arm_detail

    class SyntaxError(Exception):
        def __init__(self, message: str, pgcode: str) -> None:
            super().__init__(message)
            self.pgcode = pgcode

    def _seam(*_a, **_kw):
        try:
            raise SyntaxError("syntax error at or near \"when\"", "42601")
        except SyntaxError as driver_exc:
            try:
                raise rp.RecordStatementError("statement 1/3 failed") \
                    from driver_exc
            except rp.RecordStatementError as statement_exc:
                raise rw.RecordWriteError(
                    "the record write failed after 1 journal record(s)") \
                    from statement_exc

    armed.setattr(rw, "write_records", _seam)
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    assert result.cause == "SyntaxError/42601", (
        f"the refused outcome did not carry the failing class: {result.cause!r}")

    class _Live:
        appended = False
        refusal = result.refusal
        record = result

    detail = not_landed_arm_detail([_Live()])
    assert "cause='SyntaxError/42601'" in detail, detail
    # A cause-less arm keeps the old wording (no empty ``cause=None`` clause).
    class _CauseLess(_Live):
        record = rw.RecordWrite(
            outcome=rw.RecordWriteOutcome.REFUSED, refusal="write_failed")

    assert "cause=" not in not_landed_arm_detail([_CauseLess()])


def test_the_INNERMOST_coded_frame_wins_over_an_outer_wrap_carrying_a_code(
        armed, counts):
    """⛔ The leg that can actually FAIL if the frame ORDERING is removed.

    #12822 review P3: the leg above raises a chain in which ONLY the innermost
    frame carries a SQLSTATE, so it stays green under either ordering —
    ``reversed(chain)`` (innermost first, the shipped rule) or ``chain``
    (outermost first) walk the same 3-deep chain and both find ``57P01`` first.
    The ordering is the load-bearing half of ``_failure_cause`` ("the outer name
    describes the wrap"), so it needs a chain where an OUTER frame also carries
    a code — then the two orderings answer differently and only the shipped one
    names the driver's class.

    Mutant confirmed by construction: with ``reversed(chain)`` replaced by
    ``chain`` this asserts against ``RecordStatementError/XX000`` — the WRAP's
    code — and reds.
    """
    from tortoise import record_projection as rp

    def _seam(*_a, **_kw):
        driver_exc = AdminShutdown(
            "server closed the connection unexpectedly", "57P01")
        statement_exc = rp.RecordStatementError("statement 1/3 failed")
        # The OUTER wrap carries a code too, so "first coded frame" is no longer
        # the same frame in both orderings.
        statement_exc.pgcode = "XX000"
        statement_exc.__cause__ = driver_exc
        try:
            raise statement_exc
        except rp.RecordStatementError as wrapped:
            raise rw.RecordWriteError(
                "the record write failed after 1 journal record(s)") \
                from wrapped

    armed.setattr(rw, "write_records", _seam)
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    cause = monitoring.record_refusing()["cause"]
    assert cause == "AdminShutdown/57P01", (
        "the cause came from the outer WRAP rather than the innermost coded "
        f"frame — the frame walk is not innermost-first: {cause!r}")
    causes = monitoring.record_write_failure_cause_counts()
    assert causes.get("AdminShutdown/57P01"), causes
    assert "RecordStatementError/XX000" not in causes, (
        "the wrap's own SQLSTATE was counted as a cause class: "
        f"{causes}")


def test_a_TEXT_that_looks_like_a_code_is_not_a_code(armed):
    """Read from the driver's attribute, never parsed out of the message.

    ``_retryable_cause`` states the rule one function over, and the cost of
    breaking it here is a diagnosis built from a record's PAYLOAD: a point whose
    content happens to contain ``57014`` would otherwise be classified as a
    cancelled statement.
    """
    def _seam(*_a, **_kw):
        raise _Boom("violates check constraint: see 57014 and 55P03 in the row")

    armed.setattr(rw, "write_records", _seam)
    rw.write_live_record(_record(), tenant=TENANT, seq=None,
                         allocate=True, journal_skipped=True)

    assert monitoring.record_refusing()["cause"] == "_Boom", (
        "a SQLSTATE was taken from the exception's TEXT, not its attribute")


def test_an_arm_holding_no_exception_names_NO_cause(armed):
    """``None`` is a measurement, not a gap — a position refusal has no driver class.

    Inventing one would publish a guess on the surface an operator diagnoses
    from, which is the failure ``_failure_cause``'s ``None`` return exists to
    avoid.
    """
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=False)

    assert result is not None and result.refusal == "write_failed", result
    assert monitoring.record_refusing()["cause"] is None, (
        "a refusal with no exception in scope published an invented cause")
    assert monitoring.record_write_failure_cause_counts() == {}, (
        "a cause-less refusal put a bucket in the map — `None` must be a "
        f"measurement on BOTH surfaces, not only the stamp: "
        f"{monitoring.record_write_failure_cause_counts()}")


def test_the_cause_map_is_BOUNDED_and_never_drops_a_refusal(armed):
    """The cap folds into ``other``; the counts still sum to the refusals
    that STATED a cause.

    A cause set is open-ended (a bare class, or ``class/SQLSTATE`` — whatever
    :func:`tortoise.record_writer._failure_cause` reads off the chain), so the
    map is bounded — but a bounded map that DROPS the overflow would under-report
    the very thing it exists to expose, one bucket at a time.
    """
    monitoring.clear_record_write_failure_counters()
    try:
        total = monitoring.RECORD_FAILURE_CAUSE_CAP + 4
        for index in range(total):
            monitoring.record_record_write_failure(
                "write_failed", lost=True, cause=f"_Class{index}")
        causes = monitoring.record_write_failure_cause_counts()

        assert len(causes) == monitoring.RECORD_FAILURE_CAUSE_CAP + 1, (
            f"the map is unbounded at {len(causes)} causes: {causes}")
        assert sum(causes.values()) == total, (
            f"a refusal was DROPPED to stay in bounds: {causes} sums to "
            f"{sum(causes.values())} of {total}")
        assert causes[monitoring.RECORD_FAILURE_CAUSE_OTHER] == (
            total - monitoring.RECORD_FAILURE_CAUSE_CAP), causes
    finally:
        monitoring.clear_record_write_failure_counters()


def test_health_publishes_the_cause_and_the_newest_one(armed, monkeypatch):
    """On the surface an operator curls — beside the reason, never instead of it."""
    from tortoise import hosted_api

    monitoring.clear_record_write_failure_counters()
    monitoring.clear_record_last_refusal()
    monitoring.record_record_write_failure("write_failed", lost=True,
                                           cause="QueryCanceled/57014")
    monkeypatch.delenv(rw.RECORD_DSN_ENV, raising=False)

    block = hosted_api._record_health()

    assert block["record_write_failure_causes"] == {"QueryCanceled/57014": 1}, (
        block["record_write_failure_causes"])
    assert block["degraded_cause"] == "QueryCanceled/57014", block["degraded_cause"]
    # The keys it rides beside are untouched: this is an addition, not a rename.
    assert block["degraded_durability"] == "lost"
    assert block["record_write_failures"]["write_failed"] == 1


def test_a_chain_with_NO_code_anywhere_names_the_INNERMOST_class(armed):
    """No SQLSTATE at all → the driver's OWN class, never the outer wrap.

    This is the branch production's CONNECT fault takes (``RecordConnectError``
    raised over a psycopg2 ``OperationalError``, which carries no ``pgcode``),
    and — until this leg — the branch nothing could distinguish: both coded legs
    (``…names_the_failing_class_and_sqlstate`` and
    ``…INNERMOST_coded_frame_wins…``) carry a SQLSTATE on the frame they want, so
    they return from the coded branch before reaching the fallback. That left
    ``type(chain[-1]).__name__`` → ``type(chain[0]).__name__`` GREEN, and the
    mutant would publish the WRAP (``RecordWriteError``) on the one surface that
    exists to name the cause.
    """
    from tortoise import record_projection as rp

    def _seam(*_a, **_kw):
        try:
            raise _Boom("server closed the connection unexpectedly")
        except _Boom as driver_exc:
            try:
                raise rp.RecordStatementError("statement 1/3 failed") from driver_exc
            except rp.RecordStatementError as statement_exc:
                raise rw.RecordWriteError(
                    "the record write failed after 1 journal record(s)") \
                    from statement_exc

    armed.setattr(rw, "write_records", _seam)
    result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                  allocate=True, journal_skipped=True)

    assert result is not None and result.refusal == "write_failed", result
    cause = monitoring.record_refusing()["cause"]
    assert cause == "_Boom", (
        "a chain carrying no SQLSTATE named the outer WRAP rather than the "
        f"innermost driver class: {cause!r}")


def test_a_PRE_12822_three_long_stamp_still_answers(monkeypatch):
    """The defensive read ``record_refusing()`` documents, actually EXECUTED.

    A three-long stamp is the pre-#12822 shape the module can still hold (a test
    stand-in, a stale tuple), and ``record_refusing()`` is behind the liveness
    endpoint Fly probes — so indexing a fourth field unguarded would replace
    ``/health``'s answer with an ``IndexError``, the "must answer, always"
    contract every read in ``monitoring`` keeps. The only three-long stamp in the
    tree (`tests/test_record_searchkeys_10620.py`) is written with the clock
    moved PAST the window, so it returns at the age check and the guard itself
    was executed by nothing — which left its mutant (``stamp[3]``, unguarded)
    green.
    """
    import time as _time

    monkeypatch.setattr(monitoring, "_RECORD_LAST_REFUSAL",
                        (_time.monotonic(), "write_failed", "lost"))

    refusing = monitoring.record_refusing()

    assert refusing is not None, "a fresh three-long stamp must read as refusing"
    assert refusing["reason"] == "write_failed", refusing
    assert refusing["durability"] == "lost", refusing
    assert refusing["cause"] is None, (
        "a pre-#12822 stamp must answer 'the site named no cause', never raise: "
        f"{refusing}")


def test_the_cause_map_SUMS_under_concurrent_writers(monkeypatch):
    """The lock the cap test and the increment share, pinned DETERMINISTICALLY.

    ``token not in RECORD_FAILURE_CAUSES`` + ``len(...) >= CAP`` is a
    check-then-insert and ``RECORD_FAILURE_CAUSES[token] = ...get(token, 0) + 1``
    is a read-modify-write — neither atomic — and the record's write path is
    driven by a worker POOL (``hosted_api._CAPTURE_EXECUTOR``, up to 8 threads)
    where refusals arrive in bursts (#11783: 182 in one window). Racing writers
    then read the same previous count and an increment is LOST: measured on the
    unlocked body, 8 401-92 321 of 100 000 — a map that under-reports MOST when
    the write path is busiest, which is backwards for the channel that exists to
    explain a burst.

    ⛔ The window is too narrow to hit reliably on an idle box (a plain
    many-thread loop stayed green under the lock's removal, which is exactly how
    a concurrency leg becomes a leg that cannot fail). So the dict the module
    counts into is swapped for one whose READ yields the GIL: it changes nothing
    about what is stored, it only widens the gap the read-modify-write must hold
    a lock across — deterministically red without the lock, green with it.
    """
    import threading
    import time

    class _YieldingDict(dict):
        """Reads yield, so an UNLOCKED read-modify-write always interleaves."""

        def get(self, key, default=None):
            value = super().get(key, default)
            time.sleep(0.0005)
            return value

    writers, per_writer = 6, 40
    monkeypatch.setattr(monitoring, "RECORD_FAILURE_CAUSES", _YieldingDict())
    try:
        def _worker():
            for _ in range(per_writer):
                monitoring.record_record_write_failure(
                    "write_failed", lost=True, cause="AdminShutdown/57P01")

        threads = [threading.Thread(target=_worker) for _ in range(writers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        causes = monitoring.record_write_failure_cause_counts()
        assert sum(causes.values()) == writers * per_writer, (
            "a concurrent increment was LOST, so the map under-reports the "
            f"refusals it exists to explain: {causes}")
        assert causes.get("AdminShutdown/57P01") == writers * per_writer, causes
    finally:
        with monitoring._RECORD_FAILURE_CAUSE_LOCK:
            monitoring.RECORD_FAILURE_CAUSES.clear()


def test_THE_allocator_AND_plan_refused_arms_name_their_class(armed):
    """The ALLOCATOR and `plan_refused` arms forward the cause too (#12822).

    Only the generic `write_failed` arm was pinned, so deleting either
    forwarding `cause=` left both suites green — the class could regress to
    `None` silently on the two arms where it does the most work:

    * `plan_refused` — ⛔ whose cause is the PROJECTOR's own class, never a
      driver's: the plan build executes NO statement and holds no connection
      (`replay_plan`: "Every statement a full replay emits, in order, WITHOUT
      executing any"), so the token is whatever IT raised, named by its
      innermost frame. ⛔ That set is OPEN — the projector's classes,
      `TypeError`/`ValueError` from payload serialization, `OSError`/
      `UnicodeDecodeError` from the migrations-file read — so it must not be
      pinned as a closed list; what is closed, TODAY, is the other half — nothing
      in the plan build can carry a SQLSTATE, because no driver is in this chain.
      ⚠️ That half is a property of today's plan build, not a structural guard:
      the door names the innermost CODED frame of the WHOLE chain, so a
      plan-build refusal that ever wrapped a driver error would publish that pair.
      A `DatatypeMismatch` is a statement that RAN,
      which the runbook already records as `write_failed`, and the
      schema-not-on-disk case is `RecordProjectionError` from the migrations-file
      parse, not a `ProgrammingError` from a server. The class still separates
      the shapes (a `TypeError` is a payload fix, a missing schema is a
      redeploy); a driver class in this chain would name a pair the arm cannot
      emit.
    * the ALLOCATOR arm's `CursorNotActive` vs `PositionCollision` are likewise
      two different repairs that the bare token cannot separate.

    Scope, stated so the name is not read as wider than the leg (#16157 review
    F1/F3): it is NOT every exception-bearing arm — `journal_collision` and the
    SDK's own writer both hold an exception and name no class, the former
    deliberately, and so does the door's `malformed_dsn` arm (it holds the
    `RecordWriteError` from `record_dsn()` and publishes none; its REASON token
    is the whole fact). And the allocator half pins what the channel PUBLISHES
    for a `CursorNotActive` failure, not the arm's identity: it shares the
    `write_failed` token and the same `_failure_cause` with the generic fallback
    below it, so its assertions are equally satisfied by that fallback (the
    arm's own identity is pinned by its warning text, in
    `tests/test_12894_record_cursor_live.py`). The `plan_refused` half IS
    arm-bound, because its refusal token differs.
    """
    from tortoise import record_allocator as ra
    from tortoise import record_projection as rp

    def _plan_arm(*_a, **_kw):
        # ⛔ NO DRIVER CLASS HERE, and the reason is the arm's own definition: the
        # plan build runs BEFORE any statement and holds no connection
        # (`replay_plan`), so nothing in this chain can carry a SQLSTATE. WHICH
        # non-driver class it is, is an OPEN set (see the docstring above) — do
        # not enumerate it here either. A closed list in this spot is how this
        # leg's own claim went wrong twice.
        plan_exc = rp.RecordProjectionError(
            "the record schema is not on disk — no CREATE TABLE found for event")
        # The phase marker `_plan_refusal_cause` requires (it classifies the
        # PHASE, never the class — see its docstring).
        setattr(plan_exc, rp.PLAN_BUILD_PHASE_ATTR, True)
        raise rw.RecordWriteError("the record write failed") from plan_exc

    def _allocator_arm(*_a, **_kw):
        try:
            raise ra.CursorNotActive("the cursor was not armed")
        except ra.CursorNotActive as inactive:
            raise rw.RecordWriteError("the record write failed") from inactive

    for refusal, seam, cause in (
            ("plan_refused", _plan_arm, "RecordProjectionError"),
            ("write_failed", _allocator_arm, "CursorNotActive")):
        monitoring.clear_record_write_failure_counters()
        monitoring.clear_record_last_refusal()
        armed.setattr(rw, "write_records", seam)
        result = rw.write_live_record(_record(), tenant=TENANT, seq=None,
                                      allocate=True, journal_skipped=True)

        assert result is not None and result.refusal == refusal, (cause, result)
        assert monitoring.record_refusing()["cause"] == cause, (
            f"the {refusal} arm published no cause, so the counter cannot "
            f"choose between its remedies: {monitoring.record_refusing()}")
        assert monitoring.record_write_failure_cause_counts().get(cause) == 1, (
            monitoring.record_write_failure_cause_counts())


def test_the_SDK_refusal_forwards_the_caught_exception_cause(monkeypatch):
    """Every SDK refusal arm publishes the class it caught (#16159 / #12822).

    ``TortoiseSDK._record_write_failure`` held ``exc`` only to print it in the
    WARNING, so the one refusal path that runs when ``record_writer`` itself
    cannot be imported (``seam_unimportable``) left both the cause map and the
    ``refusing()["cause"]`` field empty. The cause builder must live outside
    ``record_writer`` for exactly that arm, so the test also blocks that import
    while driving it.
    """
    import sys

    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    saved_rw = sys.modules.get("tortoise.record_writer")
    cases = (
        # (reason, exception, expected token, block record_writer?)
        ("seam_unimportable", ImportError("no module named record_writer"),
         "ImportError", True),
        ("malformed_dsn", rw.RecordWriteError("TORTOISE_RECORD_DSN is malformed"),
         "RecordWriteError", False),
        ("no_journal", RuntimeError("armed but no JSONL journal"),
         "RuntimeError", False),
    )
    for reason, exc, expected, block_rw in cases:
        monitoring.clear_record_write_failure_counters()
        monitoring.clear_record_last_refusal()
        if block_rw:
            sys.modules["tortoise.record_writer"] = None
        try:
            sdk._record_write_failure(reason, exc, lost=True)
        finally:
            if block_rw:
                sys.modules["tortoise.record_writer"] = saved_rw

        refusing = monitoring.record_refusing()
        assert refusing is not None and refusing["cause"] == expected, (
            f"the SDK's {reason} arm published no cause: {refusing}")
        assert monitoring.record_write_failure_cause_counts().get(expected) == 1, (
            f"the SDK's {reason} cause was not counted: "
            f"{monitoring.record_write_failure_cause_counts()}")
        assert monitoring.record_write_failure_counts().get(reason) == 1, (
            f"the SDK's {reason} refusal counter did not increment once: "
            f"{monitoring.record_write_failure_counts()}")
