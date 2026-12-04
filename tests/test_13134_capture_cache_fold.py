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
  the request context — see ``allowance_gate.publish_cache_fold_denial``);
* the token dimension's precedence — with both dims armed and over their caps on
  this door, the refusal names ``capture_extraction`` (tokens), not the graph,
  and no denial survives it;
* the write lane — the capture's turns reach the RECORD, the graph keeps no turn
  node, and the one pure-cache statement (the redaction counter) is NOT issued;
* the safety arm — when the record refuses the turns at the write, the GRAPH
  takes them even with a denial in hand: truth outranks the cap.

⚠️ NOT pinned here, deliberately: any eviction or deletion (#10976 untouched),
any allowance number, and the writes that happen AFTER the record phase (the
Event mint, the session ``:Source`` and extraction's Points) — those are separate
write doors with their own truth proofs and keep their existing behaviour.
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
    rows = sdk._get_proj().g.query(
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
