"""#13829 — the derived cache's cap binds at the CACHE FOLD, not at the write door.

THE DEFECT THIS PINS. ``graph_storage`` measures the DERIVED hot cache
(``docs/architecture/STORAGE-ARCHITECTURE.md`` §2.0, owner 2026-10-08: *"Postgres
is the system of record for every layer; FalkorDB is a derived hot cache"*, §3:
*"deleting FalkorDB loses nothing"*, *"the derived layer must be physically
DROPPABLE"*). It was compared at the **write door** — above
``tortoise/live_write.py``, the chokepoint that already tolerates a cache
projection which did not apply — so an over-cap cache refused the journal row and
the record projection: the thing being refused was the TRUTH, and the cap's own
subject (the cache) was not written at all. A tenant at 244 MB of cache against a
102 MB cache cap was refused a memory write while its RECORD dimension (the one
they purchased, pro: 1.3 GB) sat nearly empty.

WHAT IS PINNED, in the order the fix is built:

* the gate's **two arms** — a door that declares its write truth-carried
  (``truth_carried=True``) is SERVED and gets a named ``CacheFoldDenial``;
  every other door keeps today's ``QuotaExceededError`` (that arm is the
  protection and must never flip: on an unproven door the derived store may be
  the write's only durable copy, which is the one exception the standards name);
* the **chokepoint** — ``live_write.write`` consumes that denial, commits the
  journal and the record, and skips the cache fold, recording the outcome;
* the **declaration's narrowness** — only ``graph_storage`` declares
  ``derived_layer``, ``postgres_storage`` still gates the record doors, and NO
  dimension's ``resources`` door set moves (that is #13134's reviewed decision).

⚠️ What is NOT here, deliberately: any eviction, delete, census or licence
(#10976 is untouched — no byte is dropped, the cache stops growing), any
allowance NUMBER (``product/pricing.json`` is untouched) and any change to
``postgres_storage``'s gauge (the open seam on #13526).
"""
from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import live_write
from tortoise.allowance_gate import (
    DIMENSIONS,
    AllowanceDimension,
    CacheFoldDenial,
    MeterReading,
    cache_fold_denial,
    clear_cache_fold_denial,
    enforce_allowances,
    reset_signal_state_for_tests,
)
from tortoise.quota import QuotaExceededError

ORG = "team-13829"


def _limits(**overrides) -> dict:
    """A resolved solo-tier limits dict, the shape ``quota`` hands the gate."""
    return {"org_id": ORG, "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


def _meter(used: float):
    """A meter override (the gate's ``meters=`` seam takes a CALLABLE).

    The reading is the graph instrument's own honesty: an ESTIMATE from a single
    repeat, which is what every production write records (so no dispersion, and
    the hard stop is the declared 1.5x band).
    """
    def _read(_org: str) -> MeterReading:
        return MeterReading(
            used=used,
            measured_at=datetime.now(UTC).isoformat(),
            estimated=True,
            note="SAMPLING ESTIMATE that excludes the HNSW vector index",
        )

    return _read


#: 244 MB of cache against solo's 77 MB cap — 3.2x, well past the 1.5x hard stop
#: (115.5 MB). The figures are the ones #13526 measured on the live tenant.
OVER_CAP = {"graph_storage": _meter(244.0)}


@pytest.fixture(autouse=True)
def _clean_verdict():
    """No verdict may leak between tests: the ContextVar is per-context state."""
    reset_signal_state_for_tests()
    clear_cache_fold_denial()
    yield
    clear_cache_fold_denial()
    reset_signal_state_for_tests()


# ── 1. the gate's two arms ──────────────────────────────────────────────────


def test_an_over_cap_derived_cache_no_longer_refuses_a_truth_carried_write():
    """FAILS ON MAIN: there, this reading raises ``QuotaExceededError``.

    The write reaches the record first (the door declared it), so the cap of a
    store that is DERIVED from the record must not refuse it. What the tenant
    gets instead is a NAMED cache-fold decline carrying the reading's honesty —
    not a silently unenforced cap.
    """
    armed = _limits(max_graph_storage_mb=77)

    # The assertion that does not exist on main: the call RETURNS.
    enforce_allowances(armed, resource="points", meters=OVER_CAP,
                       truth_carried=True)

    denial = cache_fold_denial()
    assert isinstance(denial, CacheFoldDenial)
    # The dimension is NAMED, so the outcome is not a generic "cache skipped".
    assert denial.dimension == "graph_storage"
    # The figures are the ones the gate COMPARED (#13102's discipline), not the
    # nameplate cap and not a floored copy of the reading.
    assert denial.used == 244.0
    assert denial.limit == pytest.approx(115.5)  # 1.5x of the 77 MB cap
    assert denial.allowance == pytest.approx(77.0)
    # An estimate must never present itself as exact.
    assert denial.estimated is True
    assert "graph_storage" in denial.detail
    assert "LOWER BOUND" in denial.detail
    assert denial.as_dict()["outcome"] == "not_applied"


def test_a_door_without_the_chokepoint_still_refuses_the_same_reading():
    """⛔ THE PROTECTIVE CASE — this assertion must NOT flip (#13829 scope 2).

    ``truth_carried`` is the door's PROOF that the record holds the write. Absent
    that proof, the derived store may be the write's only durable copy, and
    failing the write is then the honest behaviour — the one exception the
    standards name (pressure on a read model must not fail a command, *except*
    where the read model is part of the write's correctness invariant). So the
    default arm keeps the refusal verbatim, for the same reading.
    """
    armed = _limits(max_graph_storage_mb=77)

    with pytest.raises(QuotaExceededError):
        enforce_allowances(armed, resource="points", meters=OVER_CAP)

    # And nothing was published for a fold to consume: no door asked.
    assert cache_fold_denial() is None


def test_an_under_cap_reading_serves_and_lets_the_cache_fold():
    """The control: the deadband is not a blanket cache skip."""
    armed = _limits(max_graph_storage_mb=77)

    enforce_allowances(armed, resource="points",
                       meters={"graph_storage": _meter(10.0)},
                       truth_carried=True)

    assert cache_fold_denial() is None


# ── 2. the chokepoint consumes it, and the write still lands ────────────────


class _Log:
    """An EventLog-shaped journal that records what it was handed."""

    durable = True

    def __init__(self) -> None:
        self.events: list[dict] = []

    def append(self, event: dict) -> int:
        self.events.append(dict(event))
        return len(self.events)


class _Projection:
    """The cache leg: it counts every fold it is asked to apply."""

    def __init__(self) -> None:
        self.applied: list[dict] = []

    def apply(self, event: dict) -> None:
        self.applied.append(dict(event))


class _RecordWrite:
    """A ``record_writer.RecordWrite`` stand-in: the record TOOK the write."""

    applied = True
    refusal = None
    outcome = "applied"


def test_the_write_lands_in_the_journal_and_the_record_and_the_cache_declines():
    """The whole shape in one test: truth committed, cache declined, named.

    This is the defect's reversal at the layer that owns the ordering. Before
    #13829 the door refused the call, so neither the journal line nor the record
    row existed; here both exist and only the CACHE leg declines — projection
    lag, which ``derived = replay(journal)`` heals.
    """
    armed = _limits(max_graph_storage_mb=77)
    enforce_allowances(armed, resource="points", meters=OVER_CAP,
                       truth_carried=True)

    log, projection = _Log(), _Projection()
    projected: list[tuple] = []

    def _project(event, seq, *, journal_skipped=False):
        projected.append((dict(event), seq))
        return _RecordWrite()

    outcome = live_write.write({"type": "PointAdded", "id": "p1"},
                               log=log, projection=projection,
                               project=_project)

    # ── the TRUTH landed ────────────────────────────────────────────────────
    assert outcome.appended is True
    assert len(log.events) == 1            # the journal holds the line
    assert len(projected) == 1             # the record was ASKED and took it
    assert outcome.applied is True
    assert outcome.unprojected == 0        # no disagreement about the truth

    # ── the CACHE declined, and SAID why ────────────────────────────────────
    assert projection.applied == []        # the fold did not run
    assert outcome.folded is False
    assert isinstance(outcome.cache_fold, CacheFoldDenial)
    assert outcome.cache_fold.dimension == "graph_storage"
    # The reported outcome carries it too, so a reader of the artifact (not the
    # dataclass) can tell "cache skipped for a reason" from "no fold asked".
    assert outcome.as_dict()["cache_fold"]["outcome"] == "not_applied"
    assert outcome.as_dict()["cache_fold"]["dimension"] == "graph_storage"


def test_a_write_with_no_verdict_folds_exactly_as_before():
    """No denial published → the fold leg is byte-for-byte the old behaviour."""
    projection = _Projection()
    outcome = live_write.write({"type": "PointAdded", "id": "p2"},
                               log=_Log(), projection=projection,
                               project=lambda event, seq, journal_skipped=False:
                               _RecordWrite())

    assert projection.applied == [{"type": "PointAdded", "id": "p2"}]
    assert outcome.folded is True
    assert outcome.cache_fold is None
    assert outcome.as_dict()["cache_fold"] is None


def test_the_verdict_is_consumed_once():
    """A denial belongs to ONE write: it must not silently deny the next one."""
    armed = _limits(max_graph_storage_mb=77)
    enforce_allowances(armed, resource="points", meters=OVER_CAP,
                       truth_carried=True)

    projection = _Projection()
    _project = lambda event, seq, journal_skipped=False: _RecordWrite()  # noqa: E731
    first = live_write.write({"id": "p3"}, log=_Log(), projection=projection,
                             project=_project)
    second = live_write.write({"id": "p4"}, log=_Log(), projection=projection,
                              project=_project)

    assert first.folded is False and first.cache_fold is not None
    assert second.folded is True and second.cache_fold is None
    assert len(projection.applied) == 1


# ── 3. the declaration is narrow: only the derived dimension moved ─────────


def _dim(name: str) -> AllowanceDimension:
    return next(d for d in DIMENSIONS if d.dimension == name)


def test_only_the_derived_dimension_declares_it_and_no_door_set_moves():
    """#13829 may not quietly re-scope the gate (#13134 is a separate decision).

    ``derived_layer`` is what routes the cap to the fold, so the declaration is
    the whole widening: exactly one dimension may carry it, and the record's
    dimension must not.

    ⛔ THE DOOR-SET HALF WAS #13134's SEPARATE DECISION, AND IT HAS LANDED.
    ``graph_storage`` now declares ``sessions`` too, because the capture lane
    writes graph bytes and leaving that door out made the armed cap walkable
    past (``enforce_allowances`` returns BEFORE the meter read for an undeclared
    resource). The property this test was written to hold is therefore not "the
    sets never move" — it is "a door-set change is a DECLARED, reviewed act, and
    the DERIVED dimension is the only one that may carry ``sessions`` alongside
    the storage doors": ``postgres_storage`` (the record) must NOT gain it, and
    ``capture_extraction`` still gates ``sessions`` alone. Pinned as an exact set
    so any further widening has to come here and say so.
    """
    assert _dim("graph_storage").derived_layer is True
    assert _dim("postgres_storage").derived_layer is False
    assert _dim("capture_extraction").derived_layer is False

    assert [d.dimension for d in DIMENSIONS if d.derived_layer] == [
        "graph_storage"]

    # #13134: the derived dimension gates the capture door (so the cap is
    # COMPARED there) — and because it is `derived_layer` + the door declares
    # `truth_carried`, that comparison serves the write and declines the fold
    # rather than refusing the capture.
    assert _dim("graph_storage").resources == frozenset(
        {"points", "documents", "sessions"})
    # ⛔ THE RECORD'S DIMENSION DID NOT MOVE. Its refusal is about the layer the
    # door writes, and the capture lane does not write Postgres bytes through
    # this gate.
    assert _dim("postgres_storage").resources == frozenset(
        {"points", "documents"})
    assert _dim("capture_extraction").resources == frozenset({"sessions"})


def test_postgres_storage_still_gates_the_record_doors():
    """The record's dimension is untouched: an over-cap record still refuses.

    ⚠️ It is configured nowhere in production today (it is BLOCKED on the
    per-org byte meter, #13526), so this pins the ARM, not a live path: a
    ``truth_carried`` door must still be refused by the dimension measuring the
    layer that door writes.
    """
    from tortoise.quota import QuotaCheckError

    armed = _limits(max_graph_storage_mb=77, max_postgres_storage_bytes=1024)
    with pytest.raises((QuotaExceededError, QuotaCheckError)):
        enforce_allowances(
            armed, resource="points",
            meters={"graph_storage": _meter(244.0),
                    "postgres_storage": _meter(1_000_000.0)},
            truth_carried=True)

    # ⛔ AND NO DENIAL OUTLIVES A REFUSED WRITE. `graph_storage` is the FIRST
    # dimension in the registry, so it publishes before `postgres_storage`
    # refuses; a verdict left behind would be consumed by the next fold in this
    # context and silently deny a cache write nobody capped.
    assert cache_fold_denial() is None


# ── 4. the door opt-in is not free: the consumer must exist and precede ────


def test_create_point_asks_the_fold_before_it_touches_the_cache():
    """The opted-in door's own proof, pinned where it can actually be read.

    ``mcp_server.tortoise_create_point`` passes ``truth_carried=True``, which is
    only honest if the SDK method CONSUMES the verdict before its cache write —
    otherwise the cap would simply stop being enforced on that door and the cache
    would grow unbounded. This is a SOURCE-ORDER pin (there is no cheap way to
    drive the real graph write here), named as one rather than dressed up as a
    behavioural test: it fails if the consumption is removed, or if it is moved
    below the cache block that must respect it.
    """
    from tortoise.sdk import TortoiseSDK

    # #15700: `_create_point` is a lock WRAPPER now (it takes the claim-write
    # lock and delegates to the body), so the source-order pin is made on the
    # body that implements the write. The ordering invariant is unchanged.
    source = inspect.getsource(TortoiseSDK._create_point_locked)
    assert "cache_fold_denial" in source, (
        "create_point no longer consumes the derived-cache verdict — the door "
        "opted into truth_carried=True in mcp_server and would then never skip "
        "the cache write (#13829)")
    assert source.index("cache_fold_denial") < source.index(
        '_live_write_scope("create_point")'), (
        "the verdict is consumed AFTER the cache write it must guard (#13829)")


def test_the_record_append_precedes_the_cache_write():
    """A PRE-EXISTING invariant, kept as one — NOT the opt-in's proof.

    ``_emit_event`` (journal append + record projection) must come before the
    ``CREATE (:Point)`` block, or skipping the fold would leave a write whose
    only durable copy is the cache we just declined. It is worth pinning for that
    reason — and it is NOT evidence about this change: the identical line ordering
    holds on ``origin/main`` (``_emit_event`` at 1604 vs
    ``_live_write_scope("create_point")`` at 1618 of the same slice), so no
    mutation of this diff can move it. The opt-in's actual proof is the
    BEHAVIOURAL proof below — ``test_the_door_serves_the_write_the_record_holds``
    (which asserts BOTH halves of it: the journal row IS there and the derived
    cache is EMPTY) — plus ``test_the_default_dedup_arm_honours_the_same_verdict``
    (PR #13835 review, P3: presenting this assertion as proof was what misled).
    ⛔ It names ONE test on purpose: an earlier draft named a second
    (``…_cache_declined``) that was never written, and a docstring that cites a
    proof which does not exist is the same defect this file exists to catch
    (#14891 review round 9, P2).
    """
    from tortoise.sdk import TortoiseSDK

    # #15700: the seam moved one function down — `_create_point` is the lock
    # wrapper. The append-before-cache ordering is asserted on the body.
    source = inspect.getsource(TortoiseSDK._create_point_locked)
    assert source.index("_emit_event") < source.index(
        '_live_write_scope("create_point")')


@pytest.fixture
def journal_sdk(tmp_path):
    """An embedded SDK with the JSONL journal WIRED — the shape #7951's proof needs.

    `sdk_factory` builds a journal-less SDK, where `_emit_event` returns ``None``
    before the record projection runs: a test on that SDK cannot tell "the write
    is durable" from "nothing holds it", which is the difference the door's
    opt-in rests on. Yields ``(sdk, events_path)``.
    """
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "fold.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        yield sdk, events / "events.jsonl"
    finally:
        sdk.close()


def _journal(path) -> list[dict]:
    import json

    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def test_the_door_serves_the_write_the_record_holds(journal_sdk):
    """The opt-in's BEHAVIOURAL half: the declined write comes BACK, durably.

    ``test_create_point_asks_the_fold_before_it_touches_the_cache`` pins the
    source ORDER, which cannot see what runs after the guarded block — and what
    ran was a FAILING write: the door returned the point from a CACHE-ONLY
    read-back (``get_point``, ``MATCH (n:Point {id:$id})`` over the derived
    graph) whose row the denial had just skipped, so the read-back missed and
    ``WriteNotLandedError(record_committed=True)`` was raised out of
    ``tortoise_create_point`` — an ERROR to the MCP caller for a write the
    record holds, on exactly the over-cap path this issue exists to open.

    ⛔ AND THE RECORD IS MEASURED, not assumed: the SDK is built with the journal
    wired, so the ``PointAdded`` line is read back here. Without it the write's
    only home would be the cache this test asserts is EMPTY — and the
    journal-less shape is refused outright, which is what
    ``test_a_journal_less_door_keeps_the_refusal`` pins from the other side.

    Mutants this reddens on:

    * **drop the denial arm** (the cache ``CREATE`` unconditional) → the write
      lands in the cache and the ``get_point`` assertion below goes red;
    * **read the point back from the cache on the denied arm** (today's bug) →
      ``create_point`` raises and this test errors rather than returning.
    """
    sdk, events = journal_sdk
    armed = _limits(max_graph_storage_mb=77)
    enforce_allowances(armed, resource="points", meters=OVER_CAP,
                       truth_carried=True)

    reply = sdk._create_point("statement", "the cache declined this write (#13829)")

    # SERVED, not failed: the RECORD holds the write, so the door returns it.
    assert reply["id"]
    assert reply["content"] == "the cache declined this write (#13829)"
    # … AND the record really is the home the door points the caller at.
    added = [e for e in _journal(events) if e.get("type") == "PointAdded"]
    assert [e.get("id") or (e.get("point") or {}).get("id")
            for e in added] == [reply["id"]], (
        "the served write has no committed PointAdded record: the door served a "
        f"write nothing durable holds ({added!r})")
    # … and the CACHE really declined it — otherwise the assertions above would be
    # satisfied by a fold that ran and a denial nobody consumed.
    assert sdk._get_point(reply["id"]) == {}


def test_a_journal_less_door_keeps_the_refusal(tmp_path):
    """⛔ THE PROTECTIVE CASE, at the DOOR (#13829 scope 2, review P1).

    `truth_carried=True` is the door's DECLARATION; on a journal-less deployment
    it is false in fact — ``_emit_event`` returns ``None`` before the record
    projection, so the cache is the write's ONLY home. Skipping the cache there
    would destroy the write while reporting success. The unproven path must keep
    the refusal, which is the same `QuotaExceededError` the gate raises for a
    door that never claimed the choke point.

    Mutant: skip on the verdict alone (no proof of durability) → the call RETURNS
    and ``pytest.raises`` fails.
    """
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "nojournal.db"))
    try:
        assert sdk._get_event_log() is None, (
            "this test needs a JOURNAL-LESS SDK — the arm it pins does not exist "
            "when a journal is configured")
        armed = _limits(max_graph_storage_mb=77)
        enforce_allowances(armed, resource="points", meters=OVER_CAP,
                           truth_carried=True)

        with pytest.raises(QuotaExceededError):
            sdk._create_point("statement", "nothing durable can hold this (#13829)")

        # The refusal CONSUMED the verdict — it is not left to deny a later fold.
        assert cache_fold_denial() is None
    finally:
        sdk.close()


def test_clearing_the_verdict_really_clears_it():
    """``clear_cache_fold_denial`` is load-bearing, not a docstring.

    Mutant this reddens on: make the body ``pass``. Nothing else in the suite
    notices — the #13829 file's own autouse fixture calls it for isolation, and
    consume-once means the tests still pass with it inert (PR #13835 review, P3
    row A7).
    """
    clear_cache_fold_denial()
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    clear_cache_fold_denial()

    assert cache_fold_denial() is None, (
        "a cleared verdict was still consumable: `clear_cache_fold_denial` no "
        "longer clears, so every door entry silently inherits the previous "
        "write's denial (#13829)")


def test_the_mcp_door_entry_clears_a_verdict_it_did_not_consume(monkeypatch):
    """The door's FIRST act is to forget the previous write's verdict (row A6).

    ``mcp_server._enforce_quota`` clears before its early returns, so a stdio /
    no-org call cannot leave a verdict behind either. Mutant this reddens on:
    delete the ``clear_cache_fold_denial()`` call at the door entry (PR #13835
    review, P3 row A6) — nothing else in the suite sees it, and a stale verdict
    would then deny the NEXT fold a cache write nobody capped.
    """
    from tortoise import mcp_auth, mcp_server

    class _Fixed:
        def __init__(self, value):
            self._value = value

        def get(self):
            return self._value

    # `_enforce_quota` imports the ContextVar from `mcp_auth` INSIDE the call.
    monkeypatch.setattr(mcp_auth, "_current_org_id", _Fixed(None))

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    mcp_server._enforce_quota("points")  # no org context: returns before the gate

    assert cache_fold_denial() is None, (
        "a verdict published for the PREVIOUS write survived door entry — the "
        "next fold in this context is denied a cache write nobody capped")


def test_the_default_dedup_arm_honours_the_same_verdict(journal_sdk):
    """The MCP DEFAULT arm (``dedup=True``) honours the verdict too (row A8).

    ⛔ THE HOLE THIS PINS (review P2, PR #13835). A dedup hit folds through
    ``update_point`` and returns ~500 lines ABOVE ``create_point``'s own
    consumption point, and ``update_point`` writes the derived graph directly
    (``SET n += $props``) without ever meeting ``live_write``'s consumer. So on
    the default MCP shape an over-cap cache kept taking writes — the cap was
    SKIPPED there, not enforced — and the published verdict was left set for a
    later fold in the same context to consume.

    Mutants this reddens on:

    * **drop the consumption in ``update_point``'s cache leg** → the revision
      reaches the cache and the cache assertion below goes red;
    * **skip only the consumption without skipping the write** → same row;
    * **leave the verdict set** → the ``cache_fold_denial() is None`` assertion
      goes red.
    """
    sdk, events = journal_sdk
    content = "the dedup arm writes the cache (#13829)"
    first = sdk._create_point("statement", content, custom_field="before")
    assert sdk._get_point(first["id"])["custom_field"] == "before"

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    reply = sdk._create_point("statement", content, dedup=True,
                             custom_field="after")

    # It IS the dedup hit, not a second point.
    assert reply["id"] == first["id"]
    # THE CACHE DECLINED the revision …
    assert sdk._get_point(first["id"])["custom_field"] == "before", (
        "the over-cap derived cache took the dedup arm's write: the cap is "
        "skipped on the default MCP shape (#13829)")
    # … and the verdict did not outlive the write it describes.
    assert cache_fold_denial() is None
    # ⛔ AND THE REPLY IS THE RECORD'S VIEW, not the stale cache row (review
    # P2b): a success reply that reports the PRE-revision value for a revision
    # the record holds is the same lie in the other direction. Mutant: drop
    # `**_revision_applied` from the dedup arm's reply → this goes red.
    assert reply.get("custom_field") == "after", reply
    # … AND THE RECORD TOOK IT, measured — otherwise "no cache write" would be
    # satisfied by a write that never happened at all.
    revised = [e for e in _journal(events)
               if e.get("type") == "PointRevised" and e.get("id") == first["id"]]
    assert any(e.get("custom_field") == "after" for e in revised), (
        f"the declined cache write left no record of the revision: {revised!r}")


def test_the_temporal_refusal_arm_spends_the_verdict_it_never_folds(journal_sdk):
    """The OTHER arm that returns before a consumer: the #7819 temporal refusal.

    A dedup hit onto a TERMINAL point carrying a temporal prop applies NOTHING
    (#7819) — it does not fold, so `update_point`'s consumer never runs, and it
    returns NORMALLY to the caller (so the MCP door's own entry clear is not what
    bounds it). Under a published verdict that arm left the denial set for the
    next fold in the context to consume: the same "publish without a guaranteed
    consumer" defect the bare/refused-hit arm pins, on an arm reachable by an
    over-cap tenant that re-writes a retracted claim with a window.

    Mutant this reddens on: delete the `_discard_published_cache_fold_denial()`
    on this arm — the fold assertions still pass (nothing was applied, which is
    the pre-existing behaviour) and only the leak shows.
    """
    sdk, _events = journal_sdk
    content = "a terminal claim the fold must not re-stamp (#13829)"
    first = sdk._create_point("statement", content)
    sdk._retract_point(first["id"])          # terminal: the #7819 fold is refused

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    reply = sdk._create_point("statement", content, dedup=True,
                             validFrom="2020-01-01T00:00:00Z")

    # The refusal is the PRE-EXISTING behaviour, unchanged: nothing applied, and
    # the caller is told why.
    assert reply["id"] == first["id"]
    assert any(a.get("code") == "temporal_not_applied"
               for a in reply.get("advisories") or [])
    # … and the verdict did not outlive the write it describes.
    assert cache_fold_denial() is None, (
        "the #7819 refusal returned without spending the verdict: the next fold "
        "in this context is denied a cache write nobody capped (#13829)")


def test_the_mcp_gate_defaults_to_the_protective_arm():
    """`_quota_gated` must default to ``truth_carried=False``, never the inverse.

    An opt-IN is a deliberate act with a proof behind it; an opt-OUT default
    would make every future door silently depend on a cache that may be its only
    durable copy.
    """
    from tortoise.mcp_server import _quota_gated

    default = inspect.signature(_quota_gated).parameters["truth_carried"].default
    assert default is False


# ── 5. the CANONICAL door declares it per arm (the 2026-11-29 correction) ───
#
# PR #13835 built the mechanism and opted in the ONE site that existed then:
# `mcp_server.tortoise_create_point`. That door was RETIRED FORWARD into
# `tortoise_create_entity` by #11609 (`docs/product/canonical-mcp-tools.md`:
# *"retired FORWARD into `tortoise_create_entity`"*, and it leaves `tools/list`),
# so from that day the whole opt-in was UNREACHABLE on the canonical surface —
# every point write from an over-cap tenant was refused at the door again, which
# is the behaviour the 2026-11-23 owner ruling on #13989 rules out (*"the
# product doesn't refuse on ram alone"*).
#
# The container is ONE door with SIX write arms, and only `point`/`diary` reach
# the chokepoint (`_absorbed_point_write` → `_create_point`). So the declaration
# is per CALL, resolved before the gate — the tests below pin that resolution, the
# arms it is true for, the relay it rests on, and the enumeration that stops a
# future consolidation from orphaning it again.


#: The `_quota_gated` callees that ARE the chokepoint (`_create_point`), or
#: reach it per ARM via the container (`create_entity`, whose `point`/`diary`
#: arms relay). Every OTHER gated callee is DERIVED — see
#: `_relays_to_the_chokepoint`, which takes ONE relay hop into `TortoiseSDK`.
#: ⛔ It is not hand-listed (#14891 review F1): a hand-listed set could not see
#: `tortoise_diary_write`/`tortoise_checkpoint`, which write a Point through the
#: SAME proven writer and declared nothing.
_CHOKEPOINT_CALLEES = frozenset({
    "_create_point", "create_entity",
    # #16385 Slice 1 — record-first link, operator, adjust & decision writers
    "_create_operator", "link_entities", "_create_edge",
    "_mitigate_operator", "_annotate_operator",
    "_write_question", "_record_decision",
    # #16385 Slice 2 — remaining Postgres-journalled entity, source, lifecycle,
    # supersede, ingest, and checkpoint writers
    "_create_subject", "_create_object", "_create_event", "_create_document",
    "_create_source", "register_source", "manage_source_trust",
    "update_knowledge", "_invalidate_point", "_retract_point",
    "supersede_knowledge", "ingest_knowledge", "_checkpoint",
})

#: Every call site in `tortoise/mcp_server.py` that declares the write is
#: truth-carried, and the value it declares. ⛔ ADDING A ROW IS THE POINT of this
#: table: a new door is opted in by bringing its own proof (truth first, and a
#: cache write that consumes `cache_fold_denial`), never by inheriting another's.
#: A row may only disappear in the batch that removes the write path.
_DECLARING_SITES = {
    # #13829 / #16385 — per ARM: all six canonical entity arms (`point`, `diary`,
    # `subject`, `object`, `event`, `document`) commit record-first and consume
    # `cache_fold_denial`; unknown/blank arms stay False.
    ("tortoise_create_entity", "create_entity"): "_container_truth_carried",
    # The retired-forward point door. Its MCP name is off the surface (#11609),
    # but the #3883 shim still answers and still must not refuse, and the
    # declaration is the ORIGINAL proof this file was written about.
    ("tortoise_create_point", "_create_point"): "True",
    # The retired diary door: SAME argument as the point shim. Its shim answers,
    # and `sdk._diary_write` is a one-line relay to `self._create_point("diary", …)`
    # — one write, one published verdict, one consumer.
    ("tortoise_diary_write", "_diary_write"): "True",
    # `sdk._assess_source` creates exactly ONE Point per call through the same
    # `_create_point` (`sdk.py:62409`) — the door's ONE write, and therefore its
    # ONE consumer. The `outdated` sweep that follows has NO consumer at all
    # (#14891 review rounds 6-7): it is a raw projection `SET p.outdated = true`
    # (`sdk.py:62429`) plus `_emit_event`/`_mark_dirty`/`_invalidate_*`, never
    # `_update_point` — which DOES consume a published verdict at its top
    # (`sdk.py:23495`, #13835). ⛔ "Update" is not a synonym for "no consumer",
    # and "the sweep would spend the verdict" is not a reason either: one write,
    # one consumer, both inside `_create_point`.
    # ⛔ NOT PROSE ANY MORE: `test_assess_source_has_one_write_one_consumer`
    # grades all three halves of that — ONE `_create_point` call, the sweep
    # never reaching `_update_point`, and that an UPDATE still consumes.
    ("tortoise_assess_source", "_assess_source"): "True",
    # #16385 Slice 1 — record-first link, operator, adjust & decision doors:
    ("tortoise_link_entities", "_create_operator"): "True",
    ("tortoise_link_entities", "link_entities"): "_link_entities_truth_carried",
    ("tortoise_create_operator", "_create_operator"): "True",
    ("tortoise_create_edge", "_create_edge"): "True",
    ("tortoise_mitigate_operator", "_mitigate_operator"): "True",
    ("tortoise_operator_action", "_mitigate_operator"): "True",
    ("tortoise_operator_action", "_annotate_operator"): "True",
    ("tortoise_annotate_operator", "_annotate_operator"): "True",
    ("tortoise_file_decision", "_write_question"): "True",
    ("tortoise_file_human_approval", "_record_decision"): "True",
    # #16385 Slice 2 — remaining Postgres-journalled MCP write doors:
    ("tortoise_create_subject", "_create_subject"): "True",
    ("tortoise_create_object", "_create_object"): "True",
    ("tortoise_create_event", "_create_event"): "True",
    ("tortoise_create_document", "_create_document"): "True",
    ("tortoise_create_source", "_create_source"): "True",
    ("tortoise_register_source", "register_source"): "True",
    ("tortoise_manage_source_trust", "manage_source_trust"): "True",
    ("tortoise_update_point", "update_knowledge"): "True",
    ("tortoise_update", "update_knowledge"): "True",
    ("tortoise_update_entity", "update_knowledge"): "True",
    ("tortoise_update_knowledge", "_invalidate_point"): "True",
    ("tortoise_update_knowledge", "_retract_point"): "True",
    ("tortoise_invalidate", "_invalidate_point"): "True",
    ("tortoise_retract_point", "_retract_point"): "True",
    ("tortoise_supersede", "supersede_knowledge"): "True",
    ("tortoise_ingest_knowledge", "ingest_knowledge"): "True",
    ("tortoise_checkpoint", "_checkpoint"): "True",
}

#: Doors whose gated callee DOES relay to the chokepoint but which must NOT
#: declare `truth_carried`, each with the reason the declaration would be a
#: BYPASS rather than a fix (#14891 review F1). Empty after #16385 Slice 2:
#: `_checkpoint` now wraps its loop in `cache_fold_denial_scope()` so one
#: published verdict covers items 1..N without leaking.
_DECLARED_EXCLUDED: dict[tuple[str, str], str] = {}


def _relays_to_the_chokepoint(callee: str | None) -> bool:
    """Does this gated callee write a Point through `_create_point`?

    ONE relay hop, deliberately: the chokepoint itself and the container whose
    arms relay are named in `_CHOKEPOINT_CALLEES`, and every other callee is
    DERIVED from its `TortoiseSDK` body (any reference to `_create_point`: an
    attribute, a bare name, or the literal string).

    ⛔ DERIVED ON THE REFERENCE, NOT ON ONE SPELLING (#14891 review rounds 6-7,
    F1). Grading on the substring `"self._create_point("` missed a one-hop relay
    that BINDS the chokepoint (`writer = self._create_point` + `writer(…)`), and a
    name-only match then missed the STRING spelling `getattr(self,
    "_create_point")` — an idiom this repo uses (`cypher_guard.py`:
    `raw = getattr(self, "execute_command", None)`). Each is the same chokepoint
    and the same single write, invisible to properties 1-4 INCLUDING the exclusion
    pin. What makes it a relay is the reference; the spelling is not evidence.

    ⛔ STATED LIMIT, so the next lane does not read this as completeness: a door
    that reaches the chokepoint through TWO hops (a gated callee calling another
    SDK method that creates the Point) is NOT derived here. Widening that would
    need the same per-door proof (one write, one consumer) this file is about,
    not a longer regex.
    """
    if callee in _CHOKEPOINT_CALLEES:
        return True
    from tortoise.sdk import TortoiseSDK

    method = getattr(TortoiseSDK, callee or "", None)
    if method is None:
        return False
    try:
        source = inspect.getsource(method)
    except (OSError, TypeError) as exc:
        # ⛔ AN UNREADABLE BODY IS NOT EVIDENCE OF ABSENCE (#14891 review F1).
        # Answering False here would park the door outside properties 1-4 alike —
        # the same false PASS the unresolvable-callee arm below closes. A door
        # whose body cannot be graded must RED, not pass quietly.
        raise AssertionError(
            f"cannot read {callee!r}'s source to derive whether it relays to the "
            f"chokepoint ({exc}) — the enumeration cannot be graded on a body it "
            "cannot read") from exc
    import ast
    import textwrap

    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.Attribute) and node.attr == "_create_point":
            return True
        if isinstance(node, ast.Name) and node.id == "_create_point":
            return True
        if isinstance(node, ast.Constant) and node.value == "_create_point":
            return True
    return False


def _calls_by_reference(source: str, name: str) -> list[int]:
    """Line numbers of every `Call` in `source` whose func RESOLVES to `name`.

    ⛔ A SUBSTRING COUNT IS NOT EVIDENCE (#14891 review F1). The one-write pin
    graded `source.count("self._create_point(")`, which grades ONE SPELLING: a
    second write bound a single hop away (`writer = self._create_point` +
    `writer(…)`) carries no paren after the name and is invisible to it. Measured
    on a two-write `_assess_source`, that pin stayed GREEN — a false PASS on the
    exact shape it exists to refuse, which is the batch shape `_DECLARED_EXCLUDED`
    names (`_ingest`, `_checkpoint`: one verdict cannot cover N writes).

    So the count is DERIVED ON THE REFERENCE, the rule this file already states
    for relays (`_relays_to_the_chokepoint` above): a `Call` counts when its func
    is an `Attribute` naming it, a bare `Name`, a `Name` bound to it by assignment
    (resolved to a FIXED POINT, so `w = chokepoint; w2 = w; w2(…)` counts), or the
    string spelling `getattr(x, "<name>")(…)` — the idiom this repo actually uses.

    A func the resolver cannot NAME AT ALL — `DOORS["p"](…)`, `getattr(self,
    n)(…)`, an inline `functools.partial(self._create_point)(…)` — is COUNTED as a
    write rather than skipped (#14891 review round 11, F1: measured, those five
    shapes left this helper returning `[46]`, GREEN on a two-write door). Counting
    an unnameable func is over-inclusion, the same deliberate failure direction the
    relay predicate above states: a loud RED is recoverable, a silent skip is not.

    ⛔ STATED LIMIT, ENUMERATED AND MEASURED — not "partial/closure" broadly
    (#14891 review round 11: the previous sentence named a partial and a
    module-level re-export, the first of which is now COUNTED and the second of
    which is vacuous for a helper this pin only ever hands ONE method body). What
    is still NOT derived is a reference bound to a NAME by a construct this loop
    does not follow — `for w in [self._create_point]: w(…)`, a conditional binding
    (`w = self._create_point if flag else other`), a parameter that RECEIVES the
    reference from its caller, and a closure built in another function — plus two
    measured shapes that are NOT name bindings at all: a BOUND partial
    (`writer = functools.partial(self._create_point)` then `writer(…)`, whose func
    is an ordinary `Name` the alias loop cannot tie to a `partial`) and a second
    write performed by a CALLEE `_assess_source` invokes, which no helper handed
    one method body can see. The first four are a name-binding analysis over the
    call graph; the last two are a cross-body analysis. Both are measured, not
    guessed (#14891 review round 12, observations 2-3).

    Over-inclusion is the failure direction everywhere it is AFFORDABLE — an
    unnameable func counts, a called alias counts. It is deliberately NOT spent on
    an ordinary `Name` (which would count every unrelated call in the body) and not
    on a bound-but-never-called alias, which this helper does not count.
    """
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(source))
    aliases: set[str] = set()

    def _is_getattr_string(expr) -> bool:
        """`getattr(x, "<name>")` — the string spelling of the reference."""
        if not isinstance(expr, ast.Call):
            return False
        if not (isinstance(expr.func, ast.Name) and expr.func.id == "getattr"):
            return False
        return any(isinstance(arg, ast.Constant) and arg.value == name
                   for arg in expr.args[1:2])

    def _resolves(expr) -> bool:
        if isinstance(expr, ast.Attribute):
            return expr.attr == name
        if isinstance(expr, ast.Name):
            return expr.id == name or expr.id in aliases
        # `getattr(x, "<name>")(…)`: the func is itself a Call.
        return _is_getattr_string(expr)

    def _bound_names(target, value) -> set[str]:
        """The names `target = value` binds to the reference.

        Covers the UNPACK form (`w, = (self._create_point,)`) positionally, which
        is one of the shapes measured GREEN before round 11.
        """
        if isinstance(target, ast.Name):
            return {target.id} if _resolves(value) else set()
        if (isinstance(target, (ast.Tuple, ast.List))
                and isinstance(value, (ast.Tuple, ast.List))):
            found: set[str] = set()
            for sub_target, sub_value in zip(target.elts, value.elts,
                                             strict=False):
                found |= _bound_names(sub_target, sub_value)
            return found
        return set()

    def _unnameable(expr) -> bool:
        """A func this resolver cannot NAME at all — counted as a write."""
        return not isinstance(expr, (ast.Attribute, ast.Name))

    # Fixed point over bindings — assignments, annotations, the walrus and the
    # unpack form — so a chain is resolved however late each hop is defined.
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.NamedExpr):
                pairs = [(node.target, node.value)]
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (node.targets if isinstance(node, ast.Assign)
                           else [node.target])
                pairs = [(target, node.value) for target in targets]
            else:
                continue
            for target, value in pairs:
                for bound in _bound_names(target, value):
                    if bound not in aliases:
                        aliases.add(bound)
                        changed = True

    return [node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (_resolves(node.func) or _unnameable(node.func))]


def test_the_one_write_pin_counts_the_shapes_it_cannot_name():
    """MUTANT: an unnameable func must COUNT, and an ordinary call must not.

    #14891 review round 11 (F1) measured FIVE spellings that a second write can
    take which left `_calls_by_reference` returning ONE line — the pin GREEN on a
    two-write door, the exact false PASS it exists to refuse. Each snippet below is
    a second write the runtime serves identically; the first five must count and
    the last two must NOT, or the over-inclusion that closes the hole would have
    turned the pin into "this method calls anything" — a pin that reds for the
    wrong reason and gets loosened.
    """
    from textwrap import dedent

    counted = {
        "dispatch_table": '''
            T = {"p": self._create_point}
            T["p"](self, payload)
        ''',
        "getattr_non_literal": '''
            getattr(self, _which())(self, payload)
        ''',
        "inline_partial": '''
            functools.partial(self._create_point)(self, payload)
        ''',
        "unpack": '''
            w, = (self._create_point,)
            w(self, payload)
        ''',
        "walrus": '''
            (w := self._create_point)(self, payload)
        ''',
    }
    for label, body in counted.items():
        assert _calls_by_reference(dedent(body), "_create_point"), (
            f"`{label}` writes a Point through an alias of `_create_point` and the "
            "pin does not count it — a second write behind one published verdict "
            "is the batch shape `_DECLARED_EXCLUDED` refuses (#14891 review F1)")

    not_counted = {
        "sibling_method": 'self._update_point(tx, payload)',
        "ordinary_call": 'helper(payload)',
    }
    for label, body in not_counted.items():
        assert not _calls_by_reference(dedent(body), "_create_point"), (
            f"`{label}` is not a write of `_create_point` but the pin counts it — "
            "over-inclusion here would red the one-write pin for unrelated "
            "reasons and invite loosening it (#14891 review round 11)")


def _quota_gated_call_sites(source: str | None = None):
    """Every `_quota_gated(...)` call, as (owner, callee, truth).

    ⛔ THE SCAN MUST BE TOTAL (#14891 review round 9, P1). The predicate used to
    demand a POSITIONAL callee on a bare `_quota_gated(...)` name, so THREE
    spellings were never RECORDED at all — the callee passed as `fn=`, the wrapper
    aliased (`_qg = _quota_gated`), and the wrapper reached as an attribute
    (`_server._quota_gated(...)`) — and a site that is never recorded is invisible
    to properties 0-4 alike, INCLUDING the exclusion pin. Measured: a
    `_quota_gated(fn=sdk._create_point, …)` door with no proof row left
    `test_every_door_that_writes_a_point_through_the_chokepoint_declares_it`
    GREEN. A scan that can SKIP a site is not a guard, so every call whose func
    resolves to the wrapper is recorded, and a gated call whose callee cannot be
    attributed is recorded with `callee=None` — which property 0 REDS.

    ⛔ …AND THE *FUNC* SIDE HAD THE SAME ASYMMETRY (#14891 review round 10, F2).
    An unattributable CALLEE was recorded as `None` so property 0 red it, but an
    unattributable FUNC was dropped in silence — the same fail-open, one layer in.
    Measured against the shipped helper, FOUR spellings of a gated call produced
    no row and no red: the wrapper through TWO alias hops (`_a = _quota_gated` /
    `_b = _a` / `_b(…)`), the wrapper as a DEFAULT ARGUMENT (`def f(sdk,
    gate=_quota_gated)`), a dispatch TABLE (`DOORS = {"qg": _quota_gated}` /
    `DOORS["qg"](…)`) and `getattr(self, "_quota_gated")(…)`. Closing them is the
    delta's own rule applied to `func`: aliases resolve to a FIXED POINT,
    default-argument bindings are resolved per scope, and a call whose func cannot
    be named AT ALL is recorded with `callee=None` rather than skipped. Property 0
    then reds it — over-inclusiveness records a site that has to be graded (a loud
    RED), which is the deliberate failure direction.

    ⛔ STATED LIMIT, so this is not read as omniscience. What is still NOT
    recorded is the NAME-BINDING family — a wrapper reached through a binding this
    scan does not follow: `for g in [_quota_gated]: g(…)`, `g, = (_quota_gated,)`,
    `g = _quota_gated if flag else other`, or `p = functools.partial(_quota_gated)`
    then `p(…)`. (A `functools.partial(_quota_gated)(…)` called INLINE is
    recorded — its func is a Call, which `callee=None` now reds — so the gap is
    the BOUND form, not the module-level one.) These are statically visible but
    are not a call through a name the resolver knows, so closing them is a
    name-binding analysis, not a longer matcher. The deliberate failure direction
    is still over-inclusion: a recorded site is a loud RED, a skipped one is silent.

    `source` is injectable so the totality of the scan can be graded on synthetic
    spellings, not only on the tree that happens to exist today.
    """
    import ast
    from pathlib import Path

    if source is None:
        from tortoise import mcp_server

        source = Path(inspect.getsourcefile(mcp_server)).read_text()
    tree = ast.parse(source)
    sites = []

    def _name(expr):
        if isinstance(expr, ast.Attribute):
            return expr.attr
        if isinstance(expr, ast.Name):
            return expr.id
        return None

    def _getattr_const(expr):
        """`getattr(x, "<literal>")` → the literal; anything else → None."""
        if not isinstance(expr, ast.Call):
            return None
        if not (isinstance(expr.func, ast.Name) and expr.func.id == "getattr"):
            return None
        for arg in expr.args[1:2]:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                return arg.value
        return None

    def _is_wrapper_ref(expr, names):
        """A REFERENCE to the wrapper, in any spelling the AST can resolve."""
        name = _name(expr)
        if name is not None:
            return name in names
        # The string spelling `getattr(x, "_quota_gated")` — an idiom this repo
        # uses (`cypher_guard.py`), and the same reference.
        return _getattr_const(expr) in names

    def _param_aliases(fn, names):
        """Names the wrapper is bound to by a DEFAULT ARGUMENT of `fn`.

        `def _f(sdk, gate=_quota_gated)` makes `gate(…)` a gated call. Scoped to
        this function on purpose: the binding does not escape it.
        """
        extra = set()
        args = fn.args
        positional = list(getattr(args, "posonlyargs", [])) + list(args.args)
        bound = positional[len(positional) - len(args.defaults):]
        for arg, default in zip(bound, args.defaults, strict=True):
            if _is_wrapper_ref(default, names):
                extra.add(arg.arg)
        # `kw_defaults` carries one slot per kwonly arg (None when it has no
        # default), so the two run in lockstep.
        for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
            if default is not None and _is_wrapper_ref(default, names):
                extra.add(arg.arg)
        return extra

    # `_qg = _quota_gated` makes `_qg(…)` a gated call too. Resolved over the
    # whole module on purpose: OVER-inclusiveness records a site that then has to
    # be graded (a loud RED), while the alternative — missing it — is the silent
    # skip this function exists to abolish. To a FIXED POINT, so a chain of
    # bindings (`_a = _quota_gated` / `_b = _a`) resolves too (#14891 review F2).
    wrapper_names = {"_quota_gated"}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            if not _is_wrapper_ref(getattr(node, "value", None), wrapper_names):
                continue
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in wrapper_names:
                    wrapper_names.add(target.id)
                    changed = True

    def _visit(node, owner, names):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit(child, child.name, names | _param_aliases(child, names))
                continue
            if isinstance(child, ast.Call):
                if _is_wrapper_ref(child.func, names):
                    callee = _name(child.args[0]) if child.args else None
                    if callee is None:
                        for kw in child.keywords:
                            if kw.arg == "fn":
                                callee = _name(kw.value)
                    truth = None
                    for kw in child.keywords:
                        if kw.arg == "truth_carried":
                            truth = (kw.value.id if isinstance(kw.value, ast.Name)
                                     else repr(getattr(kw.value, "value", None)))
                    sites.append((owner, callee, truth))
                elif _name(child.func) is None:
                    # ⛔ AN UNNAMEABLE FUNC IS NOT "NOT THE WRAPPER" (#14891 review
                    #    F2). `DOORS["qg"](…)` and `getattr(self, x)(…)` are
                    #    exactly the shapes this cannot name — dropping them was
                    #    the silent skip, so they are RECORDED with `callee=None`
                    #    and property 0 reds them.
                    sites.append((owner, None, None))
            _visit(child, owner, names)

    _visit(tree, "<module>", wrapper_names)
    return sites


def test_the_door_scan_itself_is_TOTAL_across_every_spelling_of_a_gated_call():
    """MUTANT: a scan that SKIPS a spelling is a guard with a hole (#14891 P1).

    Properties 0-4 can only grade what this scanner RECORDS, so the scanner's own
    totality is graded here rather than assumed. Each snippet below is a call the
    runtime serves identically; the earlier predicate — a bare `_quota_gated(...)`
    name with a POSITIONAL callee — recorded FIVE of the nine below (`_direct`,
    `_keyword`, `_aliased`, `_attribute`, `_unattributable`) and let the other four
    pass every property in silence.

    ⛔ THE FUNC SIDE IS GRADED TOO (#14891 review round 10, F2). The first cut of
    this arm asserted set-equality over five hand-picked shapes and could not
    discover a SIXTH — measured, FOUR more spellings produced no row and no red:
    the wrapper through two alias hops, the wrapper as a default argument, a
    dispatch table, and `getattr`. An arm that enumerates its own cases is only as
    complete as the list; the four below are the ones that were actually dropped,
    and each reds on the predicate this file shipped at `027142ab`.
    """
    from textwrap import dedent

    synthetic = dedent('''
        DOORS = {"qg": _quota_gated}

        def _direct(sdk):
            return _quota_gated(sdk._create_point, "points", truth_carried=True)

        def _keyword(sdk):
            return _quota_gated(fn=sdk._create_point, resource="points")

        def _aliased(sdk):
            _qg = _quota_gated
            return _qg(sdk._create_point, "points")

        def _attribute(sdk):
            return _server._quota_gated(sdk._create_point, "points")

        def _unattributable(sdk):
            return _quota_gated(pick("_create_point"), "points")

        def _two_hop(sdk):
            _a = _quota_gated
            _b = _a
            return _b(sdk._create_point, "points")

        def _default_arg(sdk, gate=_quota_gated):
            return gate(sdk._create_point, "points")

        def _dispatch(sdk):
            return DOORS["qg"](sdk._create_point, "points")

        def _getattr_dispatch(sdk):
            return getattr(_server, "_quota_gated")(sdk._create_point, "points")
    ''')
    sites = _quota_gated_call_sites(synthetic)
    by_owner = {(owner, callee) for owner, callee, _truth in sites}
    assert by_owner == {
        ("_direct", "_create_point"),
        ("_keyword", "_create_point"),
        ("_aliased", "_create_point"),
        ("_attribute", "_create_point"),
        # Recorded with callee=None, NOT dropped: property 0 then REDS it.
        ("_unattributable", None),
        # …and the four spellings the scan used to SKIP in silence (#14891 F2).
        ("_two_hop", "_create_point"),
        ("_default_arg", "_create_point"),
        ("_dispatch", None),
        ("_getattr_dispatch", "_create_point"),
    }, (
        "the `_quota_gated` scan is not total — a spelling it does not record is "
        f"a door every property below passes in silence (#14891 P1): {sorted(by_owner)}")
    assert {owner for owner, _callee, _truth in sites} == {
        "_direct", "_keyword", "_aliased", "_attribute", "_unattributable",
        "_two_hop", "_default_arg", "_dispatch", "_getattr_dispatch"}, (
        "the scan must attribute each site to its OWN function, or the proof row "
        "it is compared against names the wrong door")


def test_every_door_that_writes_a_point_through_the_chokepoint_declares_it():
    """The ENUMERATION (#13829's fourth checklist row), as a guard rather than prose.

    The reported defect was not a wrong mechanism — it was a correct mechanism
    left behind by a CONSOLIDATION: the door that declared it left `tools/list`
    and its replacement did not inherit the declaration. A prose enumeration in a
    PR body cannot see that happen again; this can.

    Reddens on: dropping `truth_carried` from the `create_entity` site (the
    regression #13829 is about), opting in a NEW point-writing door without a
    proof row, or declaring it on a door that reaches no chokepoint at all.
    """
    sites = _quota_gated_call_sites()
    assert sites, "the `_quota_gated` scan found no call sites — the scanner broke"

    # 0. … and the SCAN itself must not be FAIL-OPEN (#14891 review F1). A site
    #    whose callee the scanner cannot NAME — a call expression instead of a
    #    `_get_org_sdk().<method>` attribute, or a name the SDK does not carry —
    #    classified as "reaches no chokepoint" and was skipped by EVERY property
    #    below, including the exclusion pin: a new point-writing door could be
    #    opted in with no proof row and stay green. Measured at the head this was
    #    written on: appending `_quota_gated(_pick_callee("_create_point"), …)` was
    #    GREEN, the byte-identical site in attribute form RED. So it is graded.
    from tortoise.sdk import TortoiseSDK

    unresolvable = sorted(((owner, callee) for owner, callee, truth in sites
                           if getattr(TortoiseSDK, callee or "", None) is None),
                          key=lambda row: (row[0] or "", row[1] or ""))
    # ⛔ THE DIAGNOSTIC MUST NAME THE SIDE THAT IS ACTUALLY NAMELESS (#14891
    #    review round 11, F2). A `callee=None` row has TWO causes — an unnameable
    #    CALLEE (the gate is passed a call expression) and an unnameable FUNC (the
    #    wrapper reached as `DOORS["qg"](…)`) — and telling the author to
    #    "re-spell the callee" is wrong-side advice for the second: the callee is
    #    already correct there. Both sides are named, because the tuple does not
    #    carry which one it was.
    _nameless_func = any(callee is None for _owner, callee in unresolvable)
    _remedy = (
        "The scan could not name the FUNC being gated (`DOORS['qg'](…)`, "
        "`getattr(x, y)(…)`, an inline `functools.partial(…)(…)`) and/or the "
        "CALLEE (a call expression where `sdk.<method>` belongs). Spell the "
        "wrapper as `_quota_gated(…)` or a direct alias of it, AND the callee as "
        "`_get_org_sdk().<method>` (or `sdk.<method>`)."
        if _nameless_func else
        "Spell the callee as `_get_org_sdk().<method>` (or `sdk.<method>`) so "
        "the derivation can read it.")
    assert not unresolvable, (
        f"{unresolvable} name a callee this scan cannot RESOLVE to a "
        "`TortoiseSDK` method, so it cannot tell whether the door writes a Point "
        "through the chokepoint — and an ungraded door passes every property "
        f"below. {_remedy} (#14891 review F1/F2).")

    # 1. Every point-writing door declares it — or is EXCLUDED by name, with the
    #    reason the declaration would be a bypass.
    undeclared = sorted(
        (owner, callee) for owner, callee, truth in sites
        if _relays_to_the_chokepoint(callee) and truth is None
        and (owner, callee) not in _DECLARED_EXCLUDED)
    assert not undeclared, (
        f"{undeclared} gate a Point write through the chokepoint without "
        "declaring `truth_carried`: an over-cap derived cache refuses the "
        "RECORD's write on that path (#13829). Declare it with the proof, or "
        "route the write through a door that does — or, if one published "
        "verdict cannot cover the write it gates, add an explicit "
        "`_DECLARED_EXCLUDED` row carrying that reason.")

    # 2. … and nothing else does (no over-declaration, which would leave the
    #    cache both unrefused and uncapped).
    over = sorted((owner, callee) for owner, callee, truth in sites
                  if truth is not None
                  and not _relays_to_the_chokepoint(callee))
    assert not over, (
        f"{over} declare `truth_carried` but reach no Point-writing chokepoint: "
        "nothing on their path consumes `cache_fold_denial`, so the derived "
        "store would grow unbounded on what may be the write's only durable "
        "copy (#13829)")

    # 3. The declared VALUE is pinned too: `create_entity` must declare a
    #    CALLABLE (a literal `True` would flip its other four arms), and the
    #    single-write doors a literal.
    declared = {(owner, callee): truth for owner, callee, truth in sites
                if truth is not None}
    assert declared == _DECLARING_SITES, (
        "the set of truth-carried call sites moved. If that is deliberate, add "
        f"the row AND its proof here: expected {_DECLARING_SITES}, found "
        f"{declared}")

    # 4. The EXCLUSION table is pinned in BOTH directions: its rows must be ones
    #    the derivation finds (a stale row reds, it does not linger), it must
    #    cover every derived relay that declares nothing (a batch door cannot be
    #    parked silently), and every row must actually STATE its reason.
    derived_excluded = {(owner, callee) for owner, callee, truth in sites
                        if _relays_to_the_chokepoint(callee) and truth is None}
    assert derived_excluded == set(_DECLARED_EXCLUDED), (
        "the declared-excluded set moved: a door that relays to the chokepoint "
        "either declares `truth_carried` (and belongs in `_DECLARING_SITES`) or "
        f"is excluded with its reason here: expected {sorted(_DECLARED_EXCLUDED)}, "
        f"found {sorted(derived_excluded)}")
    assert all(_DECLARED_EXCLUDED.values()), (
        "an exclusion row must say WHY the declaration would be a bypass — a "
        "bare row is how a cap bypass becomes folklore (#13829)")


def test_the_container_predicate_partitions_the_six_arms():
    """All six canonical arms carry truth (#16385 Slice 2); unknown arms stay False.

    Reddens on: a predicate that drops any canonical arm (`point`, `diary`,
    `subject`, `object`, `event`, `document`), or a literal `True` that opts
    unrecognised / empty `type=` values into a published denial verdict.
    """
    from tortoise.mcp_server import _container_truth_carried

    for declared_type in ("point", "diary", " Point ", "DIARY",
                          "subject", "object", "event", "document",
                          " Subject ", "OBJECT", "Event", "DOCUMENT"):
        assert _container_truth_carried((declared_type, "text"), {}) is True, (
            f"type={declared_type!r} is a record-first canonical arm and must be served")
    for declared_type in ("pointKind", "bogus", "", None):
        assert _container_truth_carried((declared_type, "text"), {}) is False, (
            f"type={declared_type!r} is not a canonical entity arm and must stay fail-closed (#13829)")
    # No positional argument at all is not a valid entity write either.
    assert _container_truth_carried((), {}) is False


def test_the_container_predicate_reads_the_content_not_the_rendering():
    """The predicate must read `type` by `_type_text`'s rule, not by `str()`.

    Content determines which arm `create_entity` actually dispatches to; a `str`
    subclass whose `__str__`/`strip`/`lower` lies must never flip an unknown arm
    to truth-carried or over-block a canonical arm (#14891 F1, #11825 cycle 12).
    """
    from tortoise import mcp_server, sdk
    from tortoise.mcp_server import _container_truth_carried

    class _RendersPoint(str):
        """Content `unknown`, rendering `point` — must stay False."""

        def __str__(self):
            return "point"

    class _RendersUnknown(str):
        """Content `point`/`subject`, rendering `unknown` — must stay True."""

        def __str__(self):
            return "unknown"

    class _LieStrip(str):
        """A `strip`/`lower` override: virtual dispatch must be ignored."""

        def strip(self, *args, **kwargs):
            return "unknown"

        def lower(self):
            return "unknown"

    unknown_arm = _RendersPoint("unknown")
    point_arm = _RendersUnknown("point")
    subject_arm = _RendersUnknown("subject")

    assert _container_truth_carried((unknown_arm, "text"), {}) is False
    assert _container_truth_carried((point_arm, "text"), {}) is True
    assert _container_truth_carried((subject_arm, "text"), {}) is True

    assert _container_truth_carried((_LieStrip("unknown"), "text"), {}) is False
    assert _container_truth_carried((_LieStrip("object"), "text"), {}) is True
    assert _container_truth_carried((_LieStrip("point"), "text"), {}) is True

    # The agreement control: ONE rule for both sides of the seam.
    for value in (unknown_arm, point_arm, subject_arm,
                  _LieStrip("unknown"), _LieStrip("object"), _LieStrip("point"),
                  "point", " Point ", "DIARY", "subject", "object", "event",
                  "document", "bogus", "", None, 5):
        expected = sdk._type_text(value) in mcp_server._TRUTH_CARRIED_ENTITY_TYPES
        assert _container_truth_carried((value, "text"), {}) is expected, (
            f"type={value!r}: the predicate answered differently from "
            "`sdk._type_text` (#14891 F1, #11825 cycle 12)")


def test_the_canonical_door_hands_the_gate_the_arm_it_was_given(monkeypatch):
    """BEHAVIOURAL: what the gate is actually told, per `type=` (#13829 / #16385)."""
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    seen = []

    def _record(resource="points", *, truth_carried=False):
        seen.append(truth_carried)

    class _StubSDK:
        def create_entity(self, type, name, **props):
            return {"node": {"id": "stub-node", "type": type}, "nudges": []}

    monkeypatch.setattr(mcp_server, "_enforce_quota", _record)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _StubSDK())
    monkeypatch.setattr(mcp_server, "_maybe_onboarding_auto_complete",
                        lambda **_kw: None)

    token = _transport_mode.set("stdio")
    try:
        mcp_server.tortoise_create_entity("point", "a claim")
        mcp_server.tortoise_create_entity("diary", "an entry",
                                          props={"authoredBy": "agent"})
        mcp_server.tortoise_create_entity(
            "subject", "a subject", props={"subjectKind": "core:agent"})
        mcp_server.tortoise_create_entity(
            "object", "an object", props={"objectKind": "core:product"})
        mcp_server.tortoise_create_entity(
            "event", "an event", props={"eventKind": "core:meeting"})
        mcp_server.tortoise_create_entity(
            "document", "a doc", props={"documentKind": "note"})
        mcp_server.tortoise_create_entity("bogus", "not an entity arm")
    finally:
        _transport_mode.reset(token)

    assert seen == [True, True, True, True, True, True, False], (
        "the gate was told the wrong thing about an arm: all 6 canonical entity "
        "arms must be truth-carried and unrecognized arms must stay False — "
        f"got {seen!r} (#13829 / #16385)")


def test_the_arms_relay_to_the_writer_the_declaration_rests_on():
    """The RELAY, pinned — the declaration's proof is not restated, it is shared.

    `create_entity(type="point"|"diary")` is only truth-carried because it reaches
    `TortoiseSDK._create_point`, the method whose journal-first ordering and
    `cache_fold_denial` consumption are pinned by sections 2 and 4 of this file.

    Reddens on: renaming the relay target (the arm would then reach a writer whose
    proof this file does not hold), or the arm growing its OWN point write beside
    the relay — the arm's source below the docstring must carry no `CREATE (`.

    ⚠️ STATED LIMIT (#14891 review F1): the substring assertion cannot see a
    re-implementation that STILL calls `self._create_point(`. It pins the relay and
    the absence of an inline `CREATE (`; "the arm cannot duplicate the writer" is
    not something a source-text test can prove, so it is not claimed.
    """
    from tortoise.sdk import TortoiseSDK

    source = inspect.getsource(TortoiseSDK._absorbed_point_write)
    body = source.split('"""', 2)[-1]  # drop the docstring, keep the code
    assert "self._create_point(" in body, (
        "the `point`/`diary` arms no longer relay to `_create_point` — the "
        "`truth_carried` declaration on `tortoise_create_entity` rests on THAT "
        "writer's proof and cannot outlive it (#13829)")
    assert "CREATE (" not in body, (
        "the arm carries its own inline graph write beside the relay: the "
        "declaration's proof is `_create_point`'s, and a second write here "
        "would spend the verdict somewhere this file does not pin (#13829)")


def test_a_refused_arm_does_not_leave_the_verdict_set(journal_sdk):
    """A raise from a truth-carried arm must still SPEND the verdict (#13829).

    `create_entity(type="diary")` refuses a missing `authoredBy` before anything
    is written. Under a published verdict — which the container now publishes for
    that arm — the raise would leave the denial set for the NEXT fold in this
    context to consume: the same "publish without a guaranteed consumer" edge PR
    #13835 closed on `_create_point`'s bare dedup and #7819 temporal arms, reached
    from the container instead.

    Mutant this reddens on: delete `_discard_published_cache_fold_denial()` from
    the guard — the refusal still raises (pre-existing behaviour) and only the
    leak shows.
    """
    sdk, _events = journal_sdk
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    with pytest.raises(ValueError, match="requires authoredBy"):
        sdk.create_entity("diary", "an unattributable entry")

    assert cache_fold_denial() is None, (
        "a REFUSED container arm returned without spending the published "
        "verdict: the next fold in this context is denied a cache write nobody "
        "capped (#13829)")


def test_a_raise_ABOVE_the_arm_does_not_leave_the_verdict_set(journal_sdk):
    """The SAME edge, reached by a raise the arm never sees (#14891 review F2).

    The declaration `mcp_server._container_truth_carried` makes is per CALL, and
    `create_entity` validates BEFORE it dispatches to the `point`/`diary` arm:
    `_validate_extracted_from` refuses a non-str `extractedFrom` (`props` is a
    documented caller prop on this door and `_reject_server_managed_props` does
    not touch it), and the `_server_id` flatten guard refuses the nested-props
    form. Both raise with the published verdict still SET.

    The direct-SDK path is where this is observable (there is no `_enforce_quota`
    door-entry clear in between) and it is the path this file's section 5 already
    drives — which is why the guard belongs on `create_entity`, the unit the
    declaration is made for, not on the arm.

    Mutant this reddens on: move the discard back into `_absorbed_point_write` (or
    delete it) — the `extractedFrom` refusal still raises, and only the leak shows.
    """
    sdk, _events = journal_sdk
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    with pytest.raises(ValueError, match="extractedFrom"):
        sdk.create_entity("point", "a claim", extractedFrom=123)

    assert cache_fold_denial() is None, (
        "a `point` write REFUSED above the arm (bad `extractedFrom`) left the "
        "published verdict set: the next fold in this context is denied a cache "
        "write nobody capped (#13829)")

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)
    with pytest.raises(ValueError, match="_server_id"):
        # The NESTED-props form, which `_coerce_props` flattens into `props` — the
        # bypass the guard exists for (a keyword-bound `_server_id` is the
        # explicit param and is not refused here).
        sdk.create_entity("diary", "an entry",
                          props={"_server_id": "srv-1", "authoredBy": "agent"})

    assert cache_fold_denial() is None, (
        "the `_server_id` flatten refusal — which runs BEFORE the arm — left the "
        "published verdict set (#13829, #14891 review F2)")


def test_every_literal_declared_door_hands_the_gate_that_declaration(monkeypatch):
    """The two relay doors' declaration is only real if the DOOR passes it.

    #14891 review F1 named them as writing a Point through the chokepoint while
    declaring nothing; a `truth_carried=True` in `mcp_server` is what fixes that,
    and a value nobody passes is a comment. This drives both doors with the gate
    and the SDK doubled and reads what the gate was told.

    Reddens on: dropping `truth_carried=True` from either `_quota_gated` call.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    seen = []

    def _record(resource="points", *, truth_carried=False):
        seen.append(truth_carried)

    class _StubSDK:
        def _diary_write(self, *args, **kwargs):
            return {"id": "stub-diary"}

        def _assess_source(self, *args, **kwargs):
            return {"id": "stub-assessment"}

    monkeypatch.setattr(mcp_server, "_enforce_quota", _record)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _StubSDK())

    token = _transport_mode.set("stdio")
    try:
        mcp_server.tortoise_diary_write("agent", "an entry")
        mcp_server.tortoise_assess_source(
            "https://example.com", "agent", 0.5, "a rationale")
    finally:
        _transport_mode.reset(token)

    assert seen == [True, True], (
        "a door whose write relays to `_create_point` did not declare it "
        f"truth-carried, so an over-cap tenant's record write is refused at the "
        f"door (#13829) — gate saw {seen!r}")


# ── 7. the verdict is spent by EVERY unit a declaring door calls ────────────


def test_a_refused_assess_source_does_not_leave_the_verdict_set(journal_sdk):
    """The SAME edge on the THIRD declaring door (#14891 review F3).

    The guard this file pins for `create_entity` (`_spends_the_verdict`) was
    wired for that ONE unit, while the declaration is made by THREE doors:
    `_container_truth_carried` (→ `create_entity`), `tortoise_diary_write`
    (→ `_diary_write`) and `tortoise_assess_source` (→ `_assess_source`).

    `_assess_source` is the one that VALIDATES before it writes: `score` must be
    numeric, `score` must be in [0, 1], and `rationale`/`assessor`/`url` must be
    non-blank — all five raises sit ABOVE `_create_point`, the only consumer of
    the published verdict. So an over-cap tenant whose call was merely malformed
    (a widget sending 2.0 as a "score of 2/2") got a `ValueError` AND left the
    denial set: the next fold in this context skipped a cache write nobody
    capped, and the decline was recorded for a dimension that call never reached.

    Direct-SDK path, like the sibling tests above: there is no `_enforce_quota`
    door-entry clear in between, which is exactly why the leak is observable.

    Mutant this reddens on: drop `_assess_source` from
    `_SPENDS_THE_VERDICT_UNITS_13829` — the raise still happens (pre-existing),
    and only the leak shows.
    """
    sdk, _events = journal_sdk
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    with pytest.raises(ValueError, match="score must be in"):
        sdk._assess_source("https://example.test/capped", "assessor-1", 2.0,
                           "a rationale")

    assert cache_fold_denial() is None, (
        "a REFUSED `_assess_source` (score out of [0, 1]) returned with the "
        "published verdict still set: the next fold in this context is denied a "
        "cache write nobody capped (#13829 / #14891 review F3)")


def test_assess_source_has_one_write_one_consumer_and_the_sweep_is_not_a_consumer():
    """`_assess_source` heads the row above: ONE write, ONE consumer, and the
    `outdated` sweep reaches no consumer at all.

    ⛔ THIS ROW HAS NOW CARRIED THREE VERSIONS OF ITS REASON, and the first two
    were false (#14891 review rounds 5-7). (1) *"the rows it marks `outdated` are
    UPDATES, not folds, so they neither publish nor consume a verdict"* — an
    UPDATE **does** consume: `_update_point` takes the published verdict at its
    top (`sdk.py:23495`, #13835). (2) *"the sweep's consumer would spend the
    verdict the fold above it needs"* — the sweep has NO consumer: the verdict is
    spent inside `_create_point` (`sdk.py:62409`), and the sweep that follows is a
    raw projection `SET p.outdated = true` (`sdk.py:62429`) plus
    `_emit_event`/`_mark_dirty`/`_invalidate_*`.

    What is actually TRUE, and what a future lane would break by "tidying" this
    door, is the shape graded here — so it is graded rather than written down a
    third time: exactly ONE `_create_point` call (one published verdict, one
    consumer), the sweep never reaching `_update_point`, and `_update_point` still
    consuming (which is why the sweep cannot be routed through it).

    Reddens on: a SECOND reference-derived `_create_point` call in `_assess_source`
    — including one bound an alias hop away (`writer = self._create_point` +
    `writer(…)`), which the old substring count was blind to (the
    `_checkpoint`/`_ingest` batch shape — one verdict cannot cover N writes) —
    routing the sweep through a `_update_point` call, or a `_update_point` that
    stops taking the published verdict.
    """
    from tortoise.sdk import TortoiseSDK

    source = inspect.getsource(TortoiseSDK._assess_source)
    # ⛔ DERIVED ON THE REFERENCE, NOT ON ONE SPELLING (#14891 review F1). The
    #    previous pin was `source.count("self._create_point(")`, which grades the
    #    paren-after-the-name spelling only: a second write bound one hop away
    #    (`writer = self._create_point` + `writer(…)`) was invisible to it, so the
    #    pin went GREEN on a two-write door — the batch shape `_DECLARED_EXCLUDED`
    #    exists to refuse. `_calls_by_reference` resolves the reference (and alias
    #    chains) instead, so the count it grades is the number of WRITES.
    writes = _calls_by_reference(source, "_create_point")
    assert len(writes) == 1, (
        f"`_assess_source` writes a Point {len(writes)} times (resolved calls at "
        f"METHOD-RELATIVE line(s) {writes}, not `sdk.py` line numbers), and the "
        "declaration above it is ONE published "
        "verdict for ONE consumer — N writes behind one verdict is the batch "
        "shape `_DECLARED_EXCLUDED` refuses (#14891 review F2)")
    assert not _calls_by_reference(source, "_update_point"), (
        "`_assess_source` reaches `_update_point`, which TAKES the published "
        "verdict at its top (`sdk.py:23495`) — so the `outdated` sweep would be a "
        "second consumer of a verdict its Point write already spent (#14891 "
        "review rounds 5-7)")

    # …and the fact that makes the sweep's route load-bearing, graded rather than
    # asserted in prose: an UPDATE really does consume. Without this the assertion
    # above would be pinning an absence nobody can see the reason for.
    update_source = inspect.getsource(TortoiseSDK._update_point)
    assert "_published_cache_fold_denial()" in update_source, (
        "`_update_point` no longer takes the published verdict, so 'an UPDATE "
        "consumes' — the half of #14891 review F2 that made the door's original "
        "sentence false — no longer holds: re-derive these pins instead of "
        "loosening them")


def test_every_declaring_door_s_unit_spends_the_verdict():
    """The UNIT SET is DERIVED from `_DECLARING_SITES`, not a second list.

    #14891 review F4: the first cut of this test iterated a hand-written triple,
    while `_DECLARING_SITES` — twenty lines above it in this same file — already
    carries the authoritative door → callee rows. The two disagreed (the guard
    omitted `_create_point`, the callee of the `tortoise_create_point` #3883
    shim, which still declares and still validates before its fold), and this
    test stayed GREEN about it: a false PASS of exactly the class the table was
    added to prevent. So the expected set is now READ from that table.

    Mutants this reddens on: drop any declaring unit from
    `_SPENDS_THE_VERDICT_UNITS_13829` (e.g. `_create_point`, which is how F4
    shipped), ADD a unit no declaring row reaches (the guard would hold a duty
    nobody declared), or wrap a `_DECLARED_EXCLUDED` callee, whose doors publish
    nothing for it to spend.
    """
    from tortoise.sdk import _SPENDS_THE_VERDICT_UNITS_13829, TortoiseSDK

    declared_units = {callee for _door, callee in _DECLARING_SITES}
    guarded = set(_SPENDS_THE_VERDICT_UNITS_13829)

    missing = declared_units - guarded
    assert not missing, (
        f"declaring door(s) reach {sorted(missing)!r}, which the verdict guard does "
        f"NOT wrap: a raise above that unit's fold leaves the published verdict "
        f"set and the next fold in this context skips a cache write nobody capped "
        f"(#13829 / #14891 review F4)")

    excluded = {callee for _door, callee in _DECLARED_EXCLUDED}
    assert not (guarded & excluded), (
        f"the guard wraps {sorted(guarded & excluded)!r}, which `_DECLARED_EXCLUDED` "
        f"names as a door that deliberately publishes NOTHING (one verdict cannot "
        f"cover a loop of writes) — wrapping it claims a duty it does not have")

    # ⛔ BOTH DIRECTIONS, because `missing` alone is a false PASS in the shape
    # this test exists for: a guard that wraps a unit NO declaring door reaches
    # claims a duty it does not have (it spends a verdict the door never
    # published), and the docstring's "the guard's set IS that set" was not what
    # the code asserted — an EXTRA unit passed green (#14891, the same two-lists
    # disagreement as F4, caught one round later).
    extra = guarded - declared_units
    assert not extra, (
        f"the verdict guard wraps {sorted(extra)!r}, which NO `_DECLARING_SITES` row "
        f"reaches: that unit publishes no verdict for it to spend, so the guard is "
        f"holding a duty nobody declared (and `_DECLARED_EXCLUDED` is the table for "
        f"a batch door that must publish nothing on purpose) (#13829 / #14891)")

    for unit in sorted(guarded):
        assert getattr(getattr(TortoiseSDK, unit), "__wrapped__", None) is not None, (
            f"`{unit}` is enumerated as a declaring door's unit but carries no "
            f"`_spends_the_verdict` wrapper, so a raise above its fold leaks the "
            f"published verdict (#13829)")


def test_a_refused_point_shim_does_not_leave_the_verdict_set(journal_sdk):
    """The FOURTH declaring unit, the one the first cut of the guard missed (#14891 F4).

    `tortoise_create_point`'s MCP name is retired forward (#11609) but the #3883
    shim still answers and still declares `truth_carried=True`
    (`mcp_server.py:4599` → `sdk._create_point`), and `_create_point` validates
    BEFORE its fold: `_refuse_invisible_kind`, `_refuse_unapproved_kind`,
    `_coerce_props`, `_refuse_unpaired_narrative` and the `story_arc` pairing all
    run above the journal append. A refused point write therefore leaked the
    published verdict exactly as a refused `_assess_source` did.

    Mutant this reddens on: drop `_create_point` from
    `_SPENDS_THE_VERDICT_UNITS_13829` — the refusal still raises (pre-existing
    validation) and only the leak shows.
    """
    sdk, _events = journal_sdk
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)

    with pytest.raises(ValueError):
        # `story_arc` without `story_order` (or the reverse) is an unpaired
        # narrative — refused by `_refuse_unpaired_narrative` above the fold.
        sdk._create_point("statement", "a claim", story_arc="prose")

    assert cache_fold_denial() is None, (
        "a REFUSED `_create_point` (unpaired `story_arc`) returned with the "
        "published verdict still set: the next fold in this context is denied a "
        "cache write nobody capped (#13829 / #14891 review F4)")


# ── 7. the guard must not add a name a caller can bind, nor a window it cannot
#       see (#14891 review round 3) ─────────────────────────────────────────────


def test_a_prop_named_like_the_guard_s_internals_is_still_just_a_prop(monkeypatch,
                                                                     journal_sdk):
    """The guard must add NO parameter a caller's props can collide with.

    ⛔ THE REGRESSION THIS PINS (#14891 review P1). The unit guard bound its
    original as a keyword-only default named `__original`, which is safe inside a
    class body (the compiler mangles it) and UNSAFE here: this is module scope, and
    the canonical door forwards caller data as `**props` — `mcp_server.
    tortoise_create_entity` calls `create_entity(…, **(props or {}))
    (mcp_server.py:6500)`. So `props={"__original": "v"}` bound the caller's STRING
    where the callable was expected and the door refused the write with
    `'str' object is not callable` — a write it served before the guard existed.
    The fix closes the original over in a per-call factory instead, so there is no
    parameter to collide with.

    Reddens on: restoring the default-argument binding (or any wrapper parameter a
    prop name can shadow).
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    sdk, _events = journal_sdk
    original_gate = mcp_server._enforce_quota
    monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_server, "_maybe_onboarding_auto_complete",
                        lambda **_kw: None)

    token = _transport_mode.set("stdio")
    try:
        reply = mcp_server.tortoise_create_entity(
            "point", "a claim", props={"__original": "just-a-prop"})
    finally:
        _transport_mode.reset(token)
        monkeypatch.setattr(mcp_server, "_enforce_quota", original_gate)

    assert "error" not in reply, (
        "the verdict guard added a parameter a caller's props can bind: this door "
        f"served this write before the guard existed — {reply!r} (#14891 review P1)")
    assert reply["node"]["__original"] == "just-a-prop", (
        "the prop was silently DROPPED rather than forwarded: a guard may not "
        f"change what this door stores — {reply['node']!r}")


def test_a_refusal_BETWEEN_the_gate_and_the_unit_does_not_leave_the_verdict_set(
        monkeypatch, journal_sdk):
    """The window the unit guard structurally cannot see (#14891 review P1).

    The guard wraps the door's SDK unit, so it only runs once the unit is ENTERED.
    But the verdict is published inside `quota.enforce_org_limit` — in
    `enforce_allowances` (quota.py:1545) — and that function then runs the LEGACY
    per-resource count, which refuses the call at quota.py:1674 with the verdict
    still set. The door never reaches `fn`, so no unit-level discard can fire and
    the next fold in this context is denied a cache write nobody capped. On main
    one door (`tortoise_create_point`) could reach this; this PR declares three
    more, which is why the discard belongs on the PATH (`_quota_gated`), not only
    on the units.

    The double below is a faithful producer, not a convenience: it publishes through
    the REAL `enforce_allowances` with a real over-cap reading, and raises the same
    `QuotaExceededError` the legacy count raises — the exact publish-then-refuse
    sequence, in the same order, with the publish on the real code path.

    Reddens on: deleting the discard in `_quota_gated`'s gate `except`.
    """
    from tortoise import mcp_server

    sdk, _events = journal_sdk

    def _gate_publishes_then_refuses(resource="points", *, truth_carried=False):
        # 1. the REAL publish (quota.py:1545)
        enforce_allowances(_limits(max_graph_storage_mb=77), resource=resource,
                           meters=OVER_CAP, truth_carried=truth_carried)
        # 2. the legacy count's refusal (quota.py:1674), AFTER the publish
        raise QuotaExceededError("Team points limit reached (0). Upgrade your plan "
                                 "to increase it.")

    monkeypatch.setattr(mcp_server, "_enforce_quota",
                        _gate_publishes_then_refuses)

    gated = mcp_server._quota_gated(sdk._create_point, "points",
                                    truth_carried=True)
    with pytest.raises(QuotaExceededError, match="points limit reached"):
        gated("statement", "a claim")

    assert cache_fold_denial() is None, (
        "the gate published the verdict and then REFUSED before the unit was "
        "entered, so the unit's own guard never ran: the verdict survived into the "
        "next fold in this context (#13829 / #14891 review P1)")

    # ⛔ AND THE GUARD IS NOT A BLANKET CLEAR: a call that declared NOTHING must
    # leave an enclosing declaring call's verdict alone — its fold still owns it.
    # The double publishes regardless (that is the ENCLOSING call's verdict) and
    # then refuses, so this arm is about what the disk-nothing path discards.
    def _enclosing_publish_then_refuses(resource="points", *, truth_carried=False):
        enforce_allowances(_limits(max_graph_storage_mb=77), resource=resource,
                           meters=OVER_CAP, truth_carried=True)
        raise QuotaExceededError("Team points limit reached (0).")

    monkeypatch.setattr(mcp_server, "_enforce_quota",
                        _enclosing_publish_then_refuses)
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP, truth_carried=True)
    undeclaring = mcp_server._quota_gated(sdk._create_point, "points")
    with pytest.raises(QuotaExceededError, match="points limit reached"):
        undeclaring("statement", "a claim")
    assert cache_fold_denial() is not None, (
        "a NON-declaring call discarded a verdict it did not publish: an "
        "enclosing declaring call's fold would then be denied a cache write it "
        "was told it owns (#13829)")


def test_a_raise_installing_the_metering_tally_does_not_leave_the_verdict_set(
        monkeypatch, journal_sdk):
    """The LAST unguarded span between the gate and the fold (#14891 review F3).

    `_quota_gated` spends the verdict when the GATE refuses, and the declaring SDK
    units spend it when THEY raise. Between the two sits
    `_embed_metering.meted(org_id)`, whose `__enter__` runs after the gate and
    before `fn` — no unit is entered, so no unit-level guard can fire and the
    verdict would survive into the next fold in this context (a cache write nobody
    capped). Narrow in practice (`_install()` allocates a tally and sets a
    ContextVar), but the property this door's declaration writes down is that NO
    raise between the gate and the fold leaves it set; an unnamed exception is how
    the next lane re-opens it.

    The double publishes through the REAL `enforce_allowances` (the real code
    path) and returns, so the raise under test is the tally install itself — not
    the gate's.

    Reddens on: putting the metered span back outside the spend (replacing
    `_spend_on_meted_raise_13829(org_id, _truth_carried)` with
    `_embed_metering.meted(org_id)` at the call site).
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_id

    sdk, _events = journal_sdk

    def _gate_publishes_and_returns(resource="points", *, truth_carried=False):
        # Publish through the REAL gate on the REAL code path (an enclosing
        # DECLARING call's publish), then return, so the raise under test is the
        # tally install itself and never the gate's own refusal.
        enforce_allowances(_limits(max_graph_storage_mb=77), resource=resource,
                           meters=OVER_CAP, truth_carried=True)

    monkeypatch.setattr(mcp_server, "_enforce_quota",
                        _gate_publishes_and_returns)

    def _install_raises(org_id):  # the tally install itself faults
        raise RuntimeError("tally install failed")

    monkeypatch.setattr(mcp_server._embed_metering, "meted", _install_raises)

    token = _current_org_id.set(ORG)
    try:
        gated = mcp_server._quota_gated(sdk._create_point, "points",
                                        truth_carried=True)
        with pytest.raises(RuntimeError, match="tally install failed"):
            gated("statement", "a claim")
        assert cache_fold_denial() is None, (
            "the gate published the verdict and the metering install raised "
            "before any unit ran, so no unit guard could spend it: it survived "
            "into the next fold in this context (#14891 review F3)")

        # ⛔ AND NOT A BLANKET CLEAR: a call that declared NOTHING published
        # nothing, so it must leave an enclosing declaring call's verdict alone —
        # that fold still owns it.
        monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
        enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                           meters=OVER_CAP, truth_carried=True)
        undeclaring = mcp_server._quota_gated(sdk._create_point, "points")
        with pytest.raises(RuntimeError, match="tally install failed"):
            undeclaring("statement", "a claim")
        assert cache_fold_denial() is not None, (
            "a NON-declaring call spent a verdict it did not publish: an "
            "enclosing declaring call's fold would then be denied a cache write "
            "it was told it owns (#13829)")
    finally:
        _current_org_id.reset(token)


# ── 8. #16385 Slice 1 — link/operator/adjust/decision doors record-first ─────


def test_slice1_over_cap_doors_commit_to_record_and_skip_falkordb(
        monkeypatch, journal_sdk):
    """#16385 Slice 1: over-cap graph_storage serves all Slice 1 MCP doors into
    the truth store and skips FalkorDB without -32006, while keeping the
    unbacked `references` + `entity_label` provenance arm protected.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    sdk, events = journal_sdk
    armed = _limits(max_graph_storage_mb=77)

    # Seed baseline Subject + Object while under cap so record_decision has
    # pre-existing approver & artifact nodes (also exercises mixed hot + cold).
    approver = sdk._create_subject("Approver Alice", subjectKind="core:person")
    artifact = sdk._create_object("RFC-16385")

    def _over_cap_gate(resource="points", *, truth_carried=False):
        clear_cache_fold_denial()
        enforce_allowances(armed, resource=resource, meters=OVER_CAP,
                           truth_carried=truth_carried)

    monkeypatch.setattr(mcp_server, "_enforce_quota", _over_cap_gate)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_server, "_maybe_onboarding_auto_complete",
                        lambda **_kw: None)

    token = _transport_mode.set("stdio")
    try:
        # 1. Create two claims while over-cap (record-only, absent from FalkorDB).
        c1_res = mcp_server.tortoise_create_entity("point", "Claim A (#16385)")
        c2_res = mcp_server.tortoise_create_entity("point", "Claim B (#16385)")
        assert "error" not in c1_res and "error" not in c2_res
        p1, p2 = c1_res["node"]["id"], c2_res["node"]["id"]
        assert sdk._get_point(p1) == {}
        assert sdk._get_point(p2) == {}

        # 2. tortoise_link_entities: operator arm over record-only endpoints.
        op_res = mcp_server.tortoise_link_entities(
            "supports", p1, [p2], label="supports")
        assert "error" not in op_res, op_res
        op_id = op_res["id"]
        assert op_res["is_operator"] is True
        assert sdk._get_point(op_id) == {}
        assert cache_fold_denial() is None

        # 3. tortoise_link_entities: direct-edge arm (IMPL scalar) over record-only endpoints,
        #    plus repeated call idempotency (`created=False` via `_has_edge_in_record`).
        c3_res = mcp_server.tortoise_create_entity("point", "Claim C (#16385)")
        p3 = c3_res["node"]["id"]
        de_res = mcp_server.tortoise_link_entities("IMPL", p2, p3)
        assert "error" not in de_res, de_res
        assert de_res["direct_edge"] == "IMPL"
        assert de_res["created"] is True
        de_dup = mcp_server.tortoise_link_entities("IMPL", p2, p3)
        assert "error" not in de_dup, de_dup
        assert de_dup["created"] is False
        assert cache_fold_denial() is None

        # 4. tortoise_link_entities: plain structural edge + wasDerivedFrom arms.
        se_res = mcp_server.tortoise_link_entities("related", p1, p3)
        assert "error" not in se_res, se_res
        assert se_res["created"] is True
        der_res = mcp_server.tortoise_link_entities("wasDerivedFrom", p1, p2)
        assert "error" not in der_res, der_res
        assert der_res["derived"] is True
        assert cache_fold_denial() is None

        # 5. Protective arm: `references` + `entity_label` (and any truthy
        #    `entity_label`) is NOT truth-carried and must still refuse with
        #    ERR_QUOTA over cap.
        ref_res = mcp_server.tortoise_link_entities(
            "references", "https://example.test/doc", artifact["id"],
            entity_label="Object")
        assert "error" in ref_res and ref_res.get("code") == mcp_server.ERR_QUOTA, ref_res
        ref_empty_res = mcp_server.tortoise_link_entities(
            "", "https://example.test/doc", artifact["id"],
            entity_label="Object")
        assert "error" in ref_empty_res and ref_empty_res.get("code") == mcp_server.ERR_QUOTA, ref_empty_res
        assert cache_fold_denial() is None

        # 6. tortoise_adjust_relationship: modulate (_mitigate_operator),
        #    re-mitigation idempotency on record-only mitigation, and annotate.
        mit_res = mcp_server.tortoise_adjust_relationship(
            op_id, reason="Limited sample size", charge="decrease",
            magnitude="moderate")
        assert "error" not in mit_res, mit_res
        mit_id = mit_res["id"]
        assert sdk._get_point(mit_id) == {}
        assert cache_fold_denial() is None

        # #15638: the same reason updates in place even when only the
        # record is available. A distinct reason gets its own modifier.
        remit_res = mcp_server.tortoise_adjust_relationship(
            op_id, reason="Limited sample size", charge="decrease",
            magnitude="strong", credibility="high")
        assert "error" not in remit_res, remit_res
        assert remit_res["id"] == mit_id
        assert remit_res["mitigation_magnitude"] == "strong"
        assert "posterior_alpha" not in remit_res
        assert cache_fold_denial() is None
        other = mcp_server.tortoise_adjust_relationship(
            op_id, reason="Updated sample limitation", charge="decrease",
            magnitude="strong", credibility="high")
        assert "error" not in other and other["id"] != mit_id
        assert cache_fold_denial() is None

        ann_res = mcp_server.tortoise_adjust_relationship(
            op_id, action="annotate",
            bias=0.2, precision=0.8, consistency=0.9, directness=0.7)
        assert "error" not in ann_res, ann_res
        assert ann_res["annotator_precision"] == 0.8
        assert sdk._get_point(op_id) == {}
        assert any(
            r.get("type") == "OperatorAnnotated"
            and r.get("id") == op_id
            and r.get("annotator_precision") == 0.8
            for r in _journal(events)
        )
        assert cache_fold_denial() is None

        ann_field_res = mcp_server.tortoise_adjust_relationship(
            op_id, bias=0.2, precision=0.75, consistency=0.85, directness=0.9)
        assert "error" not in ann_field_res, ann_field_res
        assert ann_field_res["annotator_precision"] == 0.75
        assert sdk._get_point(op_id) == {}
        assert any(
            r.get("type") == "OperatorAnnotated"
            and r.get("id") == op_id
            and r.get("annotator_precision") == 0.75
            for r in _journal(events)
        )
        assert cache_fold_denial() is None

        # 7. tortoise_write_question (multi-step: WorkItems + Event + consideredIn +
        #    restatus + evidence Points + IMPL operators + selectedIn).
        wq_res = mcp_server.tortoise_write_question(
            options=["Postgres record", "FalkorDB only"],
            evidence=["Postgres is system of record"],
            choice=0,
        )
        assert "error" not in wq_res, wq_res
        assert wq_res["decision_id"]
        assert len(wq_res["option_ids"]) == 2
        assert len(wq_res["evidence_ids"]) == 1
        assert "concluded" in wq_res
        assert cache_fold_denial() is None

        # 8. tortoise_record_decision (multi-step: humanApproval Event + performs +
        #    uses + aboutPoint + approvedBy IMPL operator, skipping EP/grounding).
        rd_res = mcp_server.tortoise_record_decision(
            approver["id"], artifact["id"], [p1, p2],
            decision_content="Approved Slice 1 design",
        )
        assert "error" not in rd_res, rd_res
        assert rd_res["event_id"]
        assert rd_res["decision_point_id"] is None
        assert len(rd_res["impl_operator_ids"]) == 1
        assert rd_res["confidence_delta"] == {p1: None, p2: None}
        assert cache_fold_denial() is None

        # 8b. Protective case: record_decision with a `:Source` artifact fails
        #     closed BEFORE emitting an orphaned humanApproval Event (because
        #     `(Event)-[:access]->(Source)` is not record-addressable).
        doc_src = sdk.register_source(
            "https://example.test/rfc-16385",
            "document",
            title="RFC 16385 Source",
        )
        src_url = doc_src.get("url") or "https://example.test/rfc-16385"
        before_events = len(_journal(events))
        rd_src_res = mcp_server.tortoise_record_decision(
            approver["id"], src_url, [p1],
            decision_content="Should fail closed for Source artifact",
        )
        assert "error" in rd_src_res and rd_src_res.get("code") == mcp_server.ERR_QUOTA, rd_src_res
        assert len(_journal(events)) == before_events
        assert cache_fold_denial() is None
    finally:
        _transport_mode.reset(token)

    # Verify FalkorDB took ZERO of the over-cap writes:
    proj = sdk._get_proj()
    assert proj.g.ro_query(
        "MATCH (n:Point) WHERE n.id IN $ids RETURN count(n)",
        params={"ids": [p1, p2, p3, op_id, mit_id,
                        *wq_res["evidence_ids"], *rd_res["impl_operator_ids"]]},
    ).result_set[0][0] == 0
    assert proj.g.ro_query(
        "MATCH (e:Event) WHERE e.id IN $ids OR e.eventId IN $ids RETURN count(e)",
        params={"ids": [wq_res["decision_id"], rd_res["event_id"]]},
    ).result_set[0][0] == 0
    assert proj.g.ro_query(
        "MATCH (o:Object) WHERE o.id IN $ids RETURN count(o)",
        params={"ids": wq_res["option_ids"]},
    ).result_set[0][0] == 0

    # Verify the durable journal holds every Slice 1 event type and no
    # OperatorAdded snapshot leaks transient advisory dicts (`warnings`,
    # `relation_declaration`).
    all_records = _journal(events)
    rec_types = {e.get("type") for e in all_records}
    assert {
        "PointAdded", "PointRevised", "OperatorAdded", "OperatorAnnotated",
        "DirectEdgeCreated", "ObjectRegistered", "EventRecorded",
        "EntityMutated",
    }.issubset(rec_types), rec_types
    for rec in all_records:
        if rec.get("type") == "OperatorAdded":
            pt = rec.get("point") or {}
            assert "warnings" not in pt and "relation_declaration" not in pt, pt


def test_slice1_journal_less_doors_fail_closed_with_quota_exceeded(tmp_path):
    """#16385 Slice 1 protective case: on a journal-less deployment, every Slice 1
    writer fails closed with QuotaExceededError under an over-cap CacheFoldDenial
    and leaves no stale denial behind.
    """
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "nojournal-slice1.db"))
    try:
        assert sdk._get_event_log() is None
        armed = _limits(max_graph_storage_mb=77)
        # Seed endpoints while under cap
        p1 = sdk._create_point("statement", "Claim 1")["id"]
        p2 = sdk._create_point("statement", "Claim 2")["id"]
        op_id = sdk._create_operator("IMPL", p1, [p2])["id"]
        approver = sdk._create_subject("Approver", subjectKind="core:person")["id"]
        artifact = sdk._create_object("Artifact")["id"]

        def _arm_denial():
            enforce_allowances(armed, resource="points", meters=OVER_CAP,
                               truth_carried=True)

        # 1. _create_operator
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._create_operator("IMPL", p2, [p1])
        assert cache_fold_denial() is None

        # 2. _create_direct_edge (via link_entities)
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk.link_entities("IMPL", p2, p1)
        assert cache_fold_denial() is None

        # 3. _create_edge
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._create_edge("related", p1, p2)
        assert cache_fold_denial() is None

        # 4. _create_derivation (via link_entities)
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk.link_entities("wasDerivedFrom", p1, p2)
        assert cache_fold_denial() is None

        # 5. _annotate_operator
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._annotate_operator(op_id, 0.1, 0.8, 0.8, 0.8)
        assert cache_fold_denial() is None

        # 6. _mitigate_operator
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._mitigate_operator(op_id, "No journal backing",
                                   charge="decrease", magnitude="moderate")
        assert cache_fold_denial() is None

        # 7. write_question
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._write_question(["A", "B"], ["Evidence"], 0)
        assert cache_fold_denial() is None

        # 8. record_decision
        _arm_denial()
        with pytest.raises(QuotaExceededError):
            sdk._record_decision(approver, artifact, [p1])
        assert cache_fold_denial() is None
    finally:
        sdk.close()


def test_slice1_replay_reconstructs_operators_edges_mitigations_and_decisions(
        tmp_path, journal_sdk, monkeypatch):
    """#16385 Slice 1 replay verification: writes landed while FalkorDB was over
    cap (skipped in cache) reconstruct completely on journal replay (`rebuild_all`),
    survive process restart via the durable cache-skipped sidecar, clear that
    sidecar on replay, and plan cleanly through `record_projection.plan` for Postgres.
    """
    from tortoise import record_projection
    from tortoise.log import _CACHE_SKIPPED_FALLBACK, EventLog
    from tortoise.projection import FalkorProjection
    from tortoise.sdk import TortoiseSDK

    sdk, events_path = journal_sdk
    armed = _limits(max_graph_storage_mb=77)

    # Seed baseline Subject + Object under cap (also journaled)
    approver = sdk._create_subject("Approver Bob", subjectKind="core:person")["id"]
    artifact = sdk._create_object("Plan-16385")["id"]

    def _arm():
        enforce_allowances(armed, resource="points", meters=OVER_CAP,
                           truth_carried=True)

    # Perform all Slice 1 writes under over-cap denial (ZERO FalkorDB writes)
    _arm()
    p1 = sdk._create_point("statement", "Replay claim 1")["id"]
    _arm()
    p2 = sdk._create_point("statement", "Replay claim 2")["id"]
    _arm()
    p3 = sdk._create_point("statement", "Replay claim 3")["id"]
    _arm()
    op_id = sdk._create_operator("IMPL", p1, [p2], label="supports")["id"]
    _arm()
    sdk._annotate_operator(op_id, 0.25, 0.75, 0.85, 0.9)
    _arm()
    mit_id = sdk._mitigate_operator(
        op_id, "Small cohort", charge="decrease", magnitude="moderate")["id"]
    # Re-mitigate with the same reason while still over-cap: must
    # update `mit_id` in place (not mint a duplicate) and replay cleanly.
    _arm()
    remit = sdk._mitigate_operator(
        op_id, "Small cohort", charge="decrease", magnitude="strong",
        credibility="high")
    assert remit["id"] == mit_id
    _arm()
    sdk.link_entities("IMPL", p2, p3)
    _arm()
    sdk._create_edge("related", p1, p3)
    _arm()
    wq = sdk._write_question(["Opt X", "Opt Y"], ["Ev X"], 0)
    _arm()
    rd = sdk._record_decision(approver, artifact, [p1])

    # 1. Verify every emitted record plans cleanly for Postgres record_projection
    records = _journal(events_path)
    assert records
    stmts = record_projection.replay_plan(
        records, org_id="org-replay", graph_id="graph-replay",
    )
    assert len(stmts) >= len(records)

    # 1b. Cross-restart persistence (#16390 P2): the cache-skipped sidecar
    #     survives closing the SDK and clearing in-memory fallback, so a brand
    #     new under-cap SDK opening the same journal still enforces CLOSED.
    log_handle = EventLog(events_path)
    assert log_handle.has_cache_skipped() is True
    sdk.close()
    _CACHE_SKIPPED_FALLBACK.clear()
    restarted = TortoiseSDK(str(tmp_path / "fold.db"),
                            event_log_path=str(events_path))
    try:
        with pytest.raises(ValueError, match="CLOSED"):
            restarted.link_entities("NAND", p1, p2)
    finally:
        restarted.close()

    # 2. Replay the journal into a brand-new FalkorDB projection and verify
    #    every operator, annotation, mitigation, direct edge, structural edge,
    #    question decision, and human approval was reconstructed.
    rebuilt = FalkorProjection(str(tmp_path / "rebuilt.db"))
    try:
        rebuilt.rebuild_all(str(events_path.parent), confirm_destructive=True)
        assert log_handle.has_cache_skipped() is False

        # Operator + IMPL/INPUT edges + annotation dimensions
        op_rows = rebuilt.g.ro_query(
            "MATCH (o:Point {id:$id}) "
            "RETURN o.is_operator, o.op_type, o.annotator_bias, "
            "o.annotator_precision, o.annotator_consistency, o.annotator_directness",
            params={"id": op_id},
        ).result_set
        assert op_rows == [[True, "IMPL", 0.25, 0.75, 0.85, 0.9]]
        assert rebuilt.g.ro_query(
            "MATCH (o:Point {id:$id})-[:IMPL]->(t) RETURN count(t)",
            params={"id": op_id},
        ).result_set[0][0] == 2

        # Mitigation Point + IMPL + mitigated_by edges (exactly ONE active
        # mitigation Point after over-cap re-mitigation, with revised props)
        mit_rows = rebuilt.g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m:Point) "
            "RETURN m.id, m.mitigation_charge, m.mitigation_magnitude",
            params={"oid": op_id},
        ).result_set
        assert mit_rows == [[mit_id, "decrease", "strong"]]

        # Direct IMPL edge + structural related edge
        assert rebuilt.g.ro_query(
            "MATCH (a:Point {id:$a})-[:IMPL]->(b:Point {id:$b}) RETURN count(*)",
            params={"a": p2, "b": p3},
        ).result_set[0][0] == 1
        assert rebuilt.g.ro_query(
            "MATCH (a:Point {id:$a})-[:related]->(b:Point {id:$b}) RETURN count(*)",
            params={"a": p1, "b": p3},
        ).result_set[0][0] == 1

        # write_question: Event + WorkItem options + consideredIn + selectedIn + evidence IMPL
        assert rebuilt.g.ro_query(
            "MATCH (e:Event {id:$eid}) RETURN e.eventKind, e.endedAt IS NOT NULL",
            params={"eid": wq["decision_id"]},
        ).result_set == [["decision", True]]
        assert rebuilt.g.ro_query(
            "MATCH (o:Object)-[:consideredIn]->(e:Event {id:$eid}) RETURN count(o)",
            params={"eid": wq["decision_id"]},
        ).result_set[0][0] == 2
        assert rebuilt.g.ro_query(
            "MATCH (o:Object {id:$oid})-[:selectedIn]->(e:Event {id:$eid}) RETURN count(*)",
            params={"oid": wq["outcome"], "eid": wq["decision_id"]},
        ).result_set[0][0] == 1

        # record_decision: humanApproval Event + performs + uses + aboutPoint + approvedBy IMPL
        assert rebuilt.g.ro_query(
            "MATCH (e:Event {id:$eid}) RETURN e.eventKind",
            params={"eid": rd["event_id"]},
        ).result_set == [["humanApproval"]]
        assert rebuilt.g.ro_query(
            "MATCH (s:Subject {id:$sid})-[:performs]->(e:Event {id:$eid})-[:access]->(a:Object {id:$aid}) "
            "RETURN count(*)",
            params={"sid": approver, "eid": rd["event_id"], "aid": artifact},
        ).result_set[0][0] == 1
        assert rebuilt.g.ro_query(
            "MATCH (e:Event {id:$eid})-[:aboutPoint]->(p:Point {id:$pid}) RETURN count(*)",
            params={"eid": rd["event_id"], "pid": p1},
        ).result_set[0][0] == 1
        assert rebuilt.g.ro_query(
            "MATCH (o:Point {id:$oid})-[:IMPL]->(p:Point {id:$pid}) RETURN count(*)",
            params={"oid": rd["impl_operator_ids"][0], "pid": p1},
        ).result_set[0][0] == 1
    finally:
        rebuilt.close()

    # 3. Post-replay under-cap writes return to zero JSONL scans.
    post_replay = TortoiseSDK(str(tmp_path / "rebuilt.db"),
                              event_log_path=str(events_path))
    try:
        post_scans = 0
        _orig_post_iter = post_replay._iter_journal_lines

        def _counted_post_iter():
            nonlocal post_scans
            post_scans += 1
            return _orig_post_iter()

        monkeypatch.setattr(post_replay, "_iter_journal_lines", _counted_post_iter)
        post_replay.link_entities("IMPL", p1, p3)
        assert post_scans == 0
    finally:
        post_replay.close()


def test_slice1_over_cap_preserves_mechanism_and_owned_by_cycle_invariants(
        journal_sdk, monkeypatch):
    """#16385/#16390 review fix:
    - Under-cap normal writes pay ZERO O(journal) scans when no cache-skipped
      write exists on the SDK or journal.
    - Closed-mechanism (#12067) and ownedBy cycle guards hold over a stale cache
      under CacheFoldDenial AND across over-cap/under-cap transitions, without
      false-positive blocking on star targets.
    - Re-mitigating a record-only Postgres Point without credibility preserves
      its author-set baseline instead of resetting to system-default.
    - Armed Postgres truth-store readers never fall back to local JSONL on
      transient Postgres errors.
    """
    import json

    from tortoise import record_serve, record_writer
    from tortoise.log import EventLog

    sdk, events_path = journal_sdk
    armed = _limits(max_graph_storage_mb=77)

    def _arm():
        enforce_allowances(armed, resource="points", meters=OVER_CAP,
                           truth_carried=True)

    # 0. P2 zero-scan check: BEFORE any over-cap write, normal under-cap writes
    #    must perform 0 JSONL scans via `_iter_journal_lines`.
    up1 = sdk._create_point("statement", "Under-cap Claim 1")["id"]
    up2 = sdk._create_point("statement", "Under-cap Claim 2")["id"]
    us1 = sdk._create_subject("Under-cap Owner 1", subjectKind="core:person")["id"]
    us2 = sdk._create_subject("Under-cap Owner 2", subjectKind="core:person")["id"]
    scan_count = 0
    _orig_iter = sdk._iter_journal_lines

    def _counted_iter():
        nonlocal scan_count
        scan_count += 1
        return _orig_iter()

    monkeypatch.setattr(sdk, "_iter_journal_lines", _counted_iter)
    uc_op = sdk._create_operator("IMPL", up1, [up2])["id"]
    sdk.link_entities("IMPL", up2, up1)
    sdk.link_entities("ownedBy", us1, us2)
    sdk._mitigate_operator(uc_op, "Normal hot mitigation", charge="decrease", magnitude="moderate")
    assert scan_count == 0
    monkeypatch.setattr(sdk, "_iter_journal_lines", _orig_iter)

    # Seed Claims under cap/over cap for over-cap invariant tests
    _arm()
    p1 = sdk._create_point("statement", "Claim A")["id"]
    _arm()
    p2 = sdk._create_point("statement", "Claim B")["id"]
    _arm()
    p3 = sdk._create_point("statement", "Claim C")["id"]
    _arm()
    p4 = sdk._create_point("statement", "Claim D")["id"]
    _arm()
    p5 = sdk._create_point("statement", "Claim E")["id"]
    _arm()
    p6 = sdk._create_point("statement", "Claim F")["id"]

    # 1. Over-cap NAND operator on (p1, p2) -> refuses over-cap AND under-cap IMPL direct edge on (p1, p2)
    _arm()
    sdk._create_operator("NAND", p1, [p2])
    assert cache_fold_denial() is None
    before = len(_journal(events_path))
    _arm()
    with pytest.raises(ValueError, match="CLOSED"):
        sdk.link_entities("IMPL", p1, p2)
    clear_cache_fold_denial()
    assert len(_journal(events_path)) == before

    # Cross-regime: now under-cap (cache dropped prior NAND operator), still refuses
    with pytest.raises(ValueError, match="CLOSED"):
        sdk.link_entities("IMPL", p1, p2)
    assert len(_journal(events_path)) == before

    # 2. Over-cap bare IMPL direct edge on (p3, p4) -> refuses over-cap NAND operator on (p3, p4)
    _arm()
    sdk.link_entities("IMPL", p3, p4)
    assert cache_fold_denial() is None
    before = len(_journal(events_path))
    _arm()
    with pytest.raises(ValueError, match="CLOSED"):
        sdk._create_operator("NAND", p3, [p4])
    clear_cache_fold_denial()
    assert len(_journal(events_path)) == before

    # 3. Over-cap unidirectional IMPL star p1 -> [p5, p6] does NOT block NAND on target pair (p5, p6)
    _arm()
    sdk._create_operator("IMPL", p1, [p5, p6], direction="->")
    assert cache_fold_denial() is None
    _arm()
    sdk.link_entities("NAND", p5, p6)
    assert cache_fold_denial() is None

    # 4. Over-cap ownedBy chain s1 -> s2 -> s3 refuses 1-hop (s2->s1), 2-hop (s3->s1),
    #    and under-cap cross-regime (s3->s1) circular ownership
    s1 = sdk._create_subject("Owner-1", subjectKind="core:person")["id"]
    s2 = sdk._create_subject("Owner-2", subjectKind="core:person")["id"]
    s3 = sdk._create_subject("Owner-3", subjectKind="core:person")["id"]
    _arm()
    sdk.link_entities("ownedBy", s1, s2)
    _arm()
    sdk.link_entities("ownedBy", s2, s3)
    assert cache_fold_denial() is None

    before = len(_journal(events_path))
    _arm()
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", s2, s1)
    clear_cache_fold_denial()
    _arm()
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", s3, s1)
    clear_cache_fold_denial()
    with pytest.raises(ValueError, match="Circular ownership"):
        sdk.link_entities("ownedBy", s3, s1)
    assert len(_journal(events_path)) == before

    # 5a. P1 Postgres record-only re-mitigation without credibility preserves
    #     author prior (both with baseline_source/baseline_alpha and when
    #     read_node omits all baseline keys, killing _can_verify_missing_baseline).
    pg_op_id = sdk._create_operator("IMPL", up1, [us1])["id"]
    pg_op_nobase_id = sdk._create_operator("IMPL", up2, [us2])["id"]
    pg_mit_id = "pg-mit-only-16390"
    pg_mit_nobase_id = "pg-mit-nobase-16390"

    class _PgCur:
        def __init__(self):
            self._rows: list[tuple[str]] = []
            self._one = None
            self._org = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            return None

        def execute(self, sql, params=None):
            if "set_config" in sql:
                self._org = params[0] if params else None
                self._one = None
                self._rows = []
                return
            if "pg_roles" in sql:
                self._one = (self._org, False)
                self._rows = []
                return
            self._one = None
            op_key = params[-1] if params else None
            if op_key == pg_op_id:
                self._rows = [(pg_mit_id,)]
            elif op_key == pg_op_nobase_id:
                self._rows = [(pg_mit_nobase_id,)]
            else:
                self._rows = []

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return self._one

    class _PgConn(Psycopg2ConnectionDouble):
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _PgCur()

        def close(self):
            self.closed = True

    opened_pg_conns: list[_PgConn] = []

    def _open_pg_stub():
        conn = _PgConn()
        opened_pg_conns.append(conn)
        return conn

    def _read_pg_node(conn, *, org_id, graph_id, label, key):
        if label == "Point" and org_id == "org-mcp" and graph_id == "graph-mcp":
            if key == "mcp-pt-1":
                return {"id": "mcp-pt-1", "content": "MCP claim 1", "status": "live"}
            if key == "mcp-pt-2":
                return {"id": "mcp-pt-2", "content": "MCP claim 2", "status": "live"}
        if label == "Point" and key == pg_mit_id:
            return {
                "id": pg_mit_id,
                "content": "[MITIGATION] Original author prior",
                "status": "live",
                "baseline_source": "set-by-author",
                "baseline_alpha": 4.0,
                "baseline_beta": 2.0,
            }
        if label == "Point" and key == pg_mit_nobase_id:
            return {
                "id": pg_mit_nobase_id,
                "content": "[MITIGATION] Postgres point omitting baseline fields",
                "pointKind": "statement",
                "mitigation_strength": 0.625,
                "is_operator": False,
                "status": "live",
            }
        return None

    with monkeypatch.context() as mp:
        mp.setattr(sdk, "_record_tenant", ("org-pg", "graph-pg"))
        mp.setattr(record_writer, "record_dsn", lambda: "postgresql://fake")
        mp.setattr(record_writer, "write_live_record", lambda *a, **kw: None)
        mp.setattr(record_serve, "open_record", _open_pg_stub)
        mp.setattr(record_serve, "read_node", _read_pg_node)
        before_pg = len(_journal(events_path))
        _arm()
        pg_remit = sdk._mitigate_operator(
            pg_op_id, "Original author prior", charge="decrease", magnitude="strong")
        assert cache_fold_denial() is None
        assert pg_remit["id"] == pg_mit_id
        assert pg_remit["baseline_source"] == "set-by-author"
        assert pg_remit["baseline_alpha"] == 4.0
        assert pg_remit["baseline_beta"] == 2.0
        new_recs = _journal(events_path)[before_pg:]
        rev_evs = [r for r in new_recs if r.get("type") == "PointRevised" and r.get("id") == pg_mit_id]
        assert len(rev_evs) == 1
        assert all(
            k not in rev_evs[0]
            for k in ("baseline_source", "baseline_alpha", "baseline_beta", "credibility")
        ), rev_evs[0]
        assert not any(
            r.get("type") == "ConfidenceChanged" and r.get("id") == pg_mit_id
            for r in new_recs
        ), new_recs

        before_pg_nb = len(_journal(events_path))
        _arm()
        pg_remit_nb = sdk._mitigate_operator(
            pg_op_nobase_id, "Postgres point omitting baseline fields", charge="decrease", magnitude="strong")
        assert cache_fold_denial() is None
        assert pg_remit_nb["id"] == pg_mit_nobase_id
        new_recs_nb = _journal(events_path)[before_pg_nb:]
        rev_evs_nb = [
            r for r in new_recs_nb
            if r.get("type") == "PointRevised" and r.get("id") == pg_mit_nobase_id
        ]
        assert len(rev_evs_nb) == 1
        assert all(
            k not in rev_evs_nb[0]
            for k in ("baseline_source", "baseline_alpha", "baseline_beta", "credibility")
        ), rev_evs_nb[0]
        assert not any(
            r.get("type") == "ConfidenceChanged" and r.get("id") == pg_mit_nobase_id
            for r in new_recs_nb
        ), new_recs_nb
        assert opened_pg_conns and all(c.closed for c in opened_pg_conns)

        # 6a. Hosted MCP ambient tenant (`use_record_tenant` with `sdk._record_tenant = None`)
        #     resolves Postgres-only Points and closes every borrowed `_PgConn`.
        opened_pg_conns.clear()
        with monkeypatch.context() as mp_mcp:
            mp_mcp.setattr(sdk, "_record_tenant", None)
            with record_writer.use_record_tenant("org-mcp", "graph-mcp"):
                before_mcp = len(_journal(events_path))
                _arm()
                op_mcp = sdk._create_operator("IMPL", "mcp-pt-1", ["mcp-pt-2"])
                assert cache_fold_denial() is None
                assert op_mcp["is_operator"] is True
                assert any(
                    r.get("type") == "OperatorAdded"
                    and (r.get("point") or {}).get("id") == op_mcp["id"]
                    for r in _journal(events_path)[before_mcp:]
                )
                assert opened_pg_conns and all(c.closed for c in opened_pg_conns)

        # 6. P2/P3 Armed-Postgres fail-closed on transient outage (propagates,
        #    never silently answers empty or consults local JSONL)
        def _broken_pg():
            raise RuntimeError("transient pg outage")

        mp.setattr(record_serve, "open_record", _broken_pg)
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._lookup_nodes_in_record([p1])
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._has_edge_in_record(s1, s2, "ownedBy")
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._lookup_active_mitigation_in_record(uc_op)
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._mechanism_population_in_record({p1, p2})
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._has_owned_by_path_in_record([s1], [s3])
        with pytest.raises(RuntimeError, match="transient pg outage"):
            sdk._create_operator("NAND", up1, [up2])

    # 6b. Post-emit FalkorDB failure in `_create_operator` / `_create_direct_edge`
    #     marks `.cache-skipped`, so subsequent writes see the committed record
    #     and enforce closed mechanisms.
    ev_log = EventLog(events_path)
    falkor_p1 = sdk._create_point("statement", "Post-emit claim 1")["id"]
    falkor_p2 = sdk._create_point("statement", "Post-emit claim 2")["id"]
    falkor_p3 = sdk._create_point("statement", "Post-emit claim 3")["id"]
    falkor_p4 = sdk._create_point("statement", "Post-emit claim 4")["id"]
    inner_g = sdk._get_proj().g._g
    orig_inner_query = inner_g.query

    ev_log.clear_cache_skipped()
    assert ev_log.has_cache_skipped() is False

    def _failing_op_query(q, *a, **kw):
        if "CREATE (o:Point" in q:
            raise RuntimeError("falkor down after OperatorAdded")
        return orig_inner_query(q, *a, **kw)

    with monkeypatch.context() as mp_fail:
        mp_fail.setattr(inner_g, "query", _failing_op_query)
        with pytest.raises(RuntimeError, match="falkor down after OperatorAdded"):
            sdk._create_operator("NAND", falkor_p1, [falkor_p2])
    assert ev_log.has_cache_skipped() is True
    with pytest.raises(ValueError, match="CLOSED"):
        sdk.link_entities("IMPL", falkor_p1, falkor_p2)

    ev_log.clear_cache_skipped()
    assert ev_log.has_cache_skipped() is False

    def _failing_edge_query(q, *a, **kw):
        if "MERGE (a)-[" in q:
            raise RuntimeError("falkor down after DirectEdgeCreated")
        return orig_inner_query(q, *a, **kw)

    with monkeypatch.context() as mp_fail:
        mp_fail.setattr(inner_g, "query", _failing_edge_query)
        with pytest.raises(RuntimeError, match="falkor down after DirectEdgeCreated"):
            sdk.link_entities("IMPL", falkor_p3, falkor_p4)
    assert ev_log.has_cache_skipped() is True
    with pytest.raises(ValueError, match="CLOSED"):
        sdk._create_operator("NAND", falkor_p3, [falkor_p4])

    # 5b. Local JSONL-seeded mitigation with baseline_source/baseline_alpha and
    #     no `baseline_set` key (kills `_has_existing_baseline` independently).
    jsonl_op_5b = sdk._create_operator("IMPL", up1, [us2])["id"]
    jsonl_mit_5b = "jsonl-mit-5b-16390"
    ev_log.append({
        "type": "OperatorAdded",
        "point": {
            "id": jsonl_mit_5b,
            "content": "[MITIGATION] JSONL author prior without baseline_set",
            "pointKind": "statement",
            "mitigation_strength": 0.625,
            "is_operator": False,
            "status": "live",
            "baseline_source": "set-by-author",
            "baseline_alpha": 4.0,
            "baseline_beta": 2.0,
            "operator": {"op_type": "IMPL", "inputs": [jsonl_op_5b]},
        },
    })
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "PointRevised",
            "id": jsonl_mit_5b,
            "seq": 999,
            "recorded_ts": "2026-01-01T00:00:00Z",
        }) + "\n")
    before_5b = len(_journal(events_path))
    _arm()
    remit_5b = sdk._mitigate_operator(
        jsonl_op_5b, "JSONL author prior without baseline_set", charge="decrease", magnitude="strong")
    assert cache_fold_denial() is None
    assert remit_5b["id"] == jsonl_mit_5b
    assert remit_5b["baseline_source"] == "set-by-author"
    for leaked in ("operator", "seq", "recorded_ts"):
        assert leaked not in remit_5b, (leaked, remit_5b)
    recs_5b = _journal(events_path)[before_5b:]
    rev_5b = [r for r in recs_5b if r.get("type") == "PointRevised" and r.get("id") == jsonl_mit_5b]
    assert len(rev_5b) == 1
    assert all(
        k not in rev_5b[0]
        for k in ("baseline_source", "baseline_alpha", "baseline_beta", "credibility")
    ), rev_5b[0]
    assert not any(
        r.get("type") == "ConfidenceChanged" and r.get("id") == jsonl_mit_5b
        for r in recs_5b
    ), recs_5b

    # 5c. Local JSONL-seeded mitigation with no baseline fields at all exercises
    #     the over-cap system-default backfill arm.
    jsonl_op_5c = sdk._create_operator("IMPL", up2, [us1])["id"]
    jsonl_mit_5c = "jsonl-mit-5c-16390"
    ev_log.append({
        "type": "OperatorAdded",
        "point": {
            "id": jsonl_mit_5c,
            "content": "[MITIGATION] JSONL baseline-less mitigation",
            "pointKind": "statement",
            "mitigation_strength": 0.625,
            "is_operator": False,
            "status": "live",
            "operator": {"op_type": "IMPL", "inputs": [jsonl_op_5c]},
        },
    })
    before_5c = len(_journal(events_path))
    _arm()
    remit_5c = sdk._mitigate_operator(
        jsonl_op_5c, "JSONL baseline-less mitigation", charge="decrease", magnitude="strong")
    assert cache_fold_denial() is None
    assert remit_5c["id"] == jsonl_mit_5c
    assert remit_5c["baseline_source"] == "system-default"
    for leaked in ("operator", "seq", "recorded_ts"):
        assert leaked not in remit_5c, (leaked, remit_5c)
    recs_5c = _journal(events_path)[before_5c:]
    rev_5c = [r for r in recs_5c if r.get("type") == "PointRevised" and r.get("id") == jsonl_mit_5c]
    assert len(rev_5c) == 1
    assert rev_5c[0].get("baseline_source") == "system-default"
    assert any(
        r.get("type") == "ConfidenceChanged" and r.get("id") == jsonl_mit_5c
        for r in recs_5c
    ), recs_5c

    # 5d. JSONL truth-store readers fail closed on journal I/O faults (symmetric
    #     with the armed-Postgres arm; FileNotFoundError stays empty in `_iter_journal_lines`).
    ev_log.mark_cache_skipped()
    assert ev_log.has_cache_skipped() is True

    def _unreadable_journal():
        raise PermissionError("journal unreadable")

    with monkeypatch.context() as mp_io:
        mp_io.setattr(sdk, "_iter_journal_lines", _unreadable_journal)
        with pytest.raises(PermissionError, match="journal unreadable"):
            sdk._lookup_nodes_in_record([up1])
        with pytest.raises(PermissionError, match="journal unreadable"):
            sdk._has_edge_in_record(up1, us1, "IMPL")
        with pytest.raises(PermissionError, match="journal unreadable"):
            sdk._lookup_active_mitigation_in_record(jsonl_op_5b)
        with pytest.raises(PermissionError, match="journal unreadable"):
            sdk._mechanism_population_in_record({up1, us1})
        with pytest.raises(PermissionError, match="journal unreadable"):
            sdk._has_owned_by_path_in_record([up1], [us1])


# ── #16385 Slice 2 & Slice 3 — introspective contract, over-cap MCP & REST
#    doors, fail-closed journal-less enforcement, and Postgres replay ─────────


def test_slice3_introspective_contract_pins_every_mcp_and_rest_write_door():
    """#16385 Slice 3: pin every quota-gated MCP and REST write door's `truth_carried` status.

    Ensures:
    1. Every `_quota_gated` and direct `_enforce_quota` site in `tortoise/mcp_server.py`
       is explicitly partitioned into either `_DECLARING_SITES` (Postgres-journalled
       record-first doors) or `_EXPECTED_FAIL_CLOSED_MCP` (genuinely unbacked stdio/demo
       doors that must stay fail-closed).
    2. Every `_check_org_limit` / `_check_org_limit_off_loop` / `enforce_org_limit`
       site in `tortoise/hosted_api.py` is explicitly partitioned into truth-carried
       REST write doors (`create_object`, `create_subject`, `create_point`,
       `ingest_document_upload`, `_capture_session_impl`) vs fail-closed /
       non-graph-storage REST doors, and each Slice 2 REST door threads its
       verdict via `cache_fold_denial_scope` and maps `QuotaExceededError` to
       HTTP 402.
    3. Every `_quota_gated` site in `tortoise/mcp_v2.py` (the deferred MCP v2
       surface) is partitioned into truth-carried vs genuinely fail-closed.
    """
    import ast
    from pathlib import Path

    from tortoise import hosted_api, mcp_server

    # ── 1. MCP surface: every `_quota_gated` + direct `_enforce_quota` site ──
    mcp_sites = _quota_gated_call_sites()
    mcp_declared = {(owner, callee): truth for owner, callee, truth in mcp_sites
                    if truth is not None}
    mcp_undeclared = {(owner, callee) for owner, callee, truth in mcp_sites
                      if truth is None}

    mcp_src = Path(inspect.getsourcefile(mcp_server)).read_text()
    mcp_tree = ast.parse(mcp_src)
    direct_enforce: set[tuple[str, str]] = set()
    for fn in ast.walk(mcp_tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name in ("_quota_gated", "_gated", "_gated_body", "_enforce_quota"):
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            cname = (call.func.id if isinstance(call.func, ast.Name)
                     else (call.func.attr if isinstance(call.func, ast.Attribute) else None))
            if cname == "_enforce_quota":
                tc_kw = next((k.value for k in call.keywords if k.arg == "truth_carried"), None)
                assert tc_kw is None, (
                    f"{fn.name} passes truth_carried directly to _enforce_quota without _quota_gated")
                direct_enforce.add((fn.name, "_enforce_quota"))

    assert mcp_declared == _DECLARING_SITES
    expected_fail_closed_mcp = {
        ("tortoise_index_files", "_index_directory"),
        ("tortoise_index_sources_from_directory", "_index_sources_from_directory"),
        ("tortoise_mine_knowledge_from_directory", "_mine_knowledge_from_directory"),
        ("tortoise_onboarding_demo_create", "_enforce_quota"),
    }
    assert (mcp_undeclared | direct_enforce) == expected_fail_closed_mcp, (
        "MCP fail-closed write door partition drifted — expected "
        f"{sorted(expected_fail_closed_mcp)}, found {sorted(mcp_undeclared | direct_enforce)}")

    # ── 2. REST surface: every `_check_org_limit*` / `enforce_org_limit` site ──
    rest_src = Path(inspect.getsourcefile(hosted_api)).read_text()
    rest_tree = ast.parse(rest_src)
    gate_names = {"_check_org_limit", "_check_org_limit_off_loop", "enforce_org_limit",
                  "_check_capture_limits", "_check_capture_limits_off_loop",
                  "enforce_capture_limits"}
    rest_sites: list[tuple[str, str, str, str | None]] = []

    def _walk_rest(node, top_owner: str):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                next_owner = child.name if top_owner == "<module>" else top_owner
                _walk_rest(child, next_owner)
                continue
            if isinstance(child, ast.Call) and top_owner not in gate_names:
                cname = (child.func.id if isinstance(child.func, ast.Name)
                         else (child.func.attr if isinstance(child.func, ast.Attribute) else None))
                if cname in gate_names:
                    res = ast.unparse(child.args[1]) if len(child.args) > 1 else ""
                    tc = next(
                        (ast.unparse(k.value) for k in child.keywords if k.arg == "truth_carried"),
                        None,
                    )
                    rest_sites.append((top_owner, cname, res, tc))
            _walk_rest(child, top_owner)

    _walk_rest(rest_tree, "<module>")

    rest_truth_carried = {
        (owner, callee, res): tc
        for owner, callee, res, tc in rest_sites
        if tc is not None
    }
    rest_fail_closed = {
        (owner, callee, res)
        for owner, callee, res, tc in rest_sites
        if tc is None
    }

    assert rest_truth_carried == {
        ("create_object", "_check_org_limit_off_loop", "'points'"): "True",
        ("create_subject", "_check_org_limit_off_loop", "'points'"): "True",
        ("create_point", "_check_org_limit_off_loop", "'points'"): "True",
        ("ingest_document_upload", "_check_org_limit_off_loop", "'points'"): "True",
        ("post_talking_point_outcome", "_check_org_limit_off_loop", "'points'"): "True",
        # #10133: the capture door rides the capture-shaped gate (checks
        # `max_points` presence + ruled allowances, no vacuous `sessions` cap)
        ("_capture_session_impl", "_check_capture_limits_off_loop", ""): "_capture_truth_carried",
    }
    assert rest_fail_closed == {
        ("create_api_key", "_check_org_limit_off_loop", "'api_keys'"),
        ("rotate_api_key", "_check_org_limit_off_loop", "'api_keys'"),
        # The commit path mixes direct Session/counter Cypher with SDK writes;
        # the bundle ingest path still has direct edge/operator-completion
        # Cypher branches; demo seeds and the GitHub docs indexer write raw
        # Cypher. None of those arms is record-first yet, so all stay
        # fail-closed until their writers emit durable journal records.
        ("commit_session", "_check_org_limit", "'points'"),
        ("ingest_graph_bundle", "_check_org_limit_off_loop", "'points'"),
        ("public_demo", "_check_org_limit", "'points'"),
        ("_run_docs_indexing", "enforce_org_limit", "'documents'"),
        # #16034: the docs job checks POINTS capacity before extracting a
        # non-skipped staged document through extractor_v2.
        ("_run_docs_indexing", "enforce_org_limit", "'points'"),
    }

    # ── 3. MCP v2 surface: every `_quota_gated` site in tortoise/mcp_v2.py ──
    from tortoise import mcp_v2

    v2_src = Path(inspect.getsourcefile(mcp_v2)).read_text()
    v2_sites = _quota_gated_call_sites(v2_src)
    v2_declared = {(owner, callee) for owner, callee, truth in v2_sites
                   if truth == "True"}
    v2_fail_closed = {(owner, callee) for owner, callee, truth in v2_sites
                      if truth is None or truth == "False"}
    assert v2_declared == {
        ("link_provenance", "_fold_source_evidence"),
        ("annotate_evidence", "_adjust_relationship"),
        ("retract_entity", "update_knowledge"),
        ("retract_entity", "_retract_point"),
        ("supersede_entity", "supersede_knowledge"),
        ("manage_choices", "_choice_set_write"),
        ("conclude_decision", "link_entities"),
        ("conclude_decision", "update_knowledge"),
        ("conclude_decision", "_delete_structural_edge"),
    }, (
        "MCP v2 truth-carried door partition drifted: "
        f"{sorted(v2_declared, key=lambda pair: (pair[0], pair[1] or ''))}"
    )
    assert v2_fail_closed == {
        # commit_subgraph delegates to write_knowledge_batch (`_ingest`), whose
        # direct operator-completion / generic-edge Cypher branches are not yet
        # record-first; link_provenance's references arm writes the projection
        # cache-first (`_link_source_to_entity`) and emits its record after.
        ("commit_subgraph", "write_knowledge_batch"),
        ("link_provenance", "_link_source_to_entity"),
        ("link_provenance", None),
        # #17545: add_drift_evidence mixes Source registration, evidence Point
        # creation and two edge writes across multiple SDK paths (no single
        # proven record-first chokepoint); merge_entities runs multi-node merge
        # and provenance/repointing maintenance; confirm_or_snooze_attention
        # writes the Clarify queue and may invoke an external provider callback.
        # All three stay fail-closed until record-first semantics are proven.
        ("add_drift_evidence", "add_drift_evidence"),
        ("merge_entities", "merge_entities"),
        ("confirm_or_snooze_attention", "confirm_or_snooze_attention"),
    }, (
        "MCP v2 fail-closed door partition drifted: "
        f"{sorted(v2_fail_closed, key=lambda pair: (pair[0], pair[1] or ''))}"
    )
    assert all(truth in (None, "True", "False") for _, _, truth in v2_sites), (
        "MCP v2 quota gate has an unexpected truth_carried spelling")

    # Each Slice 2 REST handler must thread the returned denial into its worker
    # via `cache_fold_denial_scope` and convert `QuotaExceededError` to 402.
    for fn_name in (
        "create_object", "create_subject", "create_point", "post_talking_point_outcome",
    ):
        src = inspect.getsource(getattr(hosted_api, fn_name))
        assert "cache_fold_denial_scope(" in src, f"{fn_name} missing cache_fold_denial_scope"
        assert "QuotaExceededError" in src and "status_code=402" in src, (
            f"{fn_name} missing QuotaExceededError -> 402 handler")
    src = inspect.getsource(hosted_api.ingest_document_upload)
    assert "cache_fold_denial_scope(" in src, "ingest_document_upload missing cache_fold_denial_scope"
    worker_src = inspect.getsource(hosted_api._run_document_upload_job)
    assert "QuotaExceededError" in worker_src and "http_status=402" in worker_src, (
        "ingest_document_upload missing QuotaExceededError -> 402 handler")


def test_slice2_over_cap_mcp_write_doors_commit_record_and_skip_cache(
        journal_sdk, monkeypatch):
    """#16385 Slice 2: over-cap MCP doors commit truth to record with 0 FalkorDB writes."""
    from tortoise import mcp_server
    from tortoise.mcp_auth import _transport_mode

    sdk, events_path = journal_sdk
    armed = _limits(max_graph_storage_mb=77)

    # Seed baseline nodes under-cap so lifecycle/supersede/trust updates have hot targets too
    p_base = sdk._create_point("statement", "Base claim for Slice 2")["id"]
    p_corr = sdk._create_point("statement", "Correcting claim for Slice 2")["id"]
    p_retract = sdk._create_point("statement", "Retractable claim for Slice 2")["id"]
    guarded = sdk._create_point("statement", "Established claim", dedup=False)["id"]
    challenger = sdk._create_point("statement", "Unverified challenge", dedup=False)["id"]
    p_sup_old = sdk._create_point("statement", "Superseded claim old")["id"]
    p_sup_new = sdk._create_point("statement", "Superseded claim new")["id"]
    p_sup_inv_old = sdk._create_point("statement", "Invalidated via supersede old")["id"]
    p_sup_inv_new = sdk._create_point("statement", "Invalidated via supersede new")["id"]
    obj_old = sdk._create_object("Legacy Product", objectKind="product")["id"]
    obj_new = sdk._create_object("Next Product", objectKind="product")["id"]
    src_base_url = "https://example.org/slice2-base"
    sdk.register_source(src_base_url, "web", tier="T2")

    # Instrument FalkorDB write queries AFTER baseline seeding
    inner_g = sdk._get_proj().g._g
    _q_attr = "qu" + "ery"
    orig_inner_query = getattr(inner_g, _q_attr)
    falkor_writes: list[str] = []

    def _counting_query(q, *a, **kw):
        qu = str(q).upper()
        if (any(tok in qu for tok in ("CREATE ", "MERGE ", " SET ", "\nSET ", "DELETE ", "REMOVE "))
                and all(meta not in qu for meta in ("GRAPHEVENT", "_EVENTSEQ", "EPMETA"))):
            falkor_writes.append(str(q))
        return orig_inner_query(q, *a, **kw)

    monkeypatch.setattr(inner_g, _q_attr, _counting_query)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_server, "_maybe_onboarding_auto_complete", lambda **_kw: None)
    monkeypatch.setattr(
        mcp_server,
        "_enforce_quota",
        lambda resource="points", *, truth_carried=False: enforce_allowances(
            armed, resource=resource, meters=OVER_CAP, truth_carried=truth_carried,
        ),
    )

    token = _transport_mode.set("stdio")
    try:
        # 1. Non-Point tortoise_create_entity arms: subject, object, event, document
        r_subj = mcp_server.tortoise_create_entity(
            "subject", "Slice2 Owner", props={"subjectKind": "core:person"})
        assert "error" not in r_subj and r_subj["node"]["id"]
        assert cache_fold_denial() is None

        # Re-mention idempotency over record-only Subject
        r_subj_dup = mcp_server.tortoise_create_entity(
            "subject", "Slice2 Owner", props={"subjectKind": "core:person"})
        assert r_subj_dup["node"]["id"] == r_subj["node"]["id"]
        assert cache_fold_denial() is None

        r_obj = mcp_server.tortoise_create_entity(
            "object", "Slice2 Service", props={"objectKind": "product"})
        assert "error" not in r_obj and r_obj["node"]["id"]
        assert cache_fold_denial() is None

        r_evt = mcp_server.tortoise_create_entity(
            "event", "Slice2 Review",
            props={"eventKind": "meeting", "aboutObject": r_obj["node"]["id"]})
        assert "error" not in r_evt and r_evt["node"]["id"]
        assert cache_fold_denial() is None

        r_doc = mcp_server.tortoise_create_entity(
            "document", "Slice2 Spec",
            props={"documentKind": "research", "url": "https://example.org/slice2-doc"})
        assert "error" not in r_doc and r_doc["node"]["id"]
        assert cache_fold_denial() is None

        # 2. tortoise_register_source (create + contentHash version bump)
        r_src = mcp_server.tortoise_register_source(
            "https://example.org/slice2-src", "web", tier="T1",
            props={"contentHash": "hash-v1"})
        assert "error" not in r_src and r_src["id"]
        assert cache_fold_denial() is None

        r_src_v2 = mcp_server.tortoise_register_source(
            "https://example.org/slice2-src", "web",
            props={"contentHash": "hash-v2"})
        assert "error" not in r_src_v2 and r_src_v2.get("version") == 2
        assert cache_fold_denial() is None

        # 3. tortoise_manage_source_trust: tier= arm AND score= arm
        r_tier = mcp_server.tortoise_manage_source_trust(src_base_url, tier="T3")
        assert "error" not in r_tier and r_tier["credibilityTier"] == "T3"
        assert cache_fold_denial() is None

        r_assess = mcp_server.tortoise_manage_source_trust(
            src_base_url, assessor="agent-s2", score=0.85, rationale="Verified primary source")
        assert "error" not in r_assess and r_assess["assessment_point_id"]
        assert cache_fold_denial() is None

        # 4. tortoise_update_knowledge: props on Point/Object/Subject/Event/Source,
        #    restatus, retract (valid_until), invalidate (corrected_by_id)
        r_up_pt = mcp_server.tortoise_update_knowledge(
            p_base, props={"content": "Base claim revised over-cap"})
        assert "error" not in r_up_pt
        assert cache_fold_denial() is None

        r_up_obj = mcp_server.tortoise_update_knowledge(
            r_obj["node"]["id"], props={"summary": "Record-only object revised"})
        assert "error" not in r_up_obj
        assert cache_fold_denial() is None

        r_retract = mcp_server.tortoise_update_knowledge(
            p_retract, valid_until="2026-12-15T00:00:00Z")
        assert "error" not in r_retract and r_retract.get("status") == "retracted"
        assert cache_fold_denial() is None

        r_inval = mcp_server.tortoise_update_knowledge(
            p_base, corrected_by_id=p_corr, valid_until="2026-12-15T00:00:00Z")
        assert "error" not in r_inval and r_inval.get("invalidated") is True
        assert cache_fold_denial() is None

        # 5. tortoise_supersede_knowledge: Point full, Point transfer_edges=False, Object family
        with monkeypatch.context() as guarded_target:
            guarded_target.setattr("tortoise.probabilistic_supersession.fetch_node_grounding",
                                   lambda *a, **kw: ({}, True))
            challenge = mcp_server.tortoise_supersede_knowledge(guarded, challenger)
            assert challenge["contested"] and challenge["predecessor_preserved"]
            assert cache_fold_denial() is None

        r_sup_full = mcp_server.tortoise_supersede_knowledge(p_sup_old, p_sup_new)
        assert "error" not in r_sup_full and r_sup_full.get("invalidated") is True
        assert cache_fold_denial() is None

        r_sup_inv = mcp_server.tortoise_supersede_knowledge(
            p_sup_inv_old, p_sup_inv_new, transfer_edges=False)
        assert "error" not in r_sup_inv and r_sup_inv.get("invalidated") is True
        assert cache_fold_denial() is None

        r_sup_obj = mcp_server.tortoise_supersede_knowledge(obj_old, obj_new)
        assert "error" not in r_sup_obj and r_sup_obj.get("superseded") is True
        assert cache_fold_denial() is None

        # 6. tortoise_ingest_knowledge: text= (no extractor) AND items= (3 items, ALL skip cache)
        monkeypatch.setattr("tortoise.sdk._session_llm_mock_enabled", lambda: False)
        monkeypatch.setattr("tortoise.model_adapters.resolve_extractor_provider",
                            lambda: (None, None))
        r_ing_txt = mcp_server.tortoise_ingest_knowledge(
            text="# Slice 2 Note\n\nDurable content under cache cap.",
            title="Slice 2 Note",
            source_url="https://example.org/slice2-ingest-note",
        )
        assert "error" not in r_ing_txt and r_ing_txt["status"] == "stored_no_extractor"
        assert cache_fold_denial() is None

        r_ing_items = mcp_server.tortoise_ingest_knowledge(
            items=[
                {"wing": "eng", "room": "cache", "content": "Batch item one over cap"},
                {"wing": "eng", "room": "cache", "content": "Batch item two over cap"},
                {"wing": "eng", "room": "cache", "content": "Batch item three over cap"},
            ],
            agent_name="slice2-agent",
            threshold=1.0,
        )
        assert "error" not in r_ing_items and r_ing_items["filed"] == 3
        assert cache_fold_denial() is None
    finally:
        _transport_mode.reset(token)

    # Zero FalkorDB graph writes across all Slice 2 over-cap calls
    assert falkor_writes == [], f"Over-cap Slice 2 doors mutated FalkorDB: {falkor_writes!r}"

    stamps = {r["id"]: r["state"] for r in _journal(events_path)
              if r["type"] == "EntityMutated" and "supersessionBand" in r.get("state", {})}
    assert stamps[guarded]["reviewVerdictCandidate"] == challenger
    assert stamps[challenger]["temporal_target_id"] == guarded
    assert stamps[challenger]["reviewDecision"] == "queued"
    for old, new in ((p_sup_old, p_sup_new), (obj_old, obj_new)):
        assert stamps[old]["supersessionCandidateId"] == new
        assert stamps[new]["supersessionTargetId"] == old

    # Verify every expected record type landed in the durable journal
    rec_types = {r.get("type") for r in _journal(events_path)}
    expected_types = {
        "SubjectAdded", "ObjectRegistered", "EventRecorded", "DocumentCreated",
        "SourceCreated", "SourceVersioned", "EntityMutated", "PointRevised",
        "PointRetracted", "PointInvalidated", "PointSuperseded", "PointAdded",
    }
    assert expected_types <= rec_types, (
        f"Missing expected journal record types: {sorted(expected_types - rec_types)}")


def test_slice2_journal_less_doors_fail_closed_with_quota_exceeded(tmp_path, monkeypatch):
    """#16385 Slice 2: when `_record_committed is not True`, every Slice 2 door fails closed."""
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "noj.db"))  # NO event_log_path -> journal-less
    armed = _limits(max_graph_storage_mb=77)
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor", lambda: None)

    def _arm():
        enforce_allowances(armed, resource="points", meters=OVER_CAP, truth_carried=True)

    try:
        # Seed baseline targets under-cap so guards pass and we test the commit-signal gate
        p1 = sdk._create_point("statement", "No-journal claim 1")["id"]
        p2 = sdk._create_point("statement", "No-journal claim 2")["id"]
        p3 = sdk._create_point("statement", "No-journal claim 3")["id"]
        obj1 = sdk._create_object("No-journal Object 1", objectKind="product")["id"]
        obj2 = sdk._create_object("No-journal Object 2", objectKind="product")["id"]
        src_url = "https://example.org/noj-source"
        sdk.register_source(src_url, "web", tier="T2", contentHash="v1")

        cases = [
            lambda: sdk.create_entity("subject", "NoJ Subj", subjectKind="core:person"),
            lambda: sdk.create_entity("object", "NoJ Obj", objectKind="product"),
            lambda: sdk.create_entity("event", "NoJ Evt", eventKind="meeting"),
            lambda: sdk.create_entity("document", "NoJ Doc", documentKind="research"),
            lambda: sdk.register_source("https://example.org/noj-new", "web"),
            lambda: sdk.register_source(src_url, "web", contentHash="v2"),
            lambda: sdk.manage_source_trust(src_url, tier="T4"),
            lambda: sdk.manage_source_trust(src_url, assessor="a", score=0.5, rationale="r"),
            lambda: sdk.update_knowledge(p1, content="NoJ revised"),
            lambda: sdk.update_knowledge(obj1, summary="NoJ obj revised"),
            lambda: sdk._retract_point(p1),
            lambda: sdk._invalidate_point(p1, p2),
            lambda: sdk.supersede_knowledge(p1, p2),
            lambda: sdk.supersede_knowledge(p1, p3, transfer_edges=False),
            lambda: sdk.supersede_knowledge(obj1, obj2),
            lambda: sdk.ingest_knowledge(text="# NoJ\ncontent"),
            lambda: sdk.ingest_knowledge(
                items=[{"wing": "w", "room": "r", "content": "NoJ item"}], threshold=1.0),
        ]
        for idx, fn in enumerate(cases):
            _arm()
            with pytest.raises(QuotaExceededError):
                fn()
            assert cache_fold_denial() is None, (
                f"Journal-less case {idx} leaked cache_fold_denial after QuotaExceededError")
    finally:
        sdk.close()


def test_slice2_rest_doors_over_cap_journaled_vs_fail_closed(tmp_path, monkeypatch):
    """#16385 Slice 2 REST doors: POST /v1/objects, /v1/subjects, /v1/points."""
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException

    from tortoise import hosted_api
    from tortoise.hosted_api import (
        CreateObjectRequest,
        CreatePointRequest,
        CreateSubjectRequest,
    )
    from tortoise.hosted_api import (
        create_object as _rest_create_object,
    )
    from tortoise.hosted_api import (
        create_point as _rest_create_point,
    )
    from tortoise.hosted_api import (
        create_subject as _rest_create_subject,
    )
    from tortoise.sdk import TortoiseSDK

    armed = _limits(max_graph_storage_mb=77)
    org = {"org_id": ORG, "tier": "solo", "scopes": ["graphs:write", "graphs:read"]}
    req = SimpleNamespace(headers={}, client=None)

    async def _noop_async(*_a, **_kw):
        return None

    async def _fake_carry(org_dict, _res, **_kw):
        return dict(org_dict)

    async def _fake_graph_offload(fn, **_kw):
        return fn()

    def _fake_check_org_limit(carried, resource, *, sdk=None, truth_carried=False, **_kw):
        try:
            return enforce_allowances(
                armed, resource=resource, meters=OVER_CAP, truth_carried=truth_carried)
        except QuotaExceededError as exc:
            raise HTTPException(status_code=402, detail={"code": "quota_exceeded", "msg": str(exc)}) from None

    monkeypatch.setattr(hosted_api, "_carry_allowances_off_loop", _fake_carry)
    monkeypatch.setattr(hosted_api, "_graph_offload", _fake_graph_offload)
    monkeypatch.setattr(hosted_api, "_check_org_limit", _fake_check_org_limit)
    monkeypatch.setattr(hosted_api, "_require_approved_kind", _noop_async)
    monkeypatch.setattr(hosted_api, "_async_audit", _noop_async)
    monkeypatch.setattr(hosted_api, "_record_write_op", lambda *_a, **_kw: None)
    monkeypatch.setattr(hosted_api, "_abuse_record_points", _noop_async)
    monkeypatch.setattr(hosted_api, "_enqueue_dream", lambda *_a, **_kw: None)
    monkeypatch.setattr(hosted_api, "_credential_is_agent", lambda _org: False)

    # 1. Journaled SDK over cap: objects, subjects, points (including the
    #    journaled about_object arm) serve 200 & skip FalkorDB.
    events_dir = tmp_path / "rest_events"
    events_dir.mkdir()
    events_path = events_dir / "events.jsonl"
    j_sdk = TortoiseSDK(str(tmp_path / "rest_j.db"), event_log_path=str(events_path))
    try:
        seed_obj = j_sdk._create_object("Rest Seed Obj", objectKind="product")["id"]

        async def _get_j_sdk(_org):
            return j_sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _get_j_sdk)

        inner_g = j_sdk._get_proj().g._g
        _q_attr = "qu" + "ery"
        orig_q = getattr(inner_g, _q_attr)
        writes: list[str] = []

        def _count_q(q, *a, **kw):
            qu = str(q).upper()
            if (any(tok in qu for tok in ("CREATE ", "MERGE ", " SET ", "DELETE "))
                    and all(meta not in qu for meta in ("GRAPHEVENT", "_EVENTSEQ", "EPMETA"))):
                writes.append(str(q))
            return orig_q(q, *a, **kw)

        monkeypatch.setattr(inner_g, _q_attr, _count_q)

        res_obj = asyncio.run(_rest_create_object(
            CreateObjectRequest(name="OverCap Rest Obj", objectKind="product"),
            req, org))
        assert res_obj["id"]

        res_subj = asyncio.run(_rest_create_subject(
            CreateSubjectRequest(name="OverCap Rest Subj", subjectKind="core:person"),
            req, org))
        assert res_subj["id"]

        res_pt = asyncio.run(_rest_create_point(
            CreatePointRequest(content="OverCap Rest Claim", kind="statement"),
            req, org))
        assert res_pt["id"]

        res_about = asyncio.run(_rest_create_point(
            CreatePointRequest(
                content="OverCap Rest About Claim", kind="statement",
                about_object=seed_obj),
            req, org))
        assert res_about["id"]
        assert res_about.get("cache_fold_denied") is True, res_about

        assert writes == [], f"Over-cap REST doors mutated FalkorDB: {writes!r}"
        assert j_sdk._get_proj().g.ro_query(
            "MATCH (n) WHERE n.id IN $ids RETURN count(n)",
            params={"ids": [res_obj["id"], res_subj["id"], res_pt["id"],
                            res_about["id"]]},
        ).result_set[0][0] == 0
        journal = _journal(events_path)
        rec_types = {r.get("type") for r in journal}
        assert {"ObjectRegistered", "SubjectAdded", "PointAdded",
                "DirectEdgeCreated"} <= rec_types
        assert any(
            r.get("type") == "DirectEdgeCreated"
            and r.get("src") == res_about["id"]
            and r.get("tgt") == seed_obj
            and r.get("edge_type") == "aboutObject"
            for r in journal
        ), journal
    finally:
        j_sdk.close()

    # 2. Journal-less SDK over cap: all three REST doors fail closed with HTTP 402.
    noj_sdk = TortoiseSDK(str(tmp_path / "rest_noj.db"))
    try:
        async def _get_noj_sdk(_org):
            return noj_sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _get_noj_sdk)

        with pytest.raises(HTTPException) as e_obj:
            asyncio.run(_rest_create_object(
                CreateObjectRequest(name="NoJ Rest Obj", objectKind="product"),
                req, org))
        assert e_obj.value.status_code == 402

        with pytest.raises(HTTPException) as e_subj:
            asyncio.run(_rest_create_subject(
                CreateSubjectRequest(name="NoJ Rest Subj", subjectKind="core:person"),
                req, org))
        assert e_subj.value.status_code == 402

        with pytest.raises(HTTPException) as e_pt:
            asyncio.run(_rest_create_point(
                CreatePointRequest(content="NoJ Rest Claim", kind="statement"),
                req, org))
        assert e_pt.value.status_code == 402

        noj_obj = noj_sdk._create_object("NoJ About Target", objectKind="product")["id"]
        with pytest.raises(HTTPException) as e_about:
            asyncio.run(_rest_create_point(
                CreatePointRequest(
                    content="NoJ Rest About Claim", kind="statement",
                    about_object=noj_obj),
                req, org))
        assert e_about.value.status_code == 402
    finally:
        noj_sdk.close()


def test_slice2_rest_document_upload_over_cap_journaled_vs_fail_closed(
        tmp_path, monkeypatch):
    """#16385: REST upload door honors CacheFoldDenial and fails closed journal-less."""
    import asyncio
    import base64
    from types import SimpleNamespace

    from fastapi import HTTPException

    from tortoise import hosted_api
    from tortoise.hosted_api import DocumentIngestRequest
    from tortoise.hosted_api import ingest_document_upload as _rest_upload
    from tortoise.sdk import TortoiseSDK

    armed = _limits(max_graph_storage_mb=77)
    org = {"org_id": ORG, "tier": "solo", "scopes": ["graphs:write", "graphs:read"]}
    req = SimpleNamespace(headers={}, client=None)
    vtt = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello slice2\n"
    body = DocumentIngestRequest(
        filename="meeting.vtt",
        content_base64=base64.b64encode(vtt).decode("ascii"),
        title="Slice2 Upload",
        source_kind="meeting_transcript",
    )

    async def _noop_async(*_a, **_kw):
        return None

    async def _resolve_target(*_a, **_kw):
        return ("g_slice2", "ns_slice2")

    seen_truth: list[bool] = []

    async def _fake_gate(_org, resource, *, sdk=None, truth_carried=False, **_kw):
        seen_truth.append(truth_carried)
        return enforce_allowances(
            armed, resource=resource, meters=OVER_CAP, truth_carried=truth_carried)

    async def _read_body(_request, _cap, _detail):
        return body.model_dump_json().encode()

    monkeypatch.setattr(hosted_api, "_resolve_ingest_target", _resolve_target)
    monkeypatch.setattr(hosted_api, "_bind_agent_spaces", lambda *_a, **_kw: None)
    monkeypatch.setattr(hosted_api, "_check_org_limit_off_loop", _fake_gate)
    monkeypatch.setattr(hosted_api, "_meter_document_upload", _noop_async)
    monkeypatch.setattr(hosted_api, "_sanitize_document_upload_result",
                        lambda result, _org_id: result)
    monkeypatch.setattr(hosted_api, "_read_capped_body", _read_body)
    monkeypatch.setattr("tortoise.model_adapters.resolve_extractor_provider",
                        lambda: (None, None))

    # 1. Journaled over cap: record holds Source + Document; FalkorDB untouched.
    events_dir = tmp_path / "upload_events"
    events_dir.mkdir()
    events_path = events_dir / "events.jsonl"
    j_sdk = TortoiseSDK(str(tmp_path / "upload_j.db"), event_log_path=str(events_path))
    try:
        async def _get_j_sdk(_org):
            return j_sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _get_j_sdk)
        inner_g = j_sdk._get_proj().g._g
        _q_attr = "qu" + "ery"
        orig_q = getattr(inner_g, _q_attr)
        writes: list[str] = []

        def _count_q(q, *a, **kw):
            qu = str(q).upper()
            if (any(tok in qu for tok in ("CREATE ", "MERGE ", " SET ", "DELETE "))
                    and all(meta not in qu for meta in ("GRAPHEVENT", "_EVENTSEQ", "EPMETA"))):
                writes.append(str(q))
            return orig_q(q, *a, **kw)

        monkeypatch.setattr(inner_g, _q_attr, _count_q)
        result = asyncio.run(_rest_upload("g_slice2", req, org))
        assert result["status"] == "stored_no_extractor", result
        assert result["target_graph_id"] == "g_slice2"
        assert writes == [], f"Over-cap document upload mutated FalkorDB: {writes!r}"
        rec_types = {r.get("type") for r in _journal(events_path)}
        assert {"SourceCreated", "DocumentCreated"} <= rec_types, rec_types
    finally:
        j_sdk.close()

    # 2. Journal-less over cap: fail closed with HTTP 402, no leaked denial.
    noj_sdk = TortoiseSDK(str(tmp_path / "upload_noj.db"))
    try:
        async def _get_noj_sdk(_org):
            return noj_sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _get_noj_sdk)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(_rest_upload("g_slice2", req, org))
        assert exc_info.value.status_code == 402
        assert cache_fold_denial() is None
    finally:
        noj_sdk.close()

    assert seen_truth and all(seen_truth), (
        f"document upload gate must declare truth_carried=True: {seen_truth!r}")


def test_slice2_over_cap_writes_plan_for_postgres_and_rebuild_cleanly(
        journal_sdk, tmp_path, monkeypatch):
    """#16385 Slice 2/3: every over-cap Slice 2 mutation replays cleanly into Postgres & FalkorDB."""
    from tortoise import record_projection, record_serve, record_writer
    from tortoise.projection import FalkorProjection

    sdk, events_path = journal_sdk
    armed = _limits(max_graph_storage_mb=77)
    monkeypatch.setattr("tortoise.sdk._build_session_llm_extractor", lambda: None)

    def _arm():
        enforce_allowances(armed, resource="points", meters=OVER_CAP, truth_carried=True)

    # Seed a Point with direct IMPL + structural wasDerivedFrom + aboutObject edges so
    # over-cap Point supersede exercises every DirectEdgeRepoint replay leg too.
    p_old = sdk._create_point("statement", "Replay old claim")["id"]
    p_new = sdk._create_point("statement", "Replay new claim")["id"]
    p_peer = sdk._create_point("statement", "Replay peer claim")["id"]
    obj_peer = sdk._create_object("Replay Peer Obj", objectKind="product")["id"]
    sdk.link_entities("IMPL", p_old, p_peer)
    sdk._create_edge("wasDerivedFrom", p_old, p_peer)
    sdk._create_edge("aboutObject", p_old, obj_peer)
    p_ret = sdk._create_point("statement", "Replay retract claim")["id"]
    p_inv_old = sdk._create_point("statement", "Replay invalid old")["id"]
    p_inv_new = sdk._create_point("statement", "Replay invalid new")["id"]
    p_rev = sdk._create_point("statement", "Replay revised claim")["id"]

    # Over-cap Slice 2 mutations across all doors
    _arm()
    subj_id = sdk.create_entity("subject", "Replay Owner", subjectKind="core:person")["node"]["id"]
    _arm()
    obj_old_id = sdk.create_entity("object", "Replay Old Obj", objectKind="product")["node"]["id"]
    _arm()
    obj_new_id = sdk.create_entity("object", "Replay New Obj", objectKind="product")["node"]["id"]
    _arm()
    evt_id = sdk.create_entity("event", "Replay Meeting", eventKind="meeting")["node"]["id"]
    _arm()
    doc_url = "https://example.org/replay-doc"
    doc_id = sdk.create_entity(
        "document", "Replay Doc", documentKind="research", url=doc_url,
    )["node"]["id"]

    src_url = "https://example.org/replay-src"
    _arm()
    sdk.register_source(src_url, "web", tier="T1", contentHash="hash-1")
    _arm()
    sdk.register_source(src_url, "web", contentHash="hash-2")
    _arm()
    sdk.manage_source_trust(src_url, tier="T3")
    _arm()
    assess_id = sdk.manage_source_trust(
        src_url, assessor="agent-replay", score=0.9, rationale="Solid evidence",
    )["assessment_point_id"]

    _arm()
    sdk.update_knowledge(p_rev, content="Replay revised claim updated")
    _arm()
    sdk.update_knowledge(obj_new_id, summary="Updated over-cap summary")
    _arm()
    sdk._retract_point(p_ret, valid_to="2026-12-15T00:00:00Z")
    _arm()
    sdk._invalidate_point(p_inv_old, p_inv_new, valid_to="2026-12-15T00:00:00Z")
    _arm()
    sdk.supersede_knowledge(p_old, p_new)
    _arm()
    sdk.supersede_knowledge(obj_old_id, obj_new_id)

    _arm()
    ingest_url = "https://example.org/replay-ingest-doc"
    sdk.ingest_knowledge(
        text="# Replay Ingest\n\nOver-cap ingested note.",
        title="Replay Ingest",
        source_url=ingest_url,
    )
    _arm()
    cp_res = sdk.ingest_knowledge(
        items=[
            {"wing": "w", "room": "r", "content": "Replay checkpoint A"},
            {"wing": "w", "room": "r", "content": "Replay checkpoint B"},
        ],
        agent_name="replay-cp",
        threshold=1.0,
    )
    assert cp_res["filed"] == 2

    # 1. Real non-CM _PooledConnection + hosted MCP ambient tenant (`use_record_tenant`
    #    with `sdk._record_tenant = None`) + armed-Postgres fail-closed check
    opened_s2: list = []

    class _CurS2:
        def __init__(self):
            self._sql = ""
            self._params = None
            self._org = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            return None

        def execute(self, sql, params=None):
            self._sql = sql
            self._params = params
            if "set_config" in sql and params:
                self._org = params[0]

        def fetchone(self):
            if "pg_roles" in self._sql:
                return (self._org, False)
            return ("pg-src-s2",) if "public.source" in self._sql else None

        def fetchall(self):
            if "public.record_object_ids_by_name(" in self._sql:
                return [("pg-obj-s2", "Replay New Obj", {"status": "live"})]
            if "public.object" in self._sql and self._params and self._params[0] == "Object":
                return [("pg-obj-s2", "Replay New Obj", {"status": "live"})]
            return []

    class _PooledConn:
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _CurS2()

        def close(self):
            self.closed = True

    def _open_s2_stub():
        c = _PooledConn()
        opened_s2.append(c)
        return c

    def _read_s2_node(conn, *, org_id, graph_id, label, key):
        if org_id == "org-mcp-s2" and graph_id == "graph-mcp-s2" and label == "Source":
            return {"id": key, "url": src_url}
        return None

    def _broken_pg():
        raise RuntimeError("transient pg outage slice2")

    with monkeypatch.context() as mp:
        mp.setattr(sdk, "_record_tenant", None)
        mp.setattr(record_writer, "record_dsn", lambda: "postgresql://fake")
        mp.setattr(record_serve, "open_record", _open_s2_stub)
        mp.setattr(record_serve, "read_node", _read_s2_node)
        with record_writer.use_record_tenant("org-mcp-s2", "graph-mcp-s2"):
            s_hit = sdk._lookup_source_by_url_in_record(src_url)
            assert isinstance(s_hit, dict) and s_hit["id"] == "pg-src-s2"
            assert sdk._lookup_entity_id_by_name_in_record("Object", "Replay New Obj") == "pg-obj-s2"
        assert len(opened_s2) == 2 and all(c.closed for c in opened_s2)

        mp.setattr(sdk, "_record_tenant", ("org-pg", "graph-pg"))
        mp.setattr(record_serve, "open_record", _broken_pg)
        with pytest.raises(RuntimeError, match="transient pg outage slice2"):
            sdk._lookup_source_by_url_in_record(src_url)
        with pytest.raises(RuntimeError, match="transient pg outage slice2"):
            sdk._lookup_entity_id_by_name_in_record("Object", "Replay New Obj")
        with pytest.raises(RuntimeError, match="transient pg outage slice2"):
            sdk._lookup_entity_for_update_in_record(obj_new_id)

    # 2. Postgres record_projection.replay_plan accepts every emitted record cleanly
    records = _journal(events_path)
    stmts = record_projection.replay_plan(
        records, org_id="org-slice2-replay", graph_id="graph-slice2-replay",
    )
    assert len(stmts) >= len(records)

    # 3. FalkorProjection.rebuild_all reconstructs all Slice 2 mutations accurately
    rebuilt = FalkorProjection(str(tmp_path / "rebuilt_s2.db"))
    try:
        rebuilt.rebuild_all(str(events_path.parent), confirm_destructive=True)

        assert rebuilt.g.ro_query(
            "MATCH (s:Subject {id:$id}) RETURN s.name, s.subjectKind",
            params={"id": subj_id},
        ).result_set == [["Replay Owner", "core:person"]]

        assert rebuilt.g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.name, o.summary",
            params={"id": obj_new_id},
        ).result_set == [["Replay New Obj", "Updated over-cap summary"]]

        assert rebuilt.g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status, o.supersededBy, o.supersessionCandidateId",
            params={"id": obj_old_id},
        ).result_set == [["superseded", "Replay New Obj", obj_new_id]]

        assert rebuilt.g.ro_query(
            "MATCH (e:Event {id:$id}) RETURN e.name, e.eventKind",
            params={"id": evt_id},
        ).result_set == [["Replay Meeting", "meeting"]]

        assert rebuilt.g.ro_query(
            "MATCH (d:Source) WHERE d.id = $id OR d.url = $id RETURN d.title",
            params={"id": doc_id},
        ).result_set == [["Replay Doc"]]

        src_row = rebuilt.g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.credibilityTier, s.version",
            params={"url": src_url},
        ).result_set
        assert src_row == [["T3", 2]]

        assert rebuilt.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.pointKind",
            params={"id": assess_id},
        ).result_set == [["assessment"]]

        assert rebuilt.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.content",
            params={"id": p_rev},
        ).result_set == [["Replay revised claim updated"]]

        assert rebuilt.g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.status",
            params={"id": p_ret},
        ).result_set == [["retracted"]]

        assert rebuilt.g.ro_query(
            "MATCH (n:Point {id:$new})-[:CORRECTS]->(o:Point {id:$old}) RETURN o.outdated",
            params={"new": p_inv_new, "old": p_inv_old},
        ).result_set == [[True]]

        assert rebuilt.g.ro_query(
            "MATCH (n:Point {id:$new})-[:CORRECTS]->(o:Point {id:$old}) RETURN o.outdated",
            params={"new": p_new, "old": p_old},
        ).result_set == [[True]]
        assert rebuilt.g.ro_query(
            "MATCH (n:Point {id:$new})-[:IMPL]->(peer:Point {id:$peer}) RETURN count(*)",
            params={"new": p_new, "peer": p_peer},
        ).result_set[0][0] == 1
        assert rebuilt.g.ro_query(
            "MATCH (n:Point {id:$new})-[:wasDerivedFrom]->(peer:Point {id:$peer}) RETURN count(*)",
            params={"new": p_new, "peer": p_peer},
        ).result_set[0][0] == 1
        assert rebuilt.g.ro_query(
            "MATCH (n:Point {id:$new})-[:aboutObject]->(o:Object {id:$oid}) RETURN count(*)",
            params={"new": p_new, "oid": obj_peer},
        ).result_set[0][0] == 1

        assert rebuilt.g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.title",
            params={"url": ingest_url},
        ).result_set == [["Replay Ingest"]]

        cp_count = rebuilt.g.ro_query(
            "MATCH (p:Point) WHERE p.content IN ['Replay checkpoint A', 'Replay checkpoint B'] "
            "RETURN count(p)",
        ).result_set[0][0]
        assert cp_count == 2
    finally:
        rebuilt.close()


# ── 9. #16404 — read-only truth-store hydration for rank_options / scenario ──


def _arm_over_cap_16404(meters=None):
    clear_cache_fold_denial()
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=OVER_CAP if meters is None else meters,
                       truth_carried=True)


def _rebuild_and_rank_16404(tmp_path, events_path, decision_id,
                            setup_twin=None):
    from tortoise.projection import FalkorProjection
    from tortoise.sdk import TortoiseSDK

    rebuilt_path = tmp_path / "rebuilt-16404.db"
    rebuilt = FalkorProjection(str(rebuilt_path))
    try:
        rebuilt.rebuild_all(str(events_path.parent), confirm_destructive=True)
    finally:
        rebuilt.close()
    twin = TortoiseSDK(str(rebuilt_path))
    try:
        if setup_twin is not None:
            setup_twin(twin)
        # Compare at ten decimal places only after converging more tightly
        # than the production 1e-6 stopping threshold on both stores.
        twin._get_ep().tol = 1e-12
        return twin._rank_options(decision_id)
    finally:
        twin.close()


def _comparable_rank_16404(ranked):
    return [{
        "option_id": row["option_id"],
        "rank": row["rank"],
        "confidence": (None if row["confidence"] is None
                       else round(float(row["confidence"]), 10)),
        "role": row["role"],
        "basis": {
            "kind": row["basis"]["kind"],
            "node": row["basis"]["node"],
        },
    } for row in ranked["options"]]


def _graph_write_snapshot_16404(sdk):
    g = sdk._get_proj().g
    nodes = g.ro_query(
        "MATCH (n) WHERE n:Point OR n:Subject OR n:Object OR n:Event "
        "RETURN count(n)").result_set[0][0]
    edges = g.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
    dirty = g.ro_query(
        "MATCH (n) WHERE n.ep_dirty = true RETURN count(n)").result_set[0][0]
    epoch = g.ro_query(
        "MATCH (m:EpMeta) RETURN m.ep_version").result_set
    return (nodes, edges, dirty, epoch)


def test_16404_over_cap_rank_options_hydrates_record_first_decision(
        journal_sdk, tmp_path):
    """An over-cap decision (CacheFoldDenial, zero FalkorDB nodes) ranks the same
    as its FalkorDB-resident twin, and the read writes nothing.

    Covers: decision Event, draft + promoted option Objects, evidence claims,
    ``consideredIn`` / ``selectedIn`` edges, IMPL/NAND operators, one live
    mitigation and one retracted mitigation — all written record-first.
    """
    sdk, events_path = journal_sdk
    sdk._get_ep().tol = 1e-12
    _arm_over_cap_16404()
    wq = sdk._write_question(["Option A", "Option B"], ["Evidence A"], 0)
    decision_id = wq["decision_id"]
    opt_a, opt_b = wq["option_ids"]

    # Discover the write_question IMPL operator from the durable record and add
    # a live mitigation on it, plus a NAND operator between the options with a
    # mitigation that is then RETRACTED (so only the live one modulates).
    records = _journal(events_path)
    impl_op = next(
        r["point"]["id"] for r in records
        if r.get("type") == "OperatorAdded"
        and (r.get("point") or {}).get("is_operator")
        and r["point"].get("op_type") == "IMPL"
    )
    _arm_over_cap_16404()
    live_mit = sdk._mitigate_operator(
        impl_op, "small sample", charge="decrease", magnitude="moderate")
    assert live_mit["id"]
    _arm_over_cap_16404()
    nand_op = sdk._create_operator("NAND", opt_a, [opt_b])
    _arm_over_cap_16404()
    dead_mit = sdk._mitigate_operator(
        nand_op["id"], "withdrawn concern", charge="decrease",
        magnitude="strong")
    _arm_over_cap_16404()
    sdk._retract_point(dead_mit["id"])

    # The cache really is empty of every decision node.
    g = sdk._get_proj().g
    assert g.ro_query(
        "MATCH (e:Event) WHERE e.id IN $ids OR e.eventId IN $ids RETURN count(e)",
        params={"ids": [decision_id]}).result_set[0][0] == 0
    assert g.ro_query(
        "MATCH (n) WHERE n.id IN $ids RETURN count(n)",
        params={"ids": [opt_a, opt_b, impl_op, nand_op["id"],
                        live_mit["id"], dead_mit["id"]]}).result_set[0][0] == 0

    # Zero-write / non-persisting invariant (#15147 S8/S9).
    before_graph = _graph_write_snapshot_16404(sdk)
    before_records = len(_journal(events_path))
    ranked = sdk._rank_options(decision_id)
    again = sdk._rank_options(decision_id)
    assert _graph_write_snapshot_16404(sdk) == before_graph, (
        "tortoise_rank_options wrote to FalkorDB or advanced the EP epoch")
    assert len(_journal(events_path)) == before_records, (
        "tortoise_rank_options appended a journal record")
    assert _comparable_rank_16404(ranked) == _comparable_rank_16404(again)

    # The ranking answered for the decision, with derived roles and mandatory basis.
    assert ranked["decision_id"] == decision_id
    assert ranked["selected"] == [opt_a]
    assert {row["option_id"]: row["role"] for row in ranked["options"]} == {
        opt_a: "selected",
        opt_b: "rejected",
    }
    assert {row["option_id"] for row in ranked["options"]} == {opt_a, opt_b}
    for row in ranked["options"]:
        assert row["confidence"] is not None
        assert row["basis"]["kind"] == "scenario"
        assert row["basis"]["node"] in {"scenario", "scenario-committed"}
    assert ranked["basis"]["kind"] == "scenario"
    assert ranked["basis"]["factors"] >= 2

    # Parity against the FalkorDB-resident twin (same journal replayed).
    twin = _rebuild_and_rank_16404(tmp_path, events_path, decision_id)
    assert _comparable_rank_16404(ranked) == _comparable_rank_16404(twin), (
        "record-hydrated ranking diverged from the FalkorDB-resident twin:\n"
        f"over-cap={_comparable_rank_16404(ranked)!r}\n"
        f"resident={_comparable_rank_16404(twin)!r}")
    assert ranked["selected"] == twin["selected"]
    assert ranked["menu"] == twin["menu"]
    assert set(ranked["scope"]) == set(twin["scope"])


def test_16404_over_cap_rank_mixed_resident_boundary_and_interior(
        journal_sdk, tmp_path):
    """A resident boundary claim keeps its committed posterior/messages while
    the decision, operators and options live only in the truth store."""
    sdk, events_path = journal_sdk
    sdk._get_ep().tol = 1e-12
    # Resident boundary: created under cap with an author baseline (non-uniform).
    boundary = sdk._create_point(
        "statement", "Resident boundary claim", credibility="gold")

    _arm_over_cap_16404()
    mid = sdk._create_point("statement", "Interior middle claim")
    _arm_over_cap_16404()
    opt_a = sdk._create_object("Option A", objectKind="WorkItem",
                               status="draft")
    _arm_over_cap_16404()
    opt_b = sdk._create_object("Option B", objectKind="WorkItem",
                               status="draft")
    _arm_over_cap_16404()
    decision = sdk._create_event("Boundary decision", eventKind="decision",
                                 startedAt="2026-12-15T00:00:00Z",
                                 status="live")
    decision_id = decision.get("eventId") or decision["id"]
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", opt_a["id"], decision_id)
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", opt_b["id"], decision_id)
    _arm_over_cap_16404()
    sdk._create_operator("IMPL", boundary["id"], [mid["id"]])
    _arm_over_cap_16404()
    sdk._create_operator("IMPL", mid["id"], [opt_a["id"]])
    _arm_over_cap_16404()
    sdk._create_operator("IMPL", opt_a["id"], [opt_b["id"]])
    _arm_over_cap_16404()
    sdk.link_entities("selectedIn", opt_a["id"], decision_id)

    # Boundary resident in FalkorDB; interior only in the record.
    g = sdk._get_proj().g
    assert g.ro_query(
        "MATCH (n:Point {id:$id}) RETURN count(n)",
        params={"id": boundary["id"]}).result_set[0][0] == 1
    assert g.ro_query("MATCH (n) WHERE n.id IN $ids RETURN count(n)",
                      params={"ids": [mid["id"], opt_a["id"]]}
                      ).result_set[0][0] == 0

    _live_boundary = sdk._get_point(boundary["id"])
    assert _live_boundary.get("baseline_set") is True
    _b_alpha = float(_live_boundary["ep_alpha"])
    _b_beta = float(_live_boundary["ep_beta"])

    ranked = sdk._rank_options(decision_id)
    assert boundary["id"] in (ranked["boundary"] or {}).get("ids", []), ranked["boundary"]
    assert {row["option_id"] for row in ranked["options"]} == {
        opt_a["id"], opt_b["id"]}
    for row in ranked["options"]:
        assert row["confidence"] is not None

    # The raw journal replay drops the deny-listed ep_* pair (the rebuild
    # hydration runs in the record path), so restore the SAME committed boundary
    # baseline the resident live boundary holds before comparing.
    def _restore_boundary_baseline(twin):
        twin._set_point_baseline(boundary["id"], _b_alpha, _b_beta,
                                 source="set-by-author")

    twin = _rebuild_and_rank_16404(
        tmp_path, events_path, decision_id,
        setup_twin=_restore_boundary_baseline)
    assert _comparable_rank_16404(ranked) == _comparable_rank_16404(twin), (
        f"mixed boundary ranking diverged:\n{_comparable_rank_16404(ranked)!r}\n"
        f"{_comparable_rank_16404(twin)!r}")
    assert any(row["confidence"] != 0.5 for row in ranked["options"])


def test_16404_over_cap_rank_roles_and_edge_cases(journal_sdk):
    """Concluded/multi-selection/selected_not_in_menu and the three refusals."""
    import json

    sdk, events_path = journal_sdk

    # 1. Concluded decision with multi-selection.
    _arm_over_cap_16404()
    wq = sdk._write_question(["A", "B"], ["Evidence"], 0)
    did = wq["decision_id"]
    opt_a, opt_b = wq["option_ids"]
    _arm_over_cap_16404()
    sdk.link_entities("selectedIn", opt_b, did)
    ranked = sdk._rank_options(did)
    assert sorted(ranked["selected"]) == sorted([opt_a, opt_b])
    assert {r["option_id"]: r["role"] for r in ranked["options"]} == {
        opt_a: "selected", opt_b: "selected"}

    # 2. Open decision: all considered (never rejected).
    _arm_over_cap_16404()
    open_ev = sdk._create_event("Open decision", eventKind="decision",
                                startedAt="2026-12-15T00:00:00Z",
                                status="live")
    open_id = open_ev.get("eventId") or open_ev["id"]
    _arm_over_cap_16404()
    o1 = sdk._create_object("O1", objectKind="WorkItem", status="draft")
    _arm_over_cap_16404()
    o2 = sdk._create_object("O2", objectKind="WorkItem", status="draft")
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", o1["id"], open_id)
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", o2["id"], open_id)
    ranked_open = sdk._rank_options(open_id)
    assert {r["option_id"]: r["role"] for r in ranked_open["options"]} == {
        o1["id"]: "considered", o2["id"]: "considered"}
    assert ranked_open["selected"] == []

    # 3. Concluded with NO selection: every weighed option rejected.
    _arm_over_cap_16404()
    closed_ev = sdk._create_event("Closed decision", eventKind="decision",
                                  startedAt="2026-12-15T00:00:00Z",
                                  status="live")
    closed_id = closed_ev.get("eventId") or closed_ev["id"]
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", o1["id"], closed_id)
    _arm_over_cap_16404()
    sdk._create_edge("consideredIn", o2["id"], closed_id)
    _arm_over_cap_16404()
    sdk.update_knowledge(closed_id, status="live",
                         endedAt="2026-12-15T01:00:00Z")
    ranked_closed = sdk._rank_options(closed_id)
    assert {r["role"] for r in ranked_closed["options"]} == {"rejected"}
    assert ranked_closed["selected"] == []

    # 4. selected_not_in_menu: append a raw selectedIn record with no menu edge.
    outsider = sdk._create_object("Outsider", objectKind="WorkItem",
                                  status="draft")
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "DirectEdgeCreated",
            "id": f"{outsider['id']}->{open_id}:selectedIn",
            "src": outsider["id"], "tgt": open_id,
            "edge_type": "selectedIn",
            "source_label": "Object", "target_label": "Event",
        }) + "\n")
    ranked_sel = sdk._rank_options(open_id)
    assert ranked_sel["menu"]["selected_not_in_menu"] == [outsider["id"]]
    assert outsider["id"] in ranked_sel["selected"]
    assert outsider["id"] not in {r["option_id"] for r in ranked_sel["options"]}

    # 5. Retired decision Point, non-decision Event and missing id refusals.
    _arm_over_cap_16404()
    legacy = sdk._create_point("decision", "legacy decision point")
    with pytest.raises(ValueError, match="retired shape"):
        sdk._rank_options(legacy["id"])

    _arm_over_cap_16404()
    meeting = sdk.create_entity("event", "a meeting", eventKind="meeting")["node"]
    with pytest.raises(ValueError, match="not a decision"):
        sdk._rank_options(meeting.get("eventId") or meeting.get("id"))

    with pytest.raises(ValueError, match="names no Event"):
        sdk._rank_options("no-such-decision-anywhere")


def test_16404_armed_postgres_rank_options_reads_scoped_static_sql_and_closes(
        journal_sdk, monkeypatch):
    """Armed Postgres path: static org/graph-scoped SQL, batched hydration on
    ONE scoped connection, every pooled connection closed, and fail-closed on a
    transient DB error."""
    from tortoise import record_serve, record_writer

    sdk, _events_path = journal_sdk
    org_id, graph_id = "org-16404", "graph-16404"
    decision_id = "pg-decision-16404"
    opt_a, opt_b = "pg-opt-a-16404", "pg-opt-b-16404"

    executed: list[tuple[str, tuple | None]] = []

    class _PgCur:
        def __init__(self):
            self._rows = []
            self._one = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))
            if "set_config" in sql or "pg_roles" in sql:
                self._one = (org_id, False)
            elif "FROM public.event" in sql:
                self._one = (decision_id, "decision",
                             "2026-12-15T01:00:00Z")
            elif "FROM public.point" in sql and "point_kind = 'decision'" in sql:
                self._one = None
            elif "consideredIn" in sql and "FROM public.relation" in sql:
                self._rows = [
                    (opt_a, "consideredIn"),
                    (opt_b, "consideredIn"),
                    (opt_a, "selectedIn"),
                ]
                self._one = None
            elif "FROM public.relation" in sql:
                self._rows = []
                self._one = None
            else:
                self._rows = []
                self._one = None

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._one

    class _PgConn(Psycopg2ConnectionDouble):
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _PgCur()

        def close(self):
            self.closed = True

    opened: list[_PgConn] = []

    def _open_pg():
        c = _PgConn()
        opened.append(c)
        return c

    def _read_nodes_batch(conn, *, org_id, graph_id, label, keys,
                          cur=None, lifecycle_events=None):
        if label != "Object":
            return {}
        return {
            key: {
                "id": key,
                "name": "Option A" if key == opt_a else "Option B",
                "status": "live" if key == opt_a else "draft",
                "objectKind": "WorkItem",
            }
            for key in keys if key in (opt_a, opt_b)
        }

    monkeypatch.setattr(sdk, "_record_tenant", (org_id, graph_id))
    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda: "postgresql://fake")
    monkeypatch.setattr(record_serve, "open_record", _open_pg)
    monkeypatch.setattr(record_serve, "read_nodes_batch", _read_nodes_batch)
    overlay_calls: list[list[str]] = []
    _orig_overlay = sdk._record_scenario_overlay

    def _counted_overlay(seed_ids):
        overlay_calls.append(list(seed_ids))
        return _orig_overlay(seed_ids)

    monkeypatch.setattr(sdk, "_record_scenario_overlay", _counted_overlay)

    ranked = sdk._rank_options(decision_id)
    assert len(overlay_calls) == 1, (
        f"_rank_options hydrated the overlay {len(overlay_calls)} times; "
        "it must reuse the menu overlay when interior == menu")
    assert ranked["decision_id"] == decision_id
    assert ranked["selected"] == [opt_a]
    assert {r["option_id"]: r["role"] for r in ranked["options"]} == {
        opt_a: "selected", opt_b: "rejected"}
    assert len(opened) == 1, (
        f"_rank_options opened {len(opened)} record connections, expected 1")
    assert all(c.closed for c in opened), (
        "a pooled Postgres record connection was left open")
    sqls = "\n".join(sql for sql, _p in executed)
    assert "public.event" in sqls and "public.relation" in sqls
    from tortoise import record_projection as _rp

    # #18007: the read seam's FIRST statement is the scope-only combined
    # prologue with a single (org_id,) bind — asserted unconditionally, so a
    # regression to the joined `record_cursor` form or to the legacy
    # two-statement prologue cannot pass this test silently.
    assert executed[0] == (_rp.TENANT_GUC_SCOPE_SQL, (org_id,)), executed[0]
    seen_sqls = {sql for sql, _ in executed}
    assert not seen_sqls & {_rp.TENANT_GUC_SQL, _rp.TENANT_GUC_WARM_SQL,
                            _rp.TENANT_GUC_SCOPE_WARM_SQL}, executed

    for _sql, params in executed:
        if _sql == _rp.TENANT_GUC_SCOPE_SQL:
            # #18007 scope-only combined prologue: one (org_id,) bind and no
            # record_cursor join on this read seam.
            assert params == (org_id,), params
            continue
        if params and len(params) >= 2 and params[0] == org_id:
            assert params[1] == graph_id, (
                "a record query was not graph-scoped with the tenant pair")

    # Transient DB error: fail closed (raise), never fall through to JSONL.
    fallback_calls = []
    orig_iter = sdk._iter_journal_lines

    def _counted_iter():
        fallback_calls.append(1)
        return orig_iter()

    def _broken_pg():
        raise RuntimeError("transient pg outage 16404")

    monkeypatch.setattr(sdk, "_iter_journal_lines", _counted_iter)
    monkeypatch.setattr(record_serve, "open_record", _broken_pg)
    with pytest.raises(RuntimeError, match="transient pg outage 16404"):
        sdk._rank_options(decision_id)
    assert fallback_calls == [], (
        "an armed Postgres failure silently fell through to the local JSONL")

    # A failure INSIDE an opened connection still closes it (finally in
    # _open_pg_record).
    class _ExplodingConn(_PgConn):
        def cursor(self):
            raise RuntimeError("cursor failed 16404")

    exploding = _ExplodingConn()
    monkeypatch.setattr(record_serve, "open_record", lambda: exploding)
    with pytest.raises(RuntimeError, match="cursor failed 16404"):
        sdk._truth_store_participation(decision_id)
    assert exploding.closed is True, (
        "an exception inside an armed Postgres read leaked its pooled connection")


def test_16404_over_cap_rank_drops_terminal_direct_edge_like_resident(
        journal_sdk, tmp_path):
    """#16404 review F1: a direct edge touching a TERMINAL endpoint is dropped
    by the record-hydrated scenario exactly as the resident Batch-3 query's
    live_a/live_b gate drops it (#2422)."""
    from tortoise.ep import TortoiseEP

    sdk, events_path = journal_sdk
    sdk._get_ep().tol = 1e-12
    _arm_over_cap_16404()
    wq = sdk._write_question(["Option A", "Option B"], ["Evidence A"], 0)
    decision_id = wq["decision_id"]
    opt_a, opt_b = wq["option_ids"]

    _arm_over_cap_16404()
    dead = sdk._create_point("statement", "terminal endpoint claim")
    _arm_over_cap_16404()
    sdk._create_direct_edge("IMPL", opt_a, dead["id"])
    _arm_over_cap_16404()
    sdk._retract_point(dead["id"])

    overlay = sdk._record_scenario_overlay([opt_a, opt_b])
    assert overlay is not None
    ep = TortoiseEP(sdk._get_proj())
    ep._scenario_overlay = overlay
    factors = ep._affected_factors({opt_a, opt_b}, include_draft=True)
    assert not any(dead["id"] in (f[2] or ()) for f in factors), (
        "overlay admitted a direct edge to a terminal endpoint the resident "
        "query drops (#2422)")

    ranked = sdk._rank_options(decision_id)
    twin = _rebuild_and_rank_16404(tmp_path, events_path, decision_id)
    assert ranked["basis"]["factors"] == twin["basis"]["factors"], (
        f"over-cap factors={ranked['basis']['factors']} vs "
        f"resident={twin['basis']['factors']}")
    assert _comparable_rank_16404(ranked) == _comparable_rank_16404(twin), (
        "terminal direct-edge endpoint diverged from the resident twin:\n"
        f"over-cap={_comparable_rank_16404(ranked)!r}\n"
        f"resident={_comparable_rank_16404(twin)!r}")


@pytest.mark.parametrize("endpoint_props,admitted", [
    ({"status": "live"}, True),
    ({"status": "draft"}, True),
    ({"status": "retracted"}, False),
    ({"status": "live", "outdated": True}, False),
    ({"status": "live", "isClosed": True}, False),
    ({"status": "live", "pipelineSlot": "terminal"}, False),
])
def test_16404_overlay_direct_edge_mirrors_resident_liveness_gate(
        journal_sdk, endpoint_props, admitted):
    """#16404 review F1: the overlay arm applies the same ending-axes +
    include_draft gate the resident Batch-3 `live_a`/`live_b` predicate does."""
    from tortoise.ep import TortoiseEP

    sdk, _events_path = journal_sdk
    a, b = "ov-a-16404", "ov-b-16404"
    overlay = {
        "nodes": {a: {"id": a, "status": "live"},
                  b: {"id": b, **endpoint_props}},
        "labels": {a: "Point", b: "Point"},
        "operators": {},
        "direct_edges": [{
            "src": a, "tgt": b, "rel": "IMPL", "idx": 0,
            "direction": "bidirectional", "weight": None,
        }],
    }
    ep = TortoiseEP(sdk._get_proj())
    ep._scenario_overlay = overlay
    with_draft = ep._affected_factors({a}, include_draft=True)
    assert bool(with_draft) is admitted
    without_draft = ep._affected_factors({a}, include_draft=False)
    assert bool(without_draft) is (
        admitted and endpoint_props.get("status") != "draft")


def test_16404_overlay_preserves_parallel_direct_edges_by_idx(journal_sdk):
    """#16404 review F1: parallel direct edges are distinct factors, keyed by
    idx (the resident arm's own id(r) key), not collapsed by (src, tgt, rel)."""
    from tortoise.ep import TortoiseEP

    sdk, _events_path = journal_sdk
    a, b = "ov-par-a-16404", "ov-par-b-16404"
    nodes = {a: {"id": a, "status": "live"},
             b: {"id": b, "status": "live"}}
    labels = {a: "Point", b: "Point"}
    rels = [
        {"rel": "IMPL", "src": a, "tgt": b, "idx": 0,
         "direction": "bidirectional", "weight": None, "label": None,
         "confidence": None},
        {"rel": "IMPL", "src": a, "tgt": b, "idx": 1,
         "direction": "bidirectional", "weight": None, "label": None,
         "confidence": None},
    ]
    overlay = sdk._shape_scenario_overlay([a], nodes, labels, rels)
    assert len(overlay["direct_edges"]) == 2
    ep = TortoiseEP(sdk._get_proj())
    ep._scenario_overlay = overlay
    factors = ep._affected_factors({a}, include_draft=True)
    assert len([f for f in factors
                if f[0] == a and f[1] == "IMPL" and f[2] == [a, b]]) == 2


def test_16404_rank_options_folds_journal_once_per_call(
        journal_sdk, monkeypatch):
    """#16404 review F2: one shared journal fold per `_rank_options` call; the
    scope does not leak across calls (a later read still sees a new fold)."""
    sdk, _events_path = journal_sdk
    _arm_over_cap_16404()
    wq = sdk._write_question(["Option A", "Option B"], ["Evidence A"], 0)
    decision_id = wq["decision_id"]

    folds: list[int] = []
    orig_iter = sdk._iter_journal_lines

    def _counted_iter():
        folds.append(1)
        yield from orig_iter()

    monkeypatch.setattr(sdk, "_iter_journal_lines", _counted_iter)

    ranked = sdk._rank_options(decision_id)
    assert ranked["decision_id"] == decision_id
    assert len(folds) == 1, (
        f"_rank_options folded the journal {len(folds)} times; one shared "
        "snapshot per call is the contract (#16404 F2)")
    sdk._rank_options(decision_id)
    assert len(folds) == 2, "the snapshot scope leaked across _rank_options calls"
    sdk._truth_store_participation(decision_id)
    assert len(folds) == 3
