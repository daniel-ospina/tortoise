"""#13134 — the capture door is GATED, and its over-cap arm is the FOLD.

THE BYPASS THIS PINS. ``graph_storage`` measures the DERIVED FalkorDB cache and
was gated on ``points``/``documents`` only, so ``enforce_allowances`` returned at
``if resource not in dim.resources`` BEFORE reading the meter: an over-cap
tenant's capture was never compared, while the same tenant's points writes
refused. The capture lane writes graph bytes — the ``:Session`` MERGE, the
episodic turn ``:Point``s and the redaction counters.

THE RULING THIS IMPLEMENTS. The owner decision of 2026-11-23 (relayed on #13134
from #13989) is that the product does not refuse on RAM alone — the excess moves
off the projection. So the door declares ``truth_carried`` (from a MEASURED
proof, ``record_writer.record_holds_turns``) and the over-cap reading becomes a
``CacheFoldDenial`` the capture writer consumes.

WHAT IS PINNED, in the order the fix is built:

* the gate — ``sessions`` is now one of this dimension's doors; the DEFAULT arm
  (no proof) REFUSES it, the ``truth_carried`` arm SERVES it and RETURNS the
  denial (the value the door has to carry, because the gate runs under a copy of
  the request context);
* the token dimension's precedence — with both dims armed and over their caps on
  this door, the refusal names ``capture_extraction`` (tokens), not the graph,
  and no denial survives it;
* the write lane — the capture's turns reach the RECORD, the graph keeps no turn
  node, and the one pure-cache statement (the redaction counter) is NOT issued;
* the safety arm — when the record refuses the turns at the write, the GRAPH
  takes them even with a denial in hand: truth outranks the cap;
* ⛔ THE HOSTED DOOR ITSELF (section 3) — the fix's production half is two
  keyword handoffs in ``hosted_api._capture_session_impl``: its MEASURED
  ``truth_carried=`` and the ``cache_fold_denial=`` it gives the writer. Pinning
  them only at the gate/``_write_session_and_turns`` level let mutants that
  re-open the bypass or INVERT the ruling survive the whole suite, so the door is
  driven end to end here — over-cap capture SERVED, the cache write skipped,
  **no verdict left in the request context**, and the same call REFUSED the
  moment the proof is absent.

⚠️ NOT pinned here, deliberately: any eviction or deletion (#10976 untouched)
and any allowance number. The writes that happen AFTER the record phase (the
Event mint, the session ``:Source`` and extraction's Points) ARE now pinned — but
only in the direction that matters: the door must leave them untouched, i.e. it
must leave NO verdict behind for them to consume (see section 3).
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

import tortoise.sdk as sdk_mod
from tortoise.allowance_gate import (
    CacheFoldDenial,
    MeterReading,
    cache_fold_denial,
    clear_cache_fold_denial,
    enforce_allowances,
)
from tortoise.quota import QuotaExceededError
from tortoise.record_writer import RecordWrite, RecordWriteOutcome

ORG = "team-13134"

_APPLIED = RecordWrite(outcome=RecordWriteOutcome.APPLIED, events=1,
                       statements=2, first_seq=1, last_seq=1)


def _limits(**overrides) -> dict:
    return {"org_id": ORG, "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


def _meter(used: float):
    def _read(_org: str) -> MeterReading:
        return MeterReading(
            used=used,
            measured_at=datetime.now(UTC).isoformat(),
            estimated=True,
            note="SAMPLING ESTIMATE that excludes the HNSW vector index",
        )

    return _read


#: 244 MB of cache against solo's 77 MB cap — 3.2x, past the 1.5x hard stop.
OVER_CAP = {"graph_storage": _meter(244.0)}


@pytest.fixture(autouse=True)
def _clean_verdict():
    clear_cache_fold_denial()
    yield
    clear_cache_fold_denial()


# ── 1. the gate: the door is gated, and its over-cap arm is the fold ────────


def test_the_capture_door_is_gated_and_its_over_cap_arm_is_the_fold():
    """The bypass closes WITHOUT turning into a refusal of capture.

    Same door, same reading, two arms:
      * no proof -> ``QuotaExceededError``. This is the arm that used to be a
        silent skip (the graph is the turns' only durable copy there, which is
        the exception #13829's two-armed rule names);
      * ``truth_carried`` -> the write is SERVED and the denial is both
        published (ContextVar, for a fold in this context) and RETURNED (the
        value the hosted door must carry across its thread boundaries).
    """
    armed = _limits(max_graph_storage_mb=77)

    clear_cache_fold_denial()
    with pytest.raises(QuotaExceededError):
        enforce_allowances(armed, resource="sessions", meters=OVER_CAP)
    assert cache_fold_denial() is None, (
        "a refused write published a verdict for a fold that will never happen")

    served = enforce_allowances(armed, resource="sessions", meters=OVER_CAP,
                                truth_carried=True)
    assert isinstance(served, CacheFoldDenial), (
        "the door has nothing to carry across the offload boundary — it would "
        "have to re-derive the verdict or read a ContextVar it cannot see")
    assert served.dimension == "graph_storage"
    assert served.used == 244.0
    assert served.estimated is True
    # ...and the same object is what a fold in THIS context consumes.
    assert cache_fold_denial() is served


def test_a_token_exhausted_tenant_is_told_tokens_not_graph():
    """Both dimensions gate ``sessions``; the refusal that fires must name its own.

    The graph dimension publishes a FOLD DENIAL rather than raising, so it cannot
    mask the token dimension's refusal — and the published denial must not
    outlive that refusal (a later fold in the same context would consume a
    verdict for a write that was refused).
    """
    armed = _limits(max_graph_storage_mb=77, max_extraction_tokens=1_000)
    meters = {**OVER_CAP,
              "capture_extraction": _meter(50_000.0)}

    clear_cache_fold_denial()
    with pytest.raises(QuotaExceededError) as refusal:
        enforce_allowances(armed, resource="sessions", meters=meters,
                           truth_carried=True)
    assert getattr(refusal.value, "resource", None) == "capture_extraction", (
        "a token-exhausted tenant was refused by the GRAPH dimension (or by an "
        "unnamed one), which is the wrong allowance to point them at")
    assert cache_fold_denial() is None, (
        "the graph's verdict survived a write that a later dimension REFUSED — "
        "the next fold in this context would deny a cache write nobody capped")


# ── 2. the write lane: record takes the capture, the cache declines ─────────


@pytest.fixture()
def sdk(tmp_path, monkeypatch):
    """The embedded door with a journal — the state in which the record holds turns."""
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    from tortoise.sdk import TortoiseSDK

    instance = TortoiseSDK(db_path=str(tmp_path / "cap.db"),
                           event_log_path=str(tmp_path / "events.jsonl"))
    instance._bind_record_tenant("org-13134", "g-13134")
    return instance


class _RecordSeam:
    """The record seam, keeping what it was handed and reporting ``outcome``."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.records: list[dict] = []

    def __call__(self, record, **kwargs):
        self.records.append(record)
        return self.outcome

    def turn_snapshots(self) -> list[dict]:
        out: list[dict] = []
        for record in self.records:
            if record.get("type") == "PointAdded":
                out.append(record["point"])
            elif record.get("type") == "TurnsRecorded":
                out.extend(record.get("turns") or ())
        return out


def _capture(sdk, sid: str, **kwargs):
    return sdk_mod._write_session_and_turns(
        sdk._get_proj(), sdk, sid,
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
        now="2026-12-04T00:00:00+00:00", **kwargs)


def _redactions_in_graph(sdk, sid: str):
    # ⛔ `ro_query`, deliberately: the assertion is a READ, and `tools/sdk_privatise.py --check`
    # is a RATCHET over untyped `.query(`/`.update(`/`.delete(` receivers (an object it cannot
    # type is counted, and a NEW one reds `surface-guard`) — so a read goes through the
    # read-only verb rather than adding an untyped mutating-door receiver to a new file.
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_redactions",
        params={"sid": sid}).result_set
    return rows[0][0] if rows else "no-session"


def _denial() -> CacheFoldDenial:
    """The real verdict, minted by the real gate for the real reading."""
    return enforce_allowances(_limits(max_graph_storage_mb=77),
                              resource="sessions", meters=OVER_CAP,
                              truth_carried=True)


def test_the_capture_reaches_the_record_and_the_cache_declines(sdk, monkeypatch):
    """One test, both ends: the record has every turn, the graph took no cache write.

    The CONTROL is the second capture on the same SDK with no verdict — its
    counter DOES land — so "the property is absent" cannot pass for the wrong
    reason (a statement that never runs at all).
    """
    seam = _RecordSeam(_APPLIED)
    monkeypatch.setattr("tortoise.record_writer.write_live_record", seam)

    denial = _denial()
    clear_cache_fold_denial()
    declined = _capture(sdk, "declined-session", cache_fold_denial=denial)

    # the RECORD holds the capture...
    assert [s["content"] for s in seam.turn_snapshots()] == [
        "[user] a", "[assistant] b"], (
        "the capture's turns did not reach the record — the cache declined them "
        "and nothing else holds them")
    assert sdk_mod._capture_turn_ids(sdk._get_proj(), "declined-session") == []
    # ...the outcome is NAMED, not a silence...
    assert declined["cache_fold"] is not None
    assert declined["cache_fold"]["dimension"] == "graph_storage"
    assert declined["cache_fold"]["outcome"] == "not_applied"
    # ...and the one cache-only statement was NOT issued.
    assert _redactions_in_graph(sdk, "declined-session") is None, (
        "the over-cap cache was still written: the verdict did not bind the "
        "capture's own fold")
    # the count still reaches the RECORD (the trailing SessionRecorded), so the
    # skip is projection lag and not a lost value.
    assert any(r.get("type") == "SessionRecorded"
               and "capture_redactions" in r for r in seam.records)

    # CONTROL: the same capture without a verdict writes the counter.
    control = _capture(sdk, "control-session", cache_fold_denial=None)
    assert control["cache_fold"] is None
    assert _redactions_in_graph(sdk, "control-session") == 0


def test_the_graph_takes_the_turns_when_the_record_refuses_the_write(sdk, monkeypatch):
    """⛔ THE SAFETY ARM: truth outranks the cap.

    A verdict is a statement about where a write may GO, never a licence to lose
    it. The record can refuse after its preflight approved it (the database went
    unreachable, the breaker tripped, the fold declined the record), and on that
    arm the graph is the turns' ONLY home — so they are written there even though
    the cache is over its cap.
    """
    monkeypatch.setattr("tortoise.record_writer.write_live_record",
                        _RecordSeam(None))

    clear_cache_fold_denial()
    _capture(sdk, "refused-session", cache_fold_denial=_denial())

    assert sorted(sdk_mod._capture_turn_ids(sdk._get_proj(),
                                            "refused-session")) == [
        "refused-session_t0", "refused-session_t1"], (
        "the record refused the turns AND the cache verdict suppressed the graph "
        "write: the transcript reached no store, which is the one outcome this "
        "whole change may not have")


# ── 3. the hosted DOOR: the fix's own two handoffs, driven end to end ──────
#
# ⛔ WHY THIS SECTION EXISTS (#13134 review round 2, P2). The production half of
# the fix is TWO KEYWORD HANDOFFS inside ``hosted_api._capture_session_impl``:
#
#   * ``truth_carried=_capture_truth_carried`` — the MEASURED proof, from
#     ``record_writer.record_holds_turns``;
#   * ``cache_fold_denial=_capture_cache_denial`` — the verdict given to the
#     write lane.
#
# Sections 1 and 2 pin the two ENDS of that seam and never the seam: the gate is
# driven directly and ``_write_session_and_turns`` is handed a hand-minted
# denial, so ``grep -rn _capture_truth_carried tests/`` found a docstring and
# nothing else. Two mutants therefore survived the whole suite:
#
#   ``truth_carried=_capture_truth_carried`` -> ``truth_carried=False``
#       → an over-cap capture is REFUSED: the exact INVERSION of the 2026-11-23
#         ruling (the excess moves off the projection, the capture is served).
#   delete ``cache_fold_denial=_capture_cache_denial``
#       → the gate serves and the cache KEEPS TAKING the write: #13134's bypass,
#         re-opened, with a "declined" warning that never fires.
#
# Both are reddened by the single drive below, which reaches the door's own
# keyword arguments because it drives the real impl.

CONV = [
    {"role": "user", "content": "the capture door is gated (#13134)."},
    {"role": "assistant", "content": "and its over-cap arm is the fold"},
]


def _graph_row(used: float) -> dict:
    """A MEASURED graph-storage row, in the meter's own shape.

    The door does not take a ``meters=`` override (that seam belongs to the gate's
    callers), so the reading is injected at its PRODUCTION source — the gauge
    reader `allowance_gate._graph_storage_mb` calls. Everything above it (the
    meter, the dimension, the hard stop) is the real code.
    """
    return {"graph_storage_mb": used,
            "graph_storage_measured_at": datetime.now(UTC).isoformat(),
            "graph_storage_repeats": 1}


class _DoorResult:
    def __init__(self, receipt, sdk, seam, handoff, written, leftover):
        self.receipt = receipt
        self.sdk = sdk
        self.seam = seam
        self.handoff = handoff
        self.written = written
        self.leftover = leftover


def _drive_door(monkeypatch, tmp_path, *, session_id: str,
                record_tenant: bool) -> _DoorResult:
    """Drive ``hosted_api._capture_session_impl`` with the graph cap ARMED.

    ``record_tenant`` is the PROOF, and nothing else changes between the arms: an
    SDK with a bound record tenant and a durable journal is what
    ``record_holds_turns`` measures, and the same SDK without the tenant is a
    door that cannot claim its write truth-carried. The extraction is canned (the
    ``_run_capture_bounded`` seam, #11808's own harness) so the drive stays
    offline and deterministic.
    """
    import asyncio

    import tortoise.record_writer as record_writer
    from tortoise import hosted_api as ha
    from tortoise import metering
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://unused/record")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(metering, "get_graph_storage_reading",
                        lambda _org: _graph_row(244.0))
    seam = _RecordSeam(_APPLIED)
    monkeypatch.setattr(record_writer, "write_live_record", seam)

    instance = TortoiseSDK(db_path=str(tmp_path / f"{session_id}.db"),
                           event_log_path=str(tmp_path / f"{session_id}-events.jsonl"))
    if record_tenant:
        # The journal (`event_log_path`) is armed for BOTH arms on purpose: the
        # tenant is the one fact that flips, so the refusal arm cannot pass for
        # "no journal" when the claim under test is "no proof".
        instance._bind_record_tenant(ORG, f"g-{session_id}")

    async def _sdk_for(_org, **_kwargs):
        return instance

    async def _bounded(_slot, _fn, /, *_args, **_kwargs):
        return ([{"id": f"{session_id}-p0", "content": "c"}],
                {"errors": [], "warnings": [], "mode": "v2", "stats": {}})

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk_for)
    monkeypatch.setattr(ha, "_run_capture_bounded", _bounded)

    # ⛔ THE HANDOFF OBSERVER. The door hands its verdict to the shared writer
    # through ONE keyword (`cache_fold_denial=`) in a submission, so the test
    # records what the door PASSED and what the writer RETURNED without changing
    # either: the wrapped callee is the real one. This is the seam the fix IS —
    # deleting the keyword (or the reservation that feeds it) is reddened here
    # and nowhere else.
    real_write = ha._write_session_and_turns
    handoff: dict = {}

    def _observed_write(*args, **kwargs):
        # ⛔ No `.update(` spelling at all: `tools/sdk_privatise.py --check` is a RATCHET over
        # untyped `.update(`/`.query(`/`.delete(` receivers that cannot type the receiver, so ANY
        # `X.update(` here — including `dict.update(handoff, …)` — is a NEW counted row in a new
        # file. The kwargs are recorded by name instead, which is all this observer needs.
        handoff["__kwargs__"] = dict(kwargs)
        written = real_write(*args, **kwargs)
        handoff["__returned__"] = written
        return written

    monkeypatch.setattr(ha, "_write_session_and_turns", _observed_write)

    org = {"org_id": ORG, "graph_id": None, "key_id": None, "tier": "solo",
           "scopes": [], "legacy_full_access": True, "max_points": 100_000,
           "max_sessions": None,
           # solo's armed cap (#13084): the reading above is 3.2x it, past the
           # 1.5x hard stop, so every arm below is genuinely over the cap.
           "max_graph_storage_mb": 77}
    body = ha.SessionRequest(conversation=CONV, session_id=session_id,
                             harness="claude")
    slot = ha._reserve_capture_slot(ha._capture_session_key(org, session_id))

    # ⛔ THE VERDICT IS READ INSIDE THE DRIVE, and that is load-bearing:
    # ``asyncio.run`` runs the coroutine in a Task created with a COPY of the
    # caller's context, so a ContextVar the door sets (or leaks) is INVISIBLE to
    # the test afterwards — a post-`asyncio.run` read would pass on the very
    # pre-fix code this pins. Read it in the door's own context, right after the
    # capture, where a leaked verdict is still there to find.
    async def _drive():
        receipt = await ha._capture_session_impl(body, None, org, slot=slot)
        return receipt, cache_fold_denial()

    try:
        receipt, leftover = asyncio.run(_drive())
    finally:
        slot.release()
    return _DoorResult(receipt, instance, seam, handoff,
                      handoff.get("__returned__"), leftover)


def test_the_door_SERVES_the_over_cap_capture_and_leaves_no_verdict_behind(
        monkeypatch, tmp_path, force_sparse_tfidf):
    """⛔ THE FIX'S OWN SEAM, and the #13829 lifetime rule, in one drive.

    ``force_sparse_tfidf`` is the suite's own embedder-OFF pin (#2573/#2772). The
    subject is the quota seam; the event mint's LOCAL embedder load is a
    cache/HF round trip this test has no opinion about, and under the hermetic
    egress guard an uncached model costs ~2 minutes of blocked retries to learn
    a fact this test never asserts.

    Three assertions about the seam, each with the mutant that reddens it
    (plus the two witnesses that stop them passing for the wrong reason):

    * the capture is SERVED — mutant ``truth_carried=False`` at the door: the
      call raises a 402 instead, the inversion of the ruling this change
      implements;
    * the door HANDS the verdict to the write lane, and the writer NAMES the
      fold it declined —— mutant: drop ``cache_fold_denial=_capture_cache_denial``
      from the writer call: the gate serves and the verdict is dropped, which is
      #13134's bypass re-opened;
    * the CACHE took no redaction-counter write, and the RECORD holds both turns
      (so "the cache declined" cannot pass on a capture that wrote nothing
      anywhere);
    * NO VERDICT IS LEFT in the request context —— mutant: re-publish the
      returned verdict at the door without an exit clear (the previous head's
      behaviour): the extraction Event, the session ``:Source`` and the Points
      this request writes AFTER the record phase inherit a verdict about a write
      that already happened, and `_create_point` can refuse on it.
    """
    clear_cache_fold_denial()
    run = _drive_door(monkeypatch, tmp_path, session_id="s-door-served",
                      record_tenant=True)
    receipt = run.receipt

    # 1. SERVED — the ruling, not a refusal.
    assert isinstance(receipt, dict), receipt
    assert receipt.get("status") != "error", receipt
    # …with the MEASURED proof actually claimed at the door (mutant: hard-code
    # `truth_carried=False` → the call raises a 402 before reaching here).
    handed = run.handoff["__kwargs__"].get("cache_fold_denial")
    assert isinstance(handed, CacheFoldDenial), (
        "the door did not HAND its cache-fold verdict to the write lane — the "
        f"gate served, and the verdict was dropped: {handed!r}")
    assert handed.dimension == "graph_storage"
    # …and the writer NAMED the fold in its own result.
    assert run.written is not None, "the door never reached the shared writer"
    fold = (run.written or {}).get("cache_fold")
    assert fold is not None and fold.get("dimension") == "graph_storage", (
        "the over-cap capture was served without NAMING the fold it declined — "
        f"the writer says nothing about the cache: {run.written!r}")
    assert fold.get("outcome") == "not_applied", fold

    # 2. the CACHE declined the one pure-cache statement …
    assert _redactions_in_graph(run.sdk, "s-door-served") is None, (
        "the over-cap cache still took the capture's write: the door's verdict "
        "never reached the write lane (#13134's bypass, re-opened)")

    # 3. … and the RECORD holds the turns, so the skip is projection lag.
    assert [t["content"] for t in run.seam.turn_snapshots()] == [
        "[user] the capture door is gated (#13134).",
        "[assistant] and its over-cap arm is the fold"], (
        "the turns reached neither the record nor the cache — the verdict "
        "suppressed the write it was only supposed to move")

    # 4. NOTHING is left for the writes that come after the record phase.
    assert run.leftover is None, (
        "the door left its verdict in the REQUEST context: every fold this "
        "request submits afterwards (the extraction Event, the session "
        "`:Source`, extracted Points) consumes a denial for a write that "
        "already happened — the #13829 rule that a verdict must never outlive "
        f"the write it describes ({run.leftover!r})")


def test_without_the_MEASURED_proof_the_door_REFUSES_the_over_cap_capture(
        monkeypatch, tmp_path, force_sparse_tfidf):
    """The other half of the ruling: `truth_carried` is MEASURED, not assumed.

    Same org, same reading, same journal, same armed DSN — only the record
    TENANT is absent, which is exactly the state in which the graph is the turns'
    only durable copy. There the graph dimension must still REFUSE (#13829's
    two-armed rule), and the refusal must be the mapped 402 body rather than an
    unmapped 500.

    Mutants this reddens on: hard-code ``truth_carried=True`` at the door (the
    capture is served although nothing can hold it), and drop the refusal from
    the gate's default arm.
    """
    from tortoise import hosted_api as ha

    clear_cache_fold_denial()
    with pytest.raises(ha.HTTPException) as refusal:
        _drive_door(monkeypatch, tmp_path, session_id="s-door-unproven",
                    record_tenant=False)

    assert refusal.value.status_code == 402, (
        "an over-cap capture whose truth cannot be proven was not refused with "
        f"the mapped quota body: {refusal.value!r}")
    detail = refusal.value.detail
    assert (detail.get("code") if isinstance(detail, dict) else None) == (
        "quota_exceeded"), detail
