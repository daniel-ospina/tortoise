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
    # The Session itself must stay out of the projection.
    assert _redactions_in_graph(sdk, "declined-session") == "no-session", (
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
                record_tenant: bool, used=244.0, instance=None, seam=None,
                harness="claude", state=None, conversation=CONV, **metadata) -> _DoorResult:
    """Drive ``hosted_api._capture_session_impl`` with the graph cap ARMED.

    ``record_tenant`` is the PROOF, and nothing else changes between the arms: an
    SDK with a bound record tenant and a durable journal is what
    ``record_holds_turns`` measures, and the same SDK without the tenant is a
    door that cannot claim its write truth-carried. Only the model is mocked so the real
    v2 extractor and its graph writes run when admitted.
    """
    import asyncio

    import tortoise.record_writer as record_writer
    from tortoise import hosted_api as ha
    from tortoise import metering
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TORTOISE_RECORD_DSN", getattr(seam, "dsn", "postgresql://unused/record"))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(metering, "get_graph_storage_reading",
                        lambda _org: _graph_row(used))
    seam = seam or _RecordSeam(_APPLIED)
    monkeypatch.setattr(record_writer, "write_live_record", seam)

    instance = instance or TortoiseSDK(
        db_path=str(tmp_path / f"{session_id}.db"),
        event_log_path=str(tmp_path / f"{session_id}-events.jsonl"))
    # Model the tenant's Session row, including partial outcome updates.
    # Entity collision checks have no pre-existing values in this fixture.
    def read(node_id, *, labels, graph_rows_empty):
        row = {}
        if "Session" in labels:
            for r in getattr(seam, "records", ()):
                if r["type"] == "SessionRecorded" and r["id"] == node_id:
                    row |= r
        return {":Session": row} if row else {}

    if not hasattr(seam, "dsn"):
        monkeypatch.setattr(instance, "_truth_store_value_rows", read)
    if record_tenant:
        # The journal (`event_log_path`) is armed for BOTH arms on purpose: the
        # tenant is the one fact that flips, so the refusal arm cannot pass for
        # "no journal" when the claim under test is "no proof".
        instance._bind_record_tenant(ORG, f"g-{session_id}")

    async def _sdk_for(_org, **_kwargs):
        return instance

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk_for)

    # ⛔ THE HANDOFF OBSERVER. The door hands its verdict to the shared writer
    # through ONE keyword (`cache_fold_denial=`) in a submission, so the test
    # records what the door PASSED and what the writer RETURNED without changing
    # either: the wrapped callee is the real one. This is the seam the fix IS —
    # deleting the keyword (or the reservation that feeds it) is reddened here
    # and nowhere else.
    real_write = sdk_mod._write_session_and_turns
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
           # The default reading is past the 1.5x hard stop (#13084).
           "max_graph_storage_mb": 77}
    body = ha.SessionRequest(conversation=conversation, session_id=session_id,
                             harness=harness, **metadata)
    slot = ha._reserve_capture_slot(ha._capture_session_key(org, session_id))

    # ⛔ THE VERDICT IS READ INSIDE THE DRIVE, and that is load-bearing:
    # ``asyncio.run`` runs the coroutine in a Task created with a COPY of the
    # caller's context, so a ContextVar the door sets (or leaks) is INVISIBLE to
    # the test afterwards — a post-`asyncio.run` read would pass on the very
    # pre-fix code this pins. Read it in the door's own context, right after the
    # capture, where a leaked verdict is still there to find.
    async def _drive():
        try:
            receipt = await ha._capture_session_impl(body, None, org, slot=slot, state=state)
            return receipt, cache_fold_denial()
        finally:
            if state and state.get("attempt"):
                async with asyncio.timeout(5):
                    while not state["attempt"].done():
                        await asyncio.sleep(0.01)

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
    from tortoise import hosted_api as ha
    saved = []

    async def observe(org_id, capability, *, surface):
        saved.append((org_id, capability))

    monkeypatch.setattr(ha, "_observe_workspace_use", observe)
    clear_cache_fold_denial()
    run = _drive_door(monkeypatch, tmp_path, session_id="s-door-served",
                      record_tenant=True)
    receipt = run.receipt

    assert saved == [(ORG, "session_save")]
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

    # 2. The graph has no Session for the record-only capture.
    assert _redactions_in_graph(run.sdk, "s-door-served") == "no-session", (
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


@pytest.mark.parametrize("refused", ["SessionRecorded", "TurnsRecorded"])
def test_17656_one_refused_carrier_keeps_the_graph_fallback(
        monkeypatch, tmp_path, refused, force_sparse_tfidf):
    accepted = _RecordSeam(_APPLIED)

    def write(record, **kwargs):
        return None if record["type"] == refused else accepted(record, **kwargs)

    run = _drive_door(monkeypatch, tmp_path, session_id="mixed",
                      record_tenant=True, seam=write)
    graph = run.sdk._get_proj().g
    rows = graph.ro_query(
        "MATCH (s:Session {id:'mixed'}) OPTIONAL MATCH (s)-[:CONTAINS]->(p:Point) "
        "RETURN s.turn_count, s.capture_ok, count(p)").result_set
    assert rows == [[2, False, 2 if refused == "TurnsRecorded" else 0]]
    if refused == "SessionRecorded":
        assert [t["content"] for t in accepted.turn_snapshots()] == [
            f"[{t['role']}] {t['content']}" for t in CONV]
    assert run.receipt["residency"] == "partial"
    assert run.receipt["extraction_mode"] == "deferred"
    assert graph.ro_query("MATCH (n) WHERE n:Event OR n:Source RETURN count(n)").result_set == [[0]]


def test_17656_denied_capture_defers_provenance_and_v2_until_retry(
        monkeypatch, tmp_path, force_sparse_tfidf):
    from tortoise import hosted_api as ha

    sid = "s-hard-stop"
    calls = []
    extract = sdk_mod.TortoiseSDK._extract_session_v2

    def observed(sdk, conversation, session_id, *args, **kwargs):
        calls.append(session_id)
        return extract(sdk, conversation, session_id, *args, **kwargs)

    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", observed)
    seam = _RecordSeam(_APPLIED)
    denied = _drive_door(monkeypatch, tmp_path, session_id=sid,
                         record_tenant=True, seam=seam)
    graph = denied.sdk._get_proj().g

    def counts():
        return [graph.ro_query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
                for label in ("Point", "Event", "Source")]

    assert _redactions_in_graph(denied.sdk, sid) == "no-session"
    assert calls == []
    assert counts() == [0, 0, 0]
    assert graph.ro_query("MATCH (n:Object) RETURN count(n)").result_set == [[0]]
    assert denied.receipt["extracted"] == 0
    assert denied.receipt["extraction_mode"] == "deferred"
    assert ha._capture_incomplete_receipt(denied.receipt) is not None
    assert "graph_storage" in " ".join(denied.receipt["warnings"])
    assert denied.leftover is None

    def outcomes():
        return [(r["capture_ok"], r["capture_extractor"]) for r in seam.records
                if r["type"] == "SessionRecorded" and "capture_ok" in r]

    assert outcomes() == [(False, "deferred")]
    assert any(r["type"] == "SessionRecorded" and r.get("id") == sid
               and r.get("turn_count") == 2 and r.get("capture_ok") is False
               for r in seam.records)
    # A restored Session without a terminal outcome is a legacy success
    # to the retry probe. Exercise that probe with the actual journal fold.
    for record in seam.records:
        if record["type"] == "SessionRecorded":
            denied.sdk._get_proj()._fold_session_recorded(record)
    retry = _drive_door(monkeypatch, tmp_path, session_id=sid,
                        record_tenant=True, used=1, instance=denied.sdk, seam=seam)
    assert calls == [sid]
    assert retry.receipt["extracted"] > 0
    assert all(counts())
    assert graph.ro_query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)").result_set == [[1]]
    assert outcomes()[-1] == (True, "v2")
    replay = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                         instance=denied.sdk, seam=seam)
    assert replay.receipt["extraction_mode"] == "replayed"
    assert replay.receipt["capture_diagnostics"] == retry.receipt["capture_diagnostics"]
    assert calls == [sid]


@pytest.mark.parametrize("case", ["v2", "m2", "carrier-refused"])
def test_17656_store_only_denied_retry_mints_provenance(
        monkeypatch, tmp_path, force_sparse_tfidf, case):
    """A store-only capture denied at the hard stop writes no provenance; its
    admitted retry must still mint the session Event and Source, and a later
    replay must not mint a second one."""
    from tortoise import hosted_api as ha

    if case == "m2":
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    sid = f"s-store-deferred-{case}"
    monkeypatch.setattr(ha, "_llm_provider_available", lambda: False)
    seam = None
    if case == "carrier-refused":
        class _RefuseSessionSeam(_RecordSeam):
            def __call__(self, record, **kwargs):
                if record.get("type") == "SessionRecorded":
                    return None
                self.records.append(record)
                return self.outcome
        seam = _RefuseSessionSeam(_APPLIED)
    denied = _drive_door(monkeypatch, tmp_path, session_id=sid,
                         record_tenant=True, seam=seam)
    graph = denied.sdk._get_proj().g

    def count(label):
        return graph.ro_query(f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]

    assert denied.receipt["extraction_mode"] == "no-provider"
    assert [count(label) for label in ("Event", "Source")] == [0, 0]

    retry = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                        used=1, instance=denied.sdk, seam=denied.seam)
    assert retry.receipt["extraction_mode"] == "no-provider"
    assert graph.ro_query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set == [[1]]
    assert count("Source") == 1

    _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                used=1, instance=denied.sdk, seam=denied.seam)
    assert graph.ro_query(
        "MATCH (e:Event {eventKind:'sessionCaptured'}) RETURN count(e)"
    ).result_set == [[1]]


def test_17656_deferred_m2_has_not_yet_attempted_extraction(
        monkeypatch, tmp_path, force_sparse_tfidf):
    from tortoise.session_projection import session_extraction_status

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    sid = "s-m2"
    denied = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True)
    for record in denied.seam.records:
        if record["type"] == "SessionRecorded":
            denied.sdk._get_proj()._fold_session_recorded(record)
    row = denied.sdk._get_proj().g.ro_query(
        "MATCH (s:Session {id:'s-m2'}) RETURN s.capture_ok, s.capture_extractor").result_set[0]
    assert session_extraction_status(*row)["status"] == "stored"

    calls = []

    def partial(*args, **kwargs):
        calls.append(sid)
        return [], {"mode": "m2", "errors": ["partial extraction"]}

    monkeypatch.setattr(denied.sdk, "_extract_session_llm", partial)
    for _ in range(2):
        _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                    used=1, instance=denied.sdk, seam=denied.seam)
    assert calls == [sid]


def test_17656_retry_before_fold_preserves_first_writer_and_m2_attempt(
        monkeypatch, tmp_path, force_sparse_tfidf):
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    sid = "s-before-fold"
    denied = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True)
    opening = next(r for r in denied.seam.records if r["type"] == "SessionRecorded")
    calls = []

    def partial(*args, **kwargs):
        calls.append(sid)
        raise RuntimeError("partial M2")

    monkeypatch.setattr(denied.sdk, "_extract_session_llm", partial)

    def retry():
        return _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                           used=1, instance=denied.sdk, seam=denied.seam, harness="codex")

    with pytest.raises(RuntimeError, match="partial M2"):
        retry()
    proj = denied.sdk._get_proj()
    row = proj.g.ro_query(
        "MATCH (s:Session {id:'s-before-fold'}) RETURN s.harness, s.created_at").result_set
    assert row == [["claude", opening["created_at"]]]
    for record in denied.seam.records:
        if record["type"] == "SessionRecorded":
            proj._fold_session_recorded(record)
    assert retry().receipt["extraction_mode"] == "replayed"
    assert calls == [sid]


@pytest.mark.parametrize("recovery", ["record", "journal"])
def test_17656_refused_attempt_marker_keeps_m2_deferred(
        monkeypatch, tmp_path, force_sparse_tfidf, recovery):
    import json

    from tortoise import hosted_api as ha

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    sid = "s-marker"
    denied = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True)
    calls = []

    def refuse_marker(record, **kwargs):
        if record.get("capture_extractor") == "m2":
            return None
        return denied.seam(record, **kwargs)

    def extract(*args, **kwargs):
        calls.append(sid)
        return [], {"mode": "m2", "errors": []}

    def restore():
        records = denied.seam.records
        if recovery == "journal":
            records = [json.loads(line) for line in
                       (tmp_path / f"{sid}-events.jsonl").read_text().splitlines()]
        for record in records:
            if record["type"] == "SessionRecorded":
                denied.sdk._get_proj()._fold_session_recorded(record)

    monkeypatch.setattr(denied.sdk, "_extract_session_llm", extract)
    restore()
    with pytest.raises(ha.HTTPException) as refusal:
        _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                    used=1, instance=denied.sdk, seam=refuse_marker)
    assert refusal.value.status_code == 503
    assert calls == []
    assert denied.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_extractor").result_set == [["deferred"]]
    restore()
    assert denied.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_extractor").result_set == [["deferred"]]
    _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                used=1, instance=denied.sdk, seam=denied.seam)
    assert calls == [sid]


@pytest.fixture
def r2_capture(monkeypatch, tmp_path, force_sparse_tfidf):
    """Exercise the same refusals against an embedded or disposable PG record."""
    import os
    import uuid

    from tortoise import record_writer

    sid = f"r2-{uuid.uuid4().hex}"
    seam = _RecordSeam(_APPLIED)
    write = seam
    if os.environ.get("TEST_RECORD_DB_URI"):
        from contextlib import closing

        from tests.test_9078_record_written_by_production_path import (
            _app_role_dsn,
            _ensure_record_schema,
            _record_db,
            _record_replay_db,
            _seed_tenant,
        )
        from tests.test_12894_record_cursor_live import _seed_and_arm

        with closing(_record_db()) as conn:
            _ensure_record_schema(conn)
            _seed_tenant(conn, (ORG, f"g-{sid}"))
        with closing(_record_replay_db()) as app:
            _seed_and_arm(app, ORG, f"g-{sid}", 0)
        monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "1")
        seam.dsn = _app_role_dsn(os.environ["TEST_RECORD_DB_URI"])
        write = record_writer.write_live_record

    refused = []
    calls = []

    def controlled(record, **kwargs):
        if controlled.refuse_turns and record["type"] in ("TurnsRecorded", "PointAdded"):
            return None
        if record["type"] == "SessionRecorded" and controlled.reject(record):
            refused.append(record)
            return None
        result = write(record, **kwargs)
        return None if controlled.lose_reply(record) else result

    controlled.lose_reply = lambda r: False
    controlled.reject = lambda r: False
    controlled.refuse_turns = False
    controlled.records = seam.records
    if hasattr(seam, "dsn"):
        controlled.dsn = seam.dsn

    def extract(*args, **kwargs):
        calls.append(sid)
        return [], {"mode": "m2", "errors": [],
                    "stats": {"step_witness": {"search": {"hits": 3}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_llm", extract)

    instance = sdk_mod.TortoiseSDK(
        db_path=str(tmp_path / "live.db"), event_log_path=str(tmp_path / "events.jsonl"))

    def drive(*, denied=False, recover=False, harness="claude", state=None, **kwargs):
        if recover:
            instance._get_proj()._fold_session_deleted({"id": sid}, remove_source=False)
            assert _redactions_in_graph(instance, sid) == "no-session"
        return _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                           instance=instance,
                           used=244 if denied else 1, harness=harness, seam=controlled,
                           state=state, **kwargs)

    drive.sdk = instance
    return drive, controlled, refused, calls


@pytest.mark.parametrize("boundary", ["reject", "cancel"])
def test_17656_r2_unstarted_m2(r2_capture, monkeypatch, boundary):
    import asyncio
    from concurrent.futures import Future

    from tortoise import hosted_api as ha

    drive, _, _, calls = r2_capture
    drive(denied=True)
    submit = ha._submit_off_loop

    def interrupt(executor, fn, *args, **kwargs):
        if executor is ha._CAPTURE_EXECUTOR:
            if boundary == "reject":
                raise RuntimeError("submission refused")
            queued = Future()
            queued.cancel()
            return queued
        return submit(executor, fn, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(ha, "_submit_off_loop", interrupt)
        with pytest.raises(RuntimeError if boundary == "reject" else asyncio.CancelledError):
            drive(state={})
    assert not calls
    retry = drive()
    assert calls == [retry.receipt["session_id"]]
    assert retry.receipt["extraction_mode"] == "llm"


def test_17656_r2_failed_start_fold(r2_capture, monkeypatch):
    drive, _, _, calls = r2_capture
    first = drive(denied=True)
    graph = first.sdk._get_proj().g
    query = type(graph).query

    def fail_start(*args, **kwargs):
        params = kwargs.get("params") or {}
        if params.get("v_capture_extractor", params.get("extractor")) == "m2":
            raise RuntimeError("start fold refused")
        return query(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(type(graph), "query", fail_start)
        with pytest.raises(RuntimeError, match="start fold refused"):
            drive()
    assert not calls
    retry = drive(recover=True)
    assert calls == [retry.receipt["session_id"]]


def test_17656_r2_refused_opening(r2_capture):
    drive, control, refused, calls = r2_capture
    control.reject = lambda r: not refused and "turn_count" in r
    first = drive(denied=True)
    assert first.receipt["residency"] == "partial"
    assert len(refused) == 1
    retry = drive(recover=True, harness="codex")
    assert calls == [retry.receipt["session_id"]]
    assert retry.receipt["provenance"]["source_harness"] == "claude"
    assert retry.written["session_record"]["created_at"] == refused[0]["created_at"]


def _counter_only_session(r2_capture):
    drive, control, _, _ = r2_capture
    control.reject = lambda r: "turn_count" in r
    first = drive(denied=True)
    sid = first.receipt["session_id"]
    # Simulate the incomplete row left by a pre-fix writer.
    control.reject = lambda r: False
    first.sdk._emit_event("SessionRecorded", id=sid, capture_redactions=0)
    row = first.sdk._truth_store_value_rows(sid, labels=("Session",), graph_rows_empty=True)
    assert "capture_redactions" in row[":Session"] and "created_at" not in row[":Session"]
    return first, row[":Session"]


def test_17656_r2_redactions_alone_do_not_prove_completion(r2_capture):
    drive, _, _, calls = r2_capture
    first, _ = _counter_only_session(r2_capture)
    drive(recover=True)
    assert calls == [first.receipt["session_id"]]


def test_17656_r2_refused_terminal(r2_capture):
    drive, control, refused, calls = r2_capture
    drive(denied=True)
    control.reject = lambda r: r.get("capture_ok") is True
    completed = drive()
    assert refused and completed.receipt["extraction_mode"] == "llm"
    control.reject = lambda r: False
    replay = drive(recover=True)
    assert calls == [replay.receipt["session_id"]]
    assert replay.receipt["extraction_mode"] == "replayed"
    row = replay.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_ok, s.capture_extractor").result_set
    assert row == [[True, "m2"]]
    assert replay.receipt["capture_diagnostics"] == completed.receipt["capture_diagnostics"]
    current = replay.sdk._truth_store_value_rows(
        calls[0], labels=("Session",), graph_rows_empty=True)[":Session"]
    assert current["capture_ok"] is True
    assert current["capture_diagnostics"] == refused[0]["capture_diagnostics"]


def test_17656_r2_refused_terminal_with_stale_fold(r2_capture):
    drive, control, _, calls = r2_capture
    drive(denied=True)
    control.reject = lambda r: r.get("capture_ok") is True
    completed = drive()
    sid = completed.receipt["session_id"]
    proj = completed.sdk._get_proj()
    snapshot = completed.sdk._truth_store_value_rows(
        sid, labels=("Session",), graph_rows_empty=True)[":Session"]
    proj._fold_session_deleted({"id": sid}, remove_source=False)
    proj._fold_session_recorded(snapshot)
    control.reject = lambda r: False
    # A denied replay can repair the record, but cannot refresh the graph.
    assert drive(denied=True).receipt["extraction_mode"] == "replayed"
    replay = drive()
    assert calls == [sid]
    assert replay.receipt["capture_diagnostics"] == completed.receipt["capture_diagnostics"]
    assert proj.g.ro_query("MATCH (s:Session) RETURN s.capture_ok").result_set == [[True]]


def test_17656_r2_resident_replay(r2_capture):
    drive, _, _, calls = r2_capture
    drive()
    replay = drive(denied=True)
    assert replay.receipt["extraction_mode"] == "replayed"
    assert calls == [replay.receipt["session_id"]]
    assert replay.receipt["residency"] == "partial"


@pytest.mark.parametrize("denied", [False, True], ids=["admitted", "denied"])
@pytest.mark.parametrize("prior", ["none", "disabled"])
def test_17656_m2_replay_discloses_store_only_reason(r2_capture, monkeypatch, prior, denied):
    from tortoise import hosted_api as ha

    drive, _, _, calls = r2_capture
    with monkeypatch.context() as mp:
        if prior == "none":
            mp.setattr(ha, "_llm_provider_available", lambda: False)
        else:
            mp.setattr(ha, "_capture_extract_enabled", lambda org, state: False)
        stored = drive()
    assert _stored_session(stored)["capture_extractor"] == prior

    replay = drive(denied=denied).receipt
    assert (replay["status"], replay["extraction_mode"], calls) == ("ok", "replayed", [])
    assert replay.get("cache_fold_denied", False) is denied
    refusals = {
        "none": ha._CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
        "disabled": ha._CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
    }
    assert [w for w in replay["warnings"] if w in refusals.values()] == [refusals[prior]]


def _stored_session(result):
    return result.sdk._truth_store_value_rows(
        result.receipt["session_id"], labels=("Session",), graph_rows_empty=True)[":Session"]


def test_17656_r3_stale_deferral_cannot_repeat_m2(r2_capture, monkeypatch):
    drive, _, _, calls = r2_capture
    first = drive(denied=True)
    sid = first.receipt["session_id"]
    stale = _stored_session(first)
    assert stale["capture_extractor"] == "deferred"

    def partial(*args, **kwargs):
        calls.append(sid)
        return [], {"mode": "m2", "errors": ["partial extraction"]}

    monkeypatch.setattr(first.sdk, "_extract_session_llm", partial)
    drive()
    record = _stored_session(first)
    assert (record["capture_ok"], record["capture_extractor"]) == (False, "m2")
    proj = first.sdk._get_proj()
    proj._fold_session_recorded(stale)
    replay = drive()
    assert calls == [sid]
    assert replay.receipt["extraction_mode"] == "replayed"
    assert proj.g.ro_query("MATCH (s:Session) RETURN s.capture_extractor").result_set == [["m2"]]


@pytest.mark.parametrize("fault", ["lost_ack", "refused_correction", "graph_only"])
def test_17656_r3_unstarted_m2_remains_retryable(r2_capture, monkeypatch, fault):
    drive, control, _, calls = r2_capture
    if fault == "graph_only":
        control.reject = lambda r: "turn_count" in r
    first = drive(denied=True)
    control.reject = lambda r: False
    graph = first.sdk._get_proj().g
    query = type(graph).query

    def fail_start(*args, **kwargs):
        params = kwargs.get("params") or {}
        if params.get("v_capture_extractor") == "m2":
            if fault != "refused_correction":
                query(*args, **kwargs)
            raise ConnectionError("start acknowledgement unavailable")
        return query(*args, **kwargs)

    if fault == "refused_correction":
        control.reject = lambda r: r.get("capture_extractor") == "deferred"
    with monkeypatch.context() as mp:
        mp.setattr(type(graph), "query", fail_start)
        with pytest.raises(ConnectionError, match="start acknowledgement"):
            drive()
    assert calls == []
    if fault != "refused_correction":
        assert graph.ro_query("MATCH (s:Session) RETURN s.capture_extractor").result_set == [["m2"]]
    control.reject = lambda r: False
    before_retry = _stored_session(first)
    retry = drive(recover=fault == "refused_correction")
    assert calls == [first.receipt["session_id"]]
    assert before_retry["capture_extractor"] == "deferred"
    assert retry.receipt["extraction_mode"] == "llm"


def test_17656_r3_folded_counter_is_incomplete(r2_capture):
    drive, _, _, calls = r2_capture
    first, record = _counter_only_session(r2_capture)
    sid = first.receipt["session_id"]
    proj = first.sdk._get_proj()
    proj._fold_session_deleted({"id": sid}, remove_source=False)
    proj._fold_session_recorded(record)
    assert _redactions_in_graph(first.sdk, sid) == 0
    drive()
    assert calls == [sid]


def test_17656_r3_graph_only_requires_confirmed_deferral(r2_capture):
    from tortoise import hosted_api as ha

    drive, control, _, calls = r2_capture
    control.reject = lambda r: "turn_count" in r
    first = drive(denied=True)
    with pytest.raises(ha.HTTPException) as refusal:
        drive()
    assert refusal.value.status_code == 503
    assert not calls
    graph = first.sdk._get_proj().g
    assert graph.ro_query("MATCH (s:Session) RETURN s.capture_extractor").result_set == [["deferred"]]
    control.reject = lambda r: False
    drive()
    assert calls == [first.receipt["session_id"]]


def test_17656_r3_legacy_session_still_replays(r2_capture):
    drive, _, _, calls = r2_capture
    first, record = _counter_only_session(r2_capture)
    proj = first.sdk._get_proj()
    proj._fold_session_deleted({"id": record["id"]}, remove_source=False)
    proj._fold_session_recorded({**record, "turn_count": 2, "created_at": "2024-01-01"})
    assert drive().receipt["extraction_mode"] == "replayed"
    assert calls == []


def test_17656_r3_refused_terminal_graph_preserves_success(r2_capture, monkeypatch):
    drive, _, _, calls = r2_capture
    first = drive(denied=True)
    graph = first.sdk._get_proj().g
    query = type(graph).query
    refused = []

    def fail_terminal(*args, **kwargs):
        if (kwargs.get("params") or {}).get("ok") is True:
            refused.append(kwargs["params"]["sid"])
            raise ConnectionError("terminal graph write refused")
        return query(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(type(graph), "query", fail_terminal)
        completed = drive()
    assert refused == [first.receipt["session_id"]]
    assert completed.receipt["warnings"]
    record = _stored_session(completed)
    assert (record["capture_ok"], record["capture_extractor"]) == (True, "m2")
    replay = drive(recover=True)
    assert calls == [first.receipt["session_id"]]
    assert replay.receipt["capture_diagnostics"] == completed.receipt["capture_diagnostics"]
    assert graph.ro_query("MATCH (s:Session) RETURN s.capture_ok").result_set == [[True]]


@pytest.mark.parametrize("commit,recover,refuse", [
    (True, False, False), (True, True, False), (False, True, False),
    (True, False, True), (True, True, True),
])
def test_17656_r4_start_commit_ack(r2_capture, monkeypatch, commit, recover, refuse):
    from dataclasses import replace
    from unittest.mock import Mock

    from tortoise import hosted_api as ha
    from tortoise import record_writer

    drive, control, _, calls = r2_capture
    if not hasattr(control, "dsn"):
        pytest.skip("requires TEST_RECORD_DB_URI and an active record allocator")
    first = drive(denied=True)
    control.reject = lambda r: refuse and r.get("capture_extractor") == "deferred"
    write = record_writer._write_records_with_retry
    faults = []

    def lose_reply(record, **kwargs):
        result = write(record, **kwargs)
        if record.get("capture_extractor") != "m2" or record.get("capture_ok") is not False:
            return result

        def fail_commit():
            if commit:
                result.connection.commit()
            faults.append((kwargs["allocate"], kwargs["lost"]))
            raise ConnectionError("lost start commit acknowledgement")

        connection = Mock(wraps=result.connection)
        connection.commit.side_effect = fail_commit
        return replace(result, connection=connection)

    with monkeypatch.context() as mp:
        mp.setattr(record_writer, "_write_records_with_retry", lose_reply)
        with pytest.raises(ha.HTTPException) as failure:
            drive()
    assert failure.value.status_code == 503
    assert faults == [(True, True)] and not calls
    before = _stored_session(first)
    control.reject = lambda r: False
    retry = drive(recover=recover)
    assert calls == [first.receipt["session_id"]]
    if refuse:
        assert before["capture_start_pending"]
    else:
        assert before["capture_extractor"] == "deferred"
    assert not _stored_session(first).get("capture_start_pending")
    assert retry.receipt["extraction_mode"] == "llm"


@pytest.mark.parametrize("initial", [
    "folded", "completed", "refused_growth", "shrink", "admitted_retry", "refused_shrink",
    "folded_transcript", "completed_transcript", "admitted_transcript", "shrink_transcript",
    "denied_unreadable", "shrink_unreadable", "evicted_unreadable",
])
def test_17656_r4_meter_only_growth(r2_capture, monkeypatch, initial):
    from tortoise import hosted_api as ha
    from tortoise.record_read import PriorTurn, Turn, TurnAnswer

    drive, control, _, _ = r2_capture
    writes, abuse = [], []

    if not hasattr(control, "dsn"):
        # The in-memory record has no SQL turn reader. Its last full window
        # is the set of prior rows the live writer would see.
        def prior_turns(sdk, sid, ids):
            for entry in reversed(control.records):
                if entry["type"] == "TurnsRecorded":
                    return {t["id"]: PriorTurn(content=t["content"])
                            for t in entry["turns"] if t["id"] in ids}
            return {}

        monkeypatch.setattr(sdk_mod, "_record_prior_vectors", prior_turns)

        def prior_answer(sdk, sid):
            for entry in reversed(control.records):
                if entry["type"] == "TurnsRecorded":
                    turns = tuple(Turn(t["id"], i, t["content"])
                                  for i, t in enumerate(entry["turns"]))
                    return TurnAnswer(True, turns), False
            return None, False

        monkeypatch.setattr(sdk_mod.TortoiseSDK, "_record_turn_answer", prior_answer)

    async def meter(org):
        writes.append(org["org_id"])

    async def charge(request, org, count):
        abuse.append(count)

    monkeypatch.setattr(ha, "_async_record_write_op", meter)
    monkeypatch.setattr(ha, "_abuse_record_points", charge)
    grown = [*CONV, {"role": "user", "content": "one more turn"}]
    shrink = initial in ("shrink", "refused_shrink", "shrink_transcript", "shrink_unreadable")
    folded = initial.startswith("folded")
    first = drive(denied=folded, conversation=grown if shrink else CONV)
    if folded:
        first.sdk._get_proj()._fold_session_recorded(_stored_session(first))
    if shrink:
        control.reject = lambda r: initial != "shrink" and "turn_count" in r
        drive(denied=True)
    refuse_growth = initial in (
        "refused_growth", "admitted_retry", "admitted_transcript", "denied_unreadable")
    control.reject = lambda r: refuse_growth and "turn_count" in r

    def fail_turn_reads(mp):
        mp.setattr(sdk_mod, "_record_prior_vectors", lambda *args: None)
        mp.setattr(sdk_mod, "_record_turn_residue", lambda *args: None)
        if initial.endswith("_unreadable"):
            mp.setattr(first.sdk, "_record_turn_answer", lambda *args: (None, True))

    # Fault the read on the request being measured. For a shrink that is
    # the regrowth request. For growth it is the unchanged replay.
    with monkeypatch.context() as mp:
        if shrink and initial.endswith(("_transcript", "_unreadable")):
            fail_turn_reads(mp)
        drive(denied=True, conversation=grown)
    control.reject = lambda r: False
    if not shrink and initial.endswith(("_transcript", "_unreadable")):
        fail_turn_reads(monkeypatch)
    drive(denied=not initial.startswith("admitted"), recover=initial == "evicted_unreadable",
          conversation=grown)
    assert (len(writes), abuse) == (2, [3 if shrink else 2, 3])


@pytest.mark.parametrize("prior", ["deferred", "completed", "unknown"])
def test_17656_r4_session_read_failure(r2_capture, monkeypatch, prior):
    from tortoise import hosted_api as ha
    from tortoise import record_serve

    drive, control, _, calls = r2_capture
    if not hasattr(control, "dsn"):
        pytest.skip("requires TEST_RECORD_DB_URI for the Session reader")
    first = drive(denied=prior == "deferred")
    if prior == "unknown":
        first.sdk._get_proj().g.query(
            "MATCH (s:Session) SET s.capture_ok=NULL, s.capture_extractor=NULL")
    read = record_serve.read_node
    faults = []

    def fail_session(conn, **kwargs):
        if kwargs["label"] == "Session":
            faults.append(kwargs["key"])
            raise ConnectionError("Session read unavailable")
        return read(conn, **kwargs)

    monkeypatch.setattr(record_serve, "read_node", fail_session)
    if prior == "unknown":
        with pytest.raises(ha.HTTPException) as failure:
            drive(denied=True)
        assert failure.value.status_code == 503
        assert calls == [first.receipt["session_id"]]
    elif prior == "deferred":
        with pytest.raises(ConnectionError, match="Session read unavailable"):
            drive()
        assert not calls
    else:
        assert drive(denied=True).receipt["extraction_mode"] == "replayed"
        assert calls == [first.receipt["session_id"]]
    assert faults == [first.receipt["session_id"]]


@pytest.mark.parametrize("initial", ["folded", "graph_only", "record_only"])
def test_17656_r4_first_writer_survives_recovery(r2_capture, initial):
    drive, control, _, calls = r2_capture
    control.reject = lambda r: initial == "graph_only" and "turn_count" in r
    original = dict(machine_id="machine-one", capture_lane="hook", model="model-one")
    first = drive(denied=True, **({"harness": None} if initial == "record_only" else original))
    control.reject = lambda r: False
    proj = first.sdk._get_proj()
    if initial != "graph_only":
        proj._fold_session_recorded(_stored_session(first))
    if initial == "record_only":
        drive(denied=True, **original)
    expected = ["machine-one", "hook", "model-one", first.written["session_record"]["created_at"]]
    replacement = dict(machine_id="machine-two", capture_lane="store_sync", model="model-two",
                       harness="codex")
    assert drive(**replacement).receipt["provenance"]["source_harness"] == "claude"
    stored = _stored_session(first)
    assert proj.g.ro_query(
        "MATCH (s:Session) RETURN s.machine_id, s.capture_lane, s.model, s.created_at"
    ).result_set == [expected]
    drive(recover=True, **replacement)
    assert calls == [first.receipt["session_id"]]
    assert [stored[k] for k in ("machine_id", "capture_lane", "model", "created_at")] == expected
    assert proj.g.ro_query(
        "MATCH (s:Session) RETURN s.machine_id, s.capture_lane, s.model, s.created_at"
    ).result_set == [expected]


@pytest.mark.parametrize("refuse", ["record", "graph"])
def test_17656_r4_keep_latest_v2_diagnostics(r2_capture, monkeypatch, refuse):
    drive, control, _, calls = r2_capture
    hits = iter((3, 7))

    def partial(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": next(hits)}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", partial)
    first = drive()
    assert first.receipt["capture_diagnostics"]["search"]["hits"] == 3
    control.reject = lambda r: refuse == "record" and "capture_diagnostics" in r
    graph = first.sdk._get_proj().g
    query = type(graph).query

    def fail_terminal(*args, **kwargs):
        if (kwargs.get("params") or {}).get("ok") is False:
            raise ConnectionError("terminal graph write refused")
        return query(*args, **kwargs)

    with monkeypatch.context() as mp:
        if refuse == "graph":
            mp.setattr(type(graph), "query", fail_terminal)
        assert drive().receipt["capture_diagnostics"]["search"]["hits"] == 7
    control.reject = lambda r: False
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    for recover in (False, True):
        diag = drive(recover=recover).receipt["capture_diagnostics"]
        assert diag["search"]["hits"] == 7
        assert "_capture_revision" not in diag
    assert not calls


@pytest.mark.parametrize("denied,fallback", [
    (True, "none"), (False, "none"), (True, "turns"), (False, "harness"),
])
def test_17656_r4_failed_m2_replay_diagnostics(r2_capture, monkeypatch, denied, fallback):
    from tortoise import hosted_api as ha

    drive, control, _, calls = r2_capture
    control.refuse_turns = fallback == "turns"
    if control.refuse_turns and not hasattr(control, "dsn"):
        monkeypatch.setattr(sdk_mod, "_record_prior_vectors", lambda *args: {})
    first = drive(denied=True, harness=None)
    graph = first.sdk._get_proj().g
    query = type(graph).query

    def partial(*args, **kwargs):
        calls.append(first.receipt["session_id"])
        return [], {"mode": "m2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    def fail_terminal(*args, **kwargs):
        if (kwargs.get("params") or {}).get("ok") is False:
            raise ConnectionError("terminal graph write refused")
        return query(*args, **kwargs)

    monkeypatch.setattr(first.sdk, "_extract_session_llm", partial)
    control.reject = lambda r: fallback == "harness" and "turn_count" in r
    with monkeypatch.context() as mp:
        mp.setattr(type(graph), "query", fail_terminal)
        failed = drive(harness="claude")
    control.reject = lambda r: False
    assert failed.receipt["capture_diagnostics"]["search"]["hits"] == 7
    assert _stored_session(first)["capture_diagnostics"]
    if fallback == "turns":
        assert graph.ro_query(
            "MATCH (:Session)-[:CONTAINS]->(t:Point) RETURN count(t)"
        ).result_set == [[len(CONV)]]
    charges = []

    async def meter(org):
        charges.append(org["org_id"])

    monkeypatch.setattr(ha, "_async_record_write_op", meter)
    replay = drive(denied=denied, harness="codex")
    assert calls == [first.receipt["session_id"]]
    assert replay.receipt["capture_diagnostics"] == failed.receipt["capture_diagnostics"]
    assert replay.receipt["provenance"]["source_harness"] == "claude"
    assert _stored_session(first)["harness"] == "claude"
    assert not charges


@pytest.mark.parametrize("all_readers_down", [False, True])
@pytest.mark.parametrize("scenario", ["denied", "admitted", "refused_shrink"])
def test_17656_r5_meter_durable_turns(r2_capture, monkeypatch, scenario, all_readers_down):
    from unittest.mock import Mock

    from tortoise import hosted_api as ha
    from tortoise import record_read

    drive, control, _, _ = r2_capture
    if not hasattr(control, "dsn"):
        pytest.skip("requires the durable PostgreSQL turn rows")
    writes, abuse = [], []

    async def meter(org):
        writes.append(org["org_id"])

    async def charge(request, org, count):
        abuse.append(count)

    monkeypatch.setattr(ha, "_async_record_write_op", meter)
    monkeypatch.setattr(ha, "_abuse_record_points", charge)
    grown = [*CONV, {"role": "user", "content": "one more turn"}]
    shrink = scenario == "refused_shrink"
    drive(conversation=grown if shrink else CONV)
    control.reject = lambda r: shrink and "turn_count" in r
    drive(denied=True, conversation=CONV if shrink else grown)
    control.reject = lambda r: False
    readers = ["turn_prior_vectors", "session_turns"]
    if all_readers_down:
        readers.append("turn_keys_at_or_above")
    for name in readers:
        monkeypatch.setattr(record_read, name, Mock(side_effect=ConnectionError(name)))
    for _ in range(2):
        drive(denied=scenario != "admitted", conversation=grown)
    assert record_read.turn_prior_vectors.called
    if all_readers_down:
        assert record_read.turn_keys_at_or_above.called and record_read.session_turns.called
    assert (len(writes), abuse) == (2, [3 if shrink else 2, 3])


@pytest.mark.parametrize("missing", ["record", "graph"])
def test_17656_r5_unreadable_attribution(r2_capture, monkeypatch, missing):
    from tortoise import hosted_api as ha

    drive, control, _, _ = r2_capture
    if not hasattr(control, "dsn"):
        pytest.skip("requires the PostgreSQL Session reader")
    original = dict(machine_id="machine-one", capture_lane="hook", model="model-one")
    if missing == "record":
        first = drive(harness=None)
        drive(denied=True, **original)
    else:
        control.reject = lambda r: "turn_count" in r
        first = drive(denied=True, **original)
        control.reject = lambda r: False
    graph = first.sdk._get_proj().g
    query = type(graph).query
    read = first.sdk._truth_store_value_rows

    def fail_record(*args, **kwargs):
        if kwargs.get("labels") == ("Session",):
            raise ConnectionError("missing prior Session")
        return read(*args, **kwargs)

    def fail_graph(*args, **kwargs):
        if "collect(t.id)" in args[1]:
            raise ConnectionError("missing prior attribution")
        return query(*args, **kwargs)

    replacement = dict(machine_id="machine-two", capture_lane="store_sync", model="model-two",
                       harness="codex")
    with monkeypatch.context() as mp:
        if missing == "record":
            mp.setattr(first.sdk, "_truth_store_value_rows", fail_record)
        else:
            mp.setattr(type(graph), "query", fail_graph)
        with pytest.raises(ha.HTTPException) as error:
            drive(denied=missing == "record", **replacement)
    assert error.value.status_code == 503
    drive(**replacement)
    drive(recover=True, **replacement)
    assert graph.ro_query(
        "MATCH (s:Session) RETURN s.harness, s.machine_id, s.capture_lane, s.model"
    ).result_set == [["claude", "machine-one", "hook", "model-one"]]


@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize("outage", ["resident", "evicted", "transient", None])
def test_17656_r5_m2_confirmation(r2_capture, monkeypatch, commit, outage):
    from tortoise import hosted_api as ha

    drive, control, _, calls = r2_capture
    if not hasattr(control, "dsn"):
        pytest.skip("requires a live record allocator")
    first = drive(denied=True)
    confirmations = []

    def confirm(record):
        if record.get("capture_start_pending") is False and "capture_extractor" not in record:
            confirmations.append(record["id"])
            return True
        return False

    if commit:
        control.lose_reply = confirm
    else:
        control.reject = confirm
    if outage:
        from tortoise import record_serve

        read = record_serve.read_node
        reject = control.reject
        faults = []

        def unavailable(*args, **kwargs):
            if confirmations and kwargs["label"] == "Session" and (outage != "transient" or not faults):
                faults.append(True)
                raise ConnectionError("confirmation read-back unavailable")
            return read(*args, **kwargs)

        def partial(*args, **kwargs):
            calls.append(first.receipt["session_id"])
            return [], {"mode": "m2", "errors": ["partial extraction"]}

        control.reject = lambda r: reject(r) or bool(confirmations)
        with monkeypatch.context() as mp:
            mp.setattr(record_serve, "read_node", unavailable)
            mp.setattr(first.sdk, "_extract_session_llm", partial)
            if commit and outage == "transient":
                drive()
                assert calls == [first.receipt["session_id"]]
            else:
                with pytest.raises(ha.HTTPException) as error:
                    drive()
                assert error.value.status_code == 503
                assert not calls
        assert faults
    elif commit:
        drive()
    else:
        with pytest.raises(ha.HTTPException) as error:
            drive()
        assert error.value.status_code == 503
        assert not calls
    assert confirmations == [first.receipt["session_id"]]
    control.reject = control.lose_reply = lambda r: False
    drive(recover=outage != "resident")
    assert calls == [first.receipt["session_id"]]
    drive(recover=True)
    assert calls == [first.receipt["session_id"]]
    assert not list(first.sdk._get_event_log().path.parent.glob(".unstarted-m2-*"))


def test_17656_r5_unconfirmed_m2_then_partial_v2(r2_capture, monkeypatch):
    from tortoise import hosted_api as ha

    drive, control, _, calls = r2_capture
    first = drive(denied=True)
    control.lose_reply = lambda r: r.get("capture_extractor") == "m2"
    control.reject = lambda r: r.get("capture_extractor") == "deferred"
    with pytest.raises(ha.HTTPException) as failure:
        drive()
    assert failure.value.status_code == 503 and not calls
    control.lose_reply = control.reject = lambda r: False

    def partial(*args, **kwargs):
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(first.sdk, "_extract_session_v2", partial)
    assert drive(recover=True).receipt["capture_diagnostics"]["search"]["hits"] == 7
    stored = _stored_session(first)
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    assert drive(recover=True).receipt["extraction_mode"] == "replayed"
    assert not stored.get("capture_start_pending")
    assert not calls


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("denied", [False, True])
def test_17656_r6_first_v2_terminal_refused(r2_capture, monkeypatch, recover, denied):
    drive, _, _, calls = r2_capture

    def partial(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(sdk_mod.TortoiseSDK, "_extract_session_v2", partial)
    graph = drive.sdk._get_proj().g
    query = type(graph).query

    def fail_terminal(*args, **kwargs):
        if (kwargs.get("params") or {}).get("ok") is False:
            raise ConnectionError("terminal graph write refused")
        return query(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(type(graph), "query", fail_terminal)
        first = drive()
    assert first.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_ok, s.capture_extractor"
    ).result_set == [[None, None]]
    stored = _stored_session(first)
    assert (stored["capture_ok"], stored["capture_extractor"]) == (False, "v2")
    retry = drive(denied=denied, recover=recover)
    receipt = retry.receipt
    assert (receipt["status"], receipt["extraction_mode"]) == (
        "partial", "deferred" if denied else "error")
    assert receipt["capture_diagnostics"]["search"]["hits"] == 7
    assert calls == ["v2"] * (1 if denied else 2)
    # A fresh extraction also returns partial/error. Prove the retry
    # restored the original Session even when no cached node survived.
    assert retry.written["session_record"]["created_at"] == stored["created_at"]


@pytest.mark.parametrize("stored", ["legacy", "success", "pending"])
def test_17656_r6_null_graph_outcome(r2_capture, stored):
    drive, control, _, calls = r2_capture
    if stored == "legacy":
        control.reject = lambda r: "capture_ok" in r or "capture_pending_success" in r
    elif stored == "pending":
        control.reject = lambda r: r.get("capture_ok") is True
    first = drive()
    graph = first.sdk._get_proj().g
    graph.query("MATCH (s:Session) SET s.capture_ok=NULL, s.capture_extractor=NULL, "
                "s.capture_diagnostics=NULL")
    record = _stored_session(first)
    if stored == "pending":
        assert record["capture_pending_success"] == "m2"
    else:
        assert record.get("capture_ok") is (True if stored == "success" else None)
    control.reject = lambda r: False
    receipt = drive().receipt
    assert receipt["extraction_mode"] == "replayed"
    assert calls == [first.receipt["session_id"]]
    if stored == "legacy":
        assert "capture_diagnostics" not in receipt
    else:
        assert receipt["capture_diagnostics"]["search"]["hits"] == 3


@pytest.mark.parametrize("path", ["evict", "denied", "repair", "diagnostic_only"])
def test_17656_r7_refused_v2_terminal_record(r2_capture, monkeypatch, path):
    drive, control, refused, calls = r2_capture

    def partial(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", partial)
    # Also exercise recovery from a graph-only outcome when the record
    # refuses the fallback, as it did on the original broken path.
    refuse_fallback = path in ("repair", "diagnostic_only")
    control.reject = lambda r: "capture_diagnostics" in r or (
        refuse_fallback and r.get("capture_ok") is False)
    first = drive()
    assert refused and refused[0]["capture_extractor"] == "v2"
    assert first.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_ok, s.capture_extractor"
    ).result_set == [[False, "v2"]]
    before = _stored_session(first)
    control.reject = lambda r: False
    # The opening v2 verdict can now be refused before the terminal write.
    diagnostic = next(r["capture_diagnostics"] for r in refused if "capture_diagnostics" in r)
    if path == "diagnostic_only":
        # A previous denied retry could copy just the diagnostic, leaving
        # equal revisions but no durable verdict.
        first.sdk._emit_event("SessionRecorded", id=first.receipt["session_id"],
                              capture_diagnostics=diagnostic)
        assert _stored_session(first)["capture_diagnostics"] == diagnostic
    if path != "evict":
        denied = drive(denied=True)
        assert (denied.receipt["status"], denied.receipt["extraction_mode"]) == (
            "partial", "deferred")
        assert denied.receipt["capture_diagnostics"]["search"]["hits"] == 7
        assert calls == ["v2"]
        for repaired in (denied.written["session_record"], _stored_session(denied)):
            assert repaired.get("capture_diagnostics") == diagnostic
            assert (repaired.get("capture_ok"), repaired.get("capture_extractor")) == (False, "v2")

    retry = drive(recover=True)
    assert (retry.receipt["status"], retry.receipt["extraction_mode"]) == ("partial", "error")
    assert calls == ["v2", "v2"]
    if refuse_fallback:
        assert before.get("capture_ok") is None
    else:
        assert (before.get("capture_ok"), before.get("capture_extractor")) == (False, "v2")


def test_17656_r8_v2_opening_survives_double_refusal(r2_capture, monkeypatch):
    drive, control, refused, calls = r2_capture
    opening = []

    def partial(*args, **kwargs):
        calls.append("v2")
        if len(calls) == 1:
            control.reject = lambda r: True
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    def observe(record):
        if "created_at" in record:
            opening.append(record)
        return False

    control.reject = observe
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", partial)
    first = drive()
    assert first.receipt["capture_diagnostics"]["search"]["hits"] == 7
    assert ["capture_diagnostics" in r for r in refused] == [True, False]
    stored = _stored_session(first)
    control.reject = lambda r: False
    retry = drive(recover=True)
    assert (retry.receipt["status"], retry.receipt["extraction_mode"]) == ("partial", "error")
    assert calls == ["v2", "v2"]
    for row in (opening[0], stored):
        assert (row.get("capture_ok"), row.get("capture_extractor")) == (False, "v2")


@pytest.mark.parametrize("fault", [
    "diagnostic", "stale", "still_refused", "admitted_refusal", "legacy_opening",
])
def test_17656_r8_v2_success_repair(r2_capture, monkeypatch, fault):
    from tortoise import hosted_api as ha

    drive, control, refused, calls = r2_capture
    writes = []

    async def meter(org):
        writes.append(org["org_id"])

    def success(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": [],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    monkeypatch.setattr(ha, "_async_record_write_op", meter)
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", success)
    if fault != "legacy_opening":
        assert drive(denied=True).receipt["extraction_mode"] == "deferred"
    # Also model pre-fix NULL rows and a stale attempt when every success
    # write failed. The resident graph is then the only completion witness.
    control.reject = lambda r: (
        "capture_diagnostics" in r or (fault != "diagnostic" and (
            r.get("capture_ok") is True or "capture_pending_success" in r))
        or (fault == "legacy_opening" and r.get("capture_ok") is False))
    completed = drive()
    assert completed.receipt["status"] == "ok"
    diagnostic = next(r["capture_diagnostics"] for r in refused if "capture_diagnostics" in r)
    if fault == "legacy_opening":
        # Reproduce an older opening snapshot with creation time but no
        # verdict, distinct from a counter-only incomplete Session.
        completed.sdk._emit_event("SessionRecorded", id=completed.receipt["session_id"],
                                  created_at=completed.written["session_record"]["created_at"])
    before = _stored_session(completed)
    refuse_repair = fault in ("still_refused", "admitted_refusal")
    control.reject = lambda r: refuse_repair and "capture_diagnostics" in r
    replay = drive(denied=fault != "admitted_refusal")
    assert replay.receipt["extraction_mode"] == "replayed"
    assert replay.receipt["capture_diagnostics"]["search"]["hits"] == 7
    repaired = _stored_session(replay)
    control.reject = lambda r: False
    recovered = drive(recover=True)
    assert recovered.receipt["extraction_mode"] == "replayed"
    assert calls == ["v2"]
    assert writes == [ORG] * (1 if fault == "legacy_opening" else 2)
    if fault == "diagnostic":
        assert (before.get("capture_ok"), before.get("capture_extractor")) == (True, "v2")
    else:
        assert before.get("capture_ok") is (None if fault == "legacy_opening" else False)
    assert (repaired.get("capture_ok"), repaired.get("capture_extractor")) == (True, "v2")
    if not refuse_repair:
        assert repaired["capture_diagnostics"] == diagnostic
        assert recovered.receipt["capture_diagnostics"]["search"]["hits"] == 7


@pytest.mark.parametrize("outcome", ["partial", "success"])
def test_17656_r9_refused_v2_opening(r2_capture, monkeypatch, outcome):
    drive, control, refused, calls = r2_capture

    def extract(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": ["partial"] if outcome == "partial" else []}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", extract)
    control.reject = lambda r: r.get("capture_ok") is False
    first = drive(machine_id="one")
    assert refused[0]["capture_extractor"] == "v2"
    before = _stored_session(first)
    control.reject = lambda r: False
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    replay = drive(recover=True, harness="codex", machine_id="two")
    assert calls == ["v2"]
    assert replay.receipt["extraction_mode"] == "replayed"
    assert before["capture_extractor"] == "v2"
    if outcome == "partial":
        assert before["capture_pending_failure"] == "v2"
    restored = _stored_session(replay)
    assert (restored["capture_ok"], restored["capture_extractor"]) == (outcome == "success", "v2")
    expected = ["claude", "one", refused[0]["created_at"]]
    for snapshot in (before, restored):
        assert [snapshot.get(k) for k in ("harness", "machine_id", "created_at")] == expected
    assert replay.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.harness, s.machine_id, s.created_at, "
        "s.capture_ok, s.capture_extractor"
    ).result_set == [[*expected, outcome == "success", "v2"]]
    if outcome == "partial":
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
        assert drive(recover=True).receipt["extraction_mode"] == "error"
        assert calls == ["v2", "v2"]


def test_17656_r9_denied_failure_repair(r2_capture, monkeypatch):
    drive, control, refused, calls = r2_capture

    def partial(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 7}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", partial)
    # Reproduce a pre-R8 opening with no verdict and a graph-only failure.
    write = sdk_mod._write_session_and_turns

    def legacy_opening(*args, **kwargs):
        return write(*args, **{**kwargs, "repair_outcome": None})

    control.reject = lambda r: r.get("capture_ok") is False
    with monkeypatch.context() as mp:
        mp.setattr(sdk_mod, "_write_session_and_turns", legacy_opening)
        first = drive()
    old = _stored_session(first)
    assert old["created_at"] and old.get("capture_ok") is None
    control.reject = lambda r: "capture_diagnostics" in r
    denied = drive(denied=True)
    assert (denied.receipt["status"], denied.receipt["extraction_mode"]) == ("partial", "deferred")
    assert denied.receipt["capture_diagnostics"]["search"]["hits"] == 7
    assert "capture_diagnostics" in refused[-1] and "turn_count" in refused[-1]
    repaired = _stored_session(denied)
    control.reject = lambda r: False
    retry = drive(recover=True)
    assert (retry.receipt["status"], retry.receipt["extraction_mode"]) == ("partial", "error")
    assert calls == ["v2", "v2"]
    assert (repaired.get("capture_ok"), repaired.get("capture_extractor")) == (False, "v2")


@pytest.mark.parametrize("refuse_verdict", [False, True])
def test_17656_r9_m2_completion_repair(r2_capture, refuse_verdict):
    drive, control, refused, calls = r2_capture
    assert drive(denied=True).receipt["extraction_mode"] == "deferred"
    control.reject = lambda r: "capture_diagnostics" in r or (
        refuse_verdict and r.get("capture_ok") is True)
    completed = drive()
    assert completed.receipt["status"] == "ok"
    diagnostic = refused[0]["capture_diagnostics"]
    before = _stored_session(completed)
    control.reject = lambda r: False
    resident = drive()
    assert resident.receipt["extraction_mode"] == "replayed"
    repaired = _stored_session(resident)
    recovered = drive(recover=True)
    assert recovered.receipt["capture_diagnostics"]["search"]["hits"] == 3
    assert recovered.receipt["extraction_mode"] == "replayed"
    assert calls == [completed.receipt["session_id"]]
    assert before["capture_ok"] is (not refuse_verdict)
    assert (repaired["capture_ok"], repaired["capture_extractor"]) == (True, "m2")
    assert repaired["capture_diagnostics"] == diagnostic
    assert recovered.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_ok, s.capture_extractor"
    ).result_set == [[True, "m2"]]


def test_17656_r9_unconfirmed_v2_does_not_start(r2_capture, monkeypatch):
    from tortoise import hosted_api as ha

    drive, control, _, calls = r2_capture

    def extract(*args, **kwargs):
        calls.append("v2")
        return [], {"mode": "v2", "errors": []}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "v2")
    monkeypatch.setattr(drive.sdk, "_extract_session_v2", extract)
    control.reject = lambda r: True
    with pytest.raises(ha.HTTPException) as error:
        drive()
    assert error.value.status_code == 503
    assert not calls
    control.reject = lambda r: False
    assert drive().receipt["status"] == "ok"
    assert calls == ["v2"]


@pytest.mark.parametrize("lane", ["v2", "m2"])
@pytest.mark.parametrize("ok", [True, False], ids=["success", "partial"])
@pytest.mark.parametrize("resident", [False, True], ids=["immediate", "resident"])
@pytest.mark.parametrize("refusal", ["diagnostic", "verdict", "both"])
def test_17656_r10_outcome_matrix(r2_capture, monkeypatch, lane, ok, resident, refusal):
    drive, control, _, calls = r2_capture

    def extract(*args, **kwargs):
        calls.append(lane)
        return [], {"mode": lane, "errors": [] if ok else ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 5}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", lane)
    monkeypatch.setattr(drive.sdk, "_extract_session_" + ("v2" if lane == "v2" else "llm"), extract)
    control.reject = lambda r: (
        (refusal != "verdict" and "capture_diagnostics" in r)
        or (refusal != "diagnostic" and r.get("capture_ok") is True))
    first = drive()
    diagnostic = first.receipt["capture_diagnostics"]
    assert diagnostic["search"]["hits"] == 5
    before = _stored_session(first)
    control.reject = lambda r: False
    # Probe replay without running a second convergent v2 extraction.
    if not ok:
        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    if resident:
        replay = drive(denied=True)
        assert replay.receipt["extraction_mode"] == "replayed"
        assert replay.receipt["capture_diagnostics"] == diagnostic
        repaired = _stored_session(replay)
        assert not repaired.get("capture_pending_success")
        assert (repaired.get("capture_ok"), repaired.get("capture_extractor")) == (ok, lane)
        assert sdk_mod._capture_diagnostics_read(repaired.get("capture_diagnostics")) == diagnostic

    recovered = drive(recover=True)
    assert recovered.receipt["extraction_mode"] == "replayed"
    assert calls == [lane]
    if ok and refusal != "diagnostic":
        assert before.get("capture_pending_success") == lane
    else:
        assert (before.get("capture_ok"), before.get("capture_extractor")) == (ok, lane)
    current = _stored_session(recovered)
    assert not current.get("capture_pending_success")
    assert (current.get("capture_ok"), current.get("capture_extractor")) == (ok, lane)
    assert recovered.sdk._get_proj().g.ro_query(
        "MATCH (s:Session) RETURN s.capture_ok, s.capture_extractor"
    ).result_set == [[ok, lane]]
    # An immediate eviction can discard the only copy of a refused diagnostic.
    if resident or refusal == "verdict":
        assert recovered.receipt["capture_diagnostics"] == diagnostic


@pytest.mark.parametrize("lane", ["v2", "m2"])
def test_17656_r10_unversioned_resident_diagnostic(r2_capture, monkeypatch, lane):
    drive, control, _, calls = r2_capture

    def partial(*args, **kwargs):
        calls.append(lane)
        return [], {"mode": lane, "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 5}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", lane)
    monkeypatch.setattr(drive.sdk, "_extract_session_" + ("v2" if lane == "v2" else "llm"), partial)
    control.reject = lambda r: "capture_diagnostics" in r
    first = drive()
    diagnostic = first.receipt["capture_diagnostics"]
    control.reject = lambda r: False
    if lane == "v2":
        # An old graph diagnostic has no revision. The record has none at all.
        first.sdk._get_proj().g.query("MATCH (s:Session) SET s.capture_diagnostics=$diag",
                                      params={"diag": sdk_mod._capture_diagnostics_stored(diagnostic)})
    else:
        # An M2 start can retain an older diagnostic in the record.
        first.sdk._emit_event("SessionRecorded", id=first.receipt["session_id"],
                              capture_diagnostics='{"search":{"hits":1},"_capture_revision":1}')
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    assert drive().receipt["capture_diagnostics"] == diagnostic
    assert drive(recover=True).receipt["capture_diagnostics"] == diagnostic
    assert calls == [lane]


@pytest.mark.parametrize("resident", [False, True], ids=["evicted", "resident"])
def test_17656_r10_pending_promotion(r2_capture, resident):
    drive, control, refused, calls = r2_capture
    control.reject = lambda r: r.get("capture_ok") is True
    first = drive()
    stored = _stored_session(first)
    assert stored["capture_pending_success"] == "m2"
    if resident:
        # PostgreSQL has the only diagnostic. Preserve it during promotion.
        first.sdk._get_proj().g.query("MATCH (s:Session) SET s.capture_diagnostics=NULL")
    refused.clear()
    control.reject = lambda r: "capture_diagnostics" in r
    replay = drive(recover=not resident)
    assert any(r.get("capture_ok") is True and r["capture_diagnostics"] == stored["capture_diagnostics"]
               for r in refused)
    assert replay.receipt["capture_diagnostics"] == first.receipt["capture_diagnostics"]
    current = _stored_session(replay)
    assert (current.get("capture_ok"), current.get("capture_extractor")) == (True, "m2")
    assert not current.get("capture_pending_success")
    assert current["capture_diagnostics"] == stored["capture_diagnostics"]
    assert calls == [first.receipt["session_id"]]


def test_17656_r10_partial_m2_pending_repair(r2_capture, monkeypatch):
    drive, control, _, calls = r2_capture

    def partial(*args, **kwargs):
        calls.append("m2")
        return [], {"mode": "m2", "errors": ["partial"],
                    "stats": {"step_witness": {"search": {"hits": 5}}}}

    monkeypatch.setattr(drive.sdk, "_extract_session_llm", partial)
    pending = []

    def reject_failed(record):
        if "capture_pending_failure" in record:
            pending.append(record["capture_pending_failure"])
        return record.get("capture_ok") is False

    control.reject = reject_failed
    drive()
    replay = drive(denied=True)
    # The trailing counter write must not mask a wrong initial marker.
    assert pending and all(lane == "m2" for lane in pending)
    assert _stored_session(replay)["capture_pending_failure"] == "m2"
    control.reject = lambda r: False
    recovered = drive(recover=True)
    assert recovered.receipt["extraction_mode"] == "replayed"
    assert calls == ["m2"]
    row = _stored_session(recovered)
    assert (row.get("capture_ok"), row.get("capture_extractor")) == (False, "m2")


@pytest.mark.parametrize("diagnostic,accepted", [
    (None, None), ("diag", "rich"), ("diag", "bare"), ("diag", None),
], ids=["absent", "rich", "bare", "refused"])
def test_17656_r10_pending_writes(diagnostic, accepted, caplog):
    from types import SimpleNamespace

    from tortoise.hosted_api import _record_capture_outcome

    attempts = []

    def emit(kind, *, record_sink, **fields):
        landed = False
        if fields.get("capture_pending_success") == "v2":
            attempts.append(fields.get("capture_diagnostics"))
            landed = accepted == ("rich" if "capture_diagnostics" in fields else "bare")
        record_sink.append(_APPLIED if landed else None)

    sdk = SimpleNamespace(_emit_event=emit, _pg_record_scope=lambda: (ORG, "graph"))
    _record_capture_outcome(sdk, "s", True, "v2", diagnostic)
    assert attempts == ([diagnostic] if diagnostic is None or accepted == "rich" else ["diag", None])
    assert ("Session s outcome was not recorded" in caplog.text) is (accepted is None)


@pytest.mark.parametrize("lane", ["v2", "m2"])
@pytest.mark.parametrize("initial_marker", [False, True], ids=["refused", "bare"])
@pytest.mark.parametrize("denied", [False, True], ids=["admitted", "denied"])
def test_17656_r11_staged_recovery(r2_capture, monkeypatch, lane, initial_marker, denied):
    drive, control, _, calls = r2_capture

    def extract(*args, **kwargs):
        calls.append(lane)
        return [], {"mode": lane, "errors": [],
                    "stats": {"step_witness": {"search": {"hits": 5}}}}

    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", lane)
    monkeypatch.setattr(drive.sdk, "_extract_session_" + ("v2" if lane == "v2" else "llm"), extract)
    opening = drive(denied=True, machine_id="one")
    assert opening.receipt["extraction_mode"] == "deferred" and not calls
    control.reject = lambda r: (r.get("capture_ok") is True or "capture_diagnostics" in r
                                or (not initial_marker and bool(r.get("capture_pending_success"))))
    completed = drive()
    diagnostic = completed.receipt["capture_diagnostics"]
    assert diagnostic["search"]["hits"] == 5
    before = _stored_session(completed)
    assert bool(before.get("capture_pending_success")) is initial_marker
    assert not before.get("capture_diagnostics")

    attempts = []

    def reject_success(record):
        if "turn_count" in record:
            attempts.append(record)
        return record.get("capture_ok") is True

    control.reject = reject_success
    resident = drive(denied=denied, harness="codex", machine_id="two")
    assert resident.receipt["extraction_mode"] == "replayed"
    repaired = _stored_session(resident)
    promotions = []

    def accept(record):
        if "turn_count" in record:
            promotions.append(record)
        return False

    control.reject = accept
    recovered = drive(recover=True)
    assert recovered.receipt["extraction_mode"] == "replayed"
    assert calls == [lane]
    assert recovered.receipt["capture_diagnostics"] == diagnostic
    assert len(promotions) == 1 and promotions[0].get("capture_ok") is True
    current = _stored_session(recovered)
    assert (current.get("capture_ok"), current.get("capture_extractor")) == (True, lane)
    assert not current.get("capture_pending_success")
    assert repaired.get("capture_pending_success") == lane
    assert sdk_mod._capture_diagnostics_read(repaired.get("capture_diagnostics")) == diagnostic
    assert resident.written["session_recorded"]
    assert resident.written["session_merged"] is (not denied)
    assert len(attempts) == 3
    pending = resident.written["session_record"]
    assert pending["capture_pending_success"] == lane
    assert "capture_ok" not in pending and "capture_extractor" not in pending
    for field in ("id", "turn_count", "created_at", "harness", "machine_id", "capture_diagnostics"):
        assert pending[field] == attempts[-1][field] == repaired[field]
    assert (pending["harness"], pending["machine_id"]) == ("claude", "one")


@pytest.mark.parametrize("stage", ["full", "verdict", "bare", "no-diag", "no-pg", "other", "none"])
def test_17656_r11_repair_writes(sdk, monkeypatch, stage):
    # Observe each opening and the trailing counter separately. A successful
    # repair must stop at the first accepted snapshot, even under denial.
    lane = "other" if stage == "other" else "v2"
    outcome = {"capture_ok": True, "capture_extractor": lane, "capture_pending_success": ""}
    if stage != "no-diag":
        outcome["capture_diagnostics"] = '{"search":{"hits":5}}'
    if stage == "no-pg":
        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: None)
    merged, attempts, counters = [], [], []
    emit = sdk._emit_event

    def observe(kind, *args, record_sink=None, **fields):
        if kind != "SessionRecorded":
            return emit(kind, *args, record_sink=record_sink, **fields)
        if "capture_redactions" in fields:
            counters.append(fields)
            return
        attempts.append(fields)
        accepted = len(attempts) == {"full": 1, "verdict": 2, "bare": 4, "no-diag": 2}.get(stage)
        if accepted or stage != "no-diag":
            record_sink.append(_APPLIED if accepted else None)

    monkeypatch.setattr(sdk, "_emit_event", observe)
    monkeypatch.setattr("tortoise.record_writer.write_live_record", _RecordSeam(_APPLIED))
    denial = _denial()
    clear_cache_fold_denial()
    prior = {"capture_pending_success": lane, "capture_extractor": lane} if stage == "no-diag" else None
    result = _capture(sdk, "repair", session_existed=False, harness="claude",
                      cache_fold_denial=denial, on_session_merged=merged.append,
                      prior_session=prior, repair_outcome=None if prior else outcome)
    full = attempts[0]
    verdict = {k: v for k, v in full.items() if k != "capture_diagnostics"}
    bare = {k: v for k, v in verdict.items() if k not in ("capture_ok", "capture_extractor")}
    bare["capture_pending_success"] = lane
    expected = [full]
    if stage not in ("full", "no-diag"):
        expected.append(verdict)
    if stage in ("bare", "none"):
        expected.append({**bare, "capture_diagnostics": outcome["capture_diagnostics"]})
    if stage in ("bare", "none", "no-diag"):
        expected.append(bare)
    assert attempts == expected
    landed = stage in ("full", "verdict", "bare", "no-diag")
    assert result["session_recorded"] is landed
    assert result["session_record"] == (expected[-1] if landed else full)
    assert merged == ([] if landed else [full])
    assert counters == [{"capture_redactions": 0, **({"id": "repair"} if landed else full)}]


def test_credit_pause_keeps_its_lane_through_the_cache_denial_branch(
        monkeypatch, tmp_path, force_sparse_tfidf):
    """A credit pause overlapping a graph-storage hard stop must not be
    reported or recorded as the user turning extraction off."""
    from tortoise import credit_ledger

    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(credit_ledger, "check_paid_capture", lambda _: "balance")
    denied = _drive_door(monkeypatch, tmp_path,
                         session_id="s-credit-paused-denied",
                         record_tenant=True)
    receipt = denied.receipt
    assert receipt["extraction_mode"] == "credit-paused"
    assert receipt["credit_pause_reason"] == "balance"
    assert not any("capture_extract" in w or "turned OFF" in w
                   for w in receipt.get("warnings", ()))
    assert (denied.handoff["__kwargs__"].get("deferred_lane")
            == "credit-paused")
