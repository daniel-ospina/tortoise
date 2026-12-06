"""#13989 — the projection EVICTS instead of refusing: usage recency + class booster.

THE DEFECT THIS PINS. The cap decision was already correct (`#13829`: a
truth-carried write is served and the fold declines). What was missing is the
other half of the owner's ruling (`#13989`, 2026-11-23: *"the excess is moved off
the projection"*): **nothing moved it.** A projection over its budget stayed over
for ever, so every later write was declined at the fold and the graph never
learned a new node — "curate, don't refuse" with the curate missing.

WHAT IS PINNED, in the order the policy is built:

* the SCORE is **usage recency, not creation recency** (owner criterion 1): a key
  never read scores 0 and leaves first, however recently it was written;
* the class booster (`Object`/`Subject`/`Source`) is **not absolute** (`#13990`
  C4): a meaningfully more-recent `Point` still outranks a hub;
* a key the working set **still needs** is never evicted — hot (`hot_floor`),
  pinned (`#14012`), or unservable by the record (the `#10976` ordering
  constraint, which is why the probe is mandatory);
* the GATE seam admits the write only because the projection was **re-read**
  under the stop — a hook that claims room without freeing it changes nothing.

⚠️ What is NOT here, deliberately: no census or licence widening (the executor's
per-node record gate is reused unchanged), no allowance NUMBER, no arming of the
production default (`#13103` owns that), and no delete path of its own.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tortoise.allowance_gate import (
    MeterReading,
    enforce_allowances,
    reset_signal_state_for_tests,
)
from tortoise.cache_evictor import Candidate
from tortoise.projection_eviction import (
    CLASS_BOOSTER,
    UNCLASSIFIED_BOOSTER,
    ScoredKey,
    booster_for,
    heat,
    make_room,
    rank,
    select,
)
from tortoise.quota import QuotaExceededError
from tortoise.read_ledger import LedgerFold, StockRow

ORG = "team-13989"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _fold(rows: dict[tuple[str, str], tuple[float | None, float]]) -> LedgerFold:
    """A fold from ``{(label, key): (days_since_last_read | None, first_written_days)}``."""
    folded = LedgerFold()
    for (label, key), (read_ago, written_ago) in rows.items():
        folded.rows[(None, label, key)] = StockRow(
            label=label,
            key=key,
            first_written_at=_ago(written_ago),
            read_count=0 if read_ago is None else 3,
            last_read_at=None if read_ago is None else _ago(read_ago),
        )
    return folded


# ── 1. the score is USAGE recency, not creation recency ─────────────────────


def test_a_key_never_read_is_colder_than_any_key_ever_read():
    """Owner criterion 1 — the whole point of the tracker.

    The never-read key is the NEWEST thing in the fold and the read key is old, so
    a creation-recency policy would order them the other way round.
    """
    folded = LedgerFold()
    folded.rows[(None, "Point", "never")] = StockRow(
        label="Point", key="never", first_written_at=_ago(0.0))
    folded.rows[(None, "Point", "read")] = StockRow(
        label="Point", key="read", first_written_at=_ago(60.0),
        read_count=2, last_read_at=_ago(30.0))

    ordered = rank(folded, now=NOW)
    assert [c.key for c in ordered] == ["never", "read"]
    assert ordered[0].heat == 0.0, "never read must be exactly cold, not merely old"
    assert ordered[1].score > 0.0


def test_heat_halves_over_one_half_life():
    assert heat(_ago(0), NOW) == pytest.approx(1.0)
    assert heat(_ago(7), NOW) == pytest.approx(0.5)
    assert heat(_ago(14), NOW) == pytest.approx(0.25)
    assert heat(None, NOW) == 0.0
    # A future stamp is clock skew, not infinite heat.
    assert heat((NOW + timedelta(days=1)).isoformat(), NOW) == 1.0


# ── 2. the class booster is a booster, NOT an absolute rank ────────────────


def test_a_hub_outlives_a_point_at_equal_usage_recency():
    """`#13990` C4, first half: Object/Subject/Source survive a tie."""
    for hub in ("Object", "Subject", "Source"):
        folded = LedgerFold()
        folded.rows[(None, "Point", "p")] = StockRow(
            label="Point", key="p", read_count=1, last_read_at=_ago(3.0))
        folded.rows[(None, hub, "h")] = StockRow(
            label=hub, key="h", read_count=1, last_read_at=_ago(3.0))
        ordered = rank(folded, now=NOW)
        assert ordered[0].key == "p", f"the Point must leave before the {hub}"
        assert ordered[0].booster == CLASS_BOOSTER["point"]
        assert ordered[1].booster == CLASS_BOOSTER[hub.lower()]


def test_a_meaningfully_more_recent_point_STILL_beats_a_hub():
    """`#13990` C4, second half — a booster that always wins FAILS.

    The booster is a multiplier on heat, so it is worth a bounded amount of time
    (``half_life * log2(booster)``). A Point searched well inside that window must
    outrank a hub that has gone cold.
    """
    folded = LedgerFold()
    folded.rows[(None, "Object", "hub")] = StockRow(
        label="Object", key="hub", read_count=1, last_read_at=_ago(40.0))
    folded.rows[(None, "Point", "fresh")] = StockRow(
        label="Point", key="fresh", read_count=1, last_read_at=_ago(1.0))
    ordered = rank(folded, now=NOW)
    assert [c.key for c in ordered] == ["hub", "fresh"], (
        "a 40-day-cold hub must not outrank a Point searched yesterday")


def test_an_unknown_label_is_boosted_defensively_and_flagged():
    boost, classified = booster_for("SomePackLabel")
    assert boost == UNCLASSIFIED_BOOSTER
    assert classified is False
    # And a known label is not flagged.
    assert booster_for(":point") == (1.0, True)
    assert booster_for("object") == (3.0, True)


# ── 3. a node the working set still needs is never a candidate ─────────────


def _ranked(*rows: tuple[str, str, float]) -> list[ScoredKey]:
    return [ScoredKey(label=label, key=key, score=score, heat=score,
                      booster=1.0, classified=True)
            for label, key, score in rows]


def test_select_skips_a_key_the_working_set_still_needs():
    """The hot floor is the "still needed" gate — not a slice of the ranking."""
    ranked = _ranked(("Point", "cold", 0.0), ("Point", "hot", 0.9),
                     ("Point", "warm", 0.05))
    chosen = select(ranked, batch=10, hot_floor=0.5)
    assert [c.key for c in chosen] == ["cold", "warm"], (
        "'hot' is still being searched and must stay resident despite the order")


def test_select_honours_a_caller_protected_predicate_and_never_repeats():
    ranked = _ranked(("Point", "a", 0.0), ("Point", "b", 0.0))
    chosen = select(ranked, batch=10, protected=lambda c: c.key == "a")
    assert [c.key for c in chosen] == ["b"]
    # Already-attempted keys are not offered twice, so a loop cannot starve.
    again = select(ranked, batch=10, attempted=[("Point", "b")])
    assert [c.key for c in again] == ["a"]


# ── 4. make_room: evicts the coldest, re-measures, converges ────────────────


class FakeGraph:
    """A graph that records deletes, with ids keyed by record key."""

    name = "org_test_g_live"

    def __init__(self, keys: list[str], *, mb_per_node: float = 1.0) -> None:
        self.resident = {i + 1: key for i, key in enumerate(keys)}
        self.mb_per_node = mb_per_node
        self.deleted: list[str] = []

    # The two statements `_resolver` and `_delete_nodes` issue, nothing else.
    def query(self, statement: str, params: dict) -> object:
        class _R:
            result_set = []  # noqa: RUF012 — a throwaway fake, not a real class

        if "DETACH DELETE" in statement:
            removed = 0
            for row in params["rows"]:
                key = self.resident.get(int(row["id"]))
                if key is not None and key == row["key"]:
                    self.resident.pop(int(row["id"]))
                    self.deleted.append(key)
                    removed += 1
            _R.result_set = [[removed]]
            return _R()
        if "RETURN id(n)" in statement:
            for node_id, key in self.resident.items():
                if key == params.get("key"):
                    _R.result_set = [[node_id]]
                    return _R()
            _R.result_set = []
            return _R()
        _R.result_set = []
        return _R()

    def reading(self):
        from tortoise.graph_storage import GraphStorageReading

        total = len(self.resident) * self.mb_per_node
        return GraphStorageReading(
            graph_name=self.name, total_mb=total, indices_mb=0.0,
            samples=100, repeats=1, readings_mb=(total,),
            min_mb=total, max_mb=total, spread_mb=0.0,
            measured_at=datetime.now(UTC).isoformat(), ok=True, error=None)


def _probe_servable(servable: set[str]):
    def probe(candidate: Candidate) -> bool:
        return candidate.key in servable

    return probe


def test_make_room_evicts_the_coldest_and_stops_at_the_target():
    """The acceptance property: a projection at its budget EVICTS, then fits."""
    graph = FakeGraph(["never", "old", "warm", "hot"])
    folded = LedgerFold()
    folded.rows[(None, "Point", "never")] = StockRow(label="Point", key="never")
    folded.rows[(None, "Point", "old")] = StockRow(
        label="Point", key="old", read_count=1, last_read_at=_ago(30.0))
    folded.rows[(None, "Point", "warm")] = StockRow(
        label="Point", key="warm", read_count=1, last_read_at=_ago(3.0))
    folded.rows[(None, "Point", "hot")] = StockRow(
        label="Point", key="hot", read_count=1, last_read_at=_ago(0.1))

    report = make_room(
        graph, target_mb=2.0, measure=graph.reading,
        record_probe=_probe_servable({"never", "old", "warm", "hot"}),
        folded=folded, now=NOW, batch=1, max_passes=4,
        hot_floor=0.5, dry_run=False,
    )

    assert report.ok, report.as_dict()
    assert graph.deleted == ["never", "old"], (
        "coldest-first, and it stops as soon as the projection fits")
    assert report.after_mb <= 2.0
    # The key the working set still needs was never touched.
    assert "hot" in graph.resident.values()


def test_make_room_never_evicts_a_key_the_record_cannot_serve():
    """The `#10976` ordering constraint, per node — the mandatory probe."""
    graph = FakeGraph(["cold", "colder"])
    folded = LedgerFold()
    for key in ("cold", "colder"):
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)

    report = make_room(
        graph, target_mb=0.0, measure=graph.reading,
        # The record can serve NEITHER: a pass that cannot answer must not sweep.
        record_probe=_probe_servable(set()),
        folded=folded, now=NOW, batch=10, max_passes=2, dry_run=False,
    )
    assert graph.deleted == []
    assert report.removed == 0
    assert report.ok is False
    assert "no evictable candidates" in (report.reason or "")


def test_make_room_refuses_without_a_record_probe():
    graph = FakeGraph(["a"])
    report = make_room(graph, target_mb=0.0, measure=graph.reading,
                       record_probe=None, dry_run=False)  # type: ignore[arg-type]
    assert report.ok is False
    assert "record probe" in (report.reason or "")
    assert graph.deleted == []


def test_make_room_refuses_when_it_cannot_measure():
    """An unreadable bound is a refusal, never "assume we are under"."""
    graph = FakeGraph(["a"])

    def broken():
        raise RuntimeError("graph down")

    with pytest.raises(RuntimeError):
        make_room(graph, target_mb=0.0, measure=broken,
                  record_probe=_probe_servable({"a"}), dry_run=False)
    assert graph.deleted == []


def test_make_room_defaults_to_a_dry_run():
    graph = FakeGraph(["a", "b"])
    folded = LedgerFold()
    folded.rows[(None, "Point", "a")] = StockRow(label="Point", key="a")
    folded.rows[(None, "Point", "b")] = StockRow(label="Point", key="b")
    report = make_room(graph, target_mb=0.0, measure=graph.reading,
                       record_probe=_probe_servable({"a", "b"}),
                       folded=folded, now=NOW, batch=10)
    assert graph.deleted == []
    assert "dry run" in (report.reason or "")


# ── 5. the GATE seam: admit only because the projection was re-read ────────


def _limits(**overrides) -> dict:
    return {"org_id": ORG, "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


def _meter(used: float):
    def _read(_org: str) -> MeterReading:
        return MeterReading(
            used=used, measured_at=datetime.now(UTC).isoformat(),
            estimated=True, note="SAMPLING ESTIMATE (test)",
        )

    return _read


@pytest.fixture(autouse=True)
def _clean_signals():
    reset_signal_state_for_tests()
    yield
    reset_signal_state_for_tests()


def test_a_write_is_admitted_when_make_room_actually_freed_the_space():
    """At budget: the pass runs, the meter is RE-READ, the write is served."""
    calls: list[tuple] = []
    meter = {"used": 244.0}

    def hook(dim, org_id, allowance, refuse_at):
        calls.append((dim.dimension, org_id, allowance, refuse_at))
        meter["used"] = 40.0  # the eviction really happened
        return True

    def read(org: str) -> MeterReading:
        return MeterReading(used=meter["used"],
                            measured_at=datetime.now(UTC).isoformat(),
                            estimated=True)

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters={"graph_storage": read}, make_room=hook)
    assert calls and calls[0][0] == "graph_storage"


def test_a_hook_that_CLAIMS_room_without_freeing_it_cannot_serve_the_write():
    """⛔ The re-read is what admits the write — never the hook's return value."""
    def hook(dim, org_id, allowance, refuse_at):
        return True  # a lie: nothing was freed

    with pytest.raises(QuotaExceededError):
        enforce_allowances(
            _limits(max_graph_storage_mb=77), resource="points",
            meters={"graph_storage": _meter(244.0)}, make_room=hook)


def test_a_raising_hook_is_contained_and_the_refusal_still_fires():
    def hook(dim, org_id, allowance, refuse_at):
        raise RuntimeError("eviction exploded")

    with pytest.raises(QuotaExceededError):
        enforce_allowances(
            _limits(max_graph_storage_mb=77), resource="points",
            meters={"graph_storage": _meter(244.0)}, make_room=hook)


def test_the_hook_is_not_consulted_when_the_projection_is_within_budget():
    calls: list[str] = []

    def hook(dim, org_id, allowance, refuse_at):
        calls.append(dim.dimension)
        return True

    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters={"graph_storage": _meter(10.0)}, make_room=hook)
    assert calls == [], "a write under the cap must not pay for an eviction pass"


# ── 6. END TO END: a real make_room pass is what admits the write ───────────


def test_a_write_at_the_hard_stop_evicts_to_postgres_then_succeeds():
    """The acceptance property, end to end and through the real gate.

    The projection is at 120 MB against a 77 MB cap (past the 115.5 MB hard
    stop). The gate calls the
    hook, which is `projection_eviction.make_room` over a real (fake-backed)
    graph; the coldest node leaves, the meter is RE-READ, and the write is served
    — while the node the working set still needs stays resident.
    """
    graph = FakeGraph(["cold", "warm", "hot"], mb_per_node=40.0)  # 120 MB
    folded = LedgerFold()
    folded.rows[(None, "Point", "cold")] = StockRow(label="Point", key="cold")
    folded.rows[(None, "Point", "warm")] = StockRow(
        label="Point", key="warm", read_count=1, last_read_at=_ago(20.0))
    folded.rows[(None, "Point", "hot")] = StockRow(
        label="Point", key="hot", read_count=1, last_read_at=_ago(0.0))

    def hook(dim, org_id, allowance, refuse_at):
        report = make_room(
            graph, target_mb=allowance, measure=graph.reading,
            record_probe=_probe_servable({"cold", "warm", "hot"}),
            folded=folded, now=datetime.now(UTC), batch=1, max_passes=4,
            hot_floor=0.5, dry_run=False,
        )
        assert report.ok, report.as_dict()
        return True

    def read(org: str) -> MeterReading:
        return MeterReading(used=graph.reading().total_mb,
                            measured_at=datetime.now(UTC).isoformat(),
                            estimated=True)

    # solo: 77 MB cap, 115.5 MB hard stop, projection at 300 MB.
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters={"graph_storage": read}, make_room=hook)

    # The write was SERVED (no QuotaExceededError), and it was served because the
    # projection really shrank — not because a threshold moved.
    assert graph.reading().total_mb <= 77
    assert "cold" in graph.deleted
    assert "warm" in graph.deleted
    assert "hot" in graph.resident.values(), (
        "the key the working set still needs must never be evicted to make room")


# ── 5. the review's P1s, pinned so they cannot come back ────────────────────
#
# Each test below is the NON-VACUITY proof for one fix. They exist because the
# first cut of this module shipped three defects that the 17 tests above could
# not see: `FakeGraph` answers by key alone, ignoring the label and the key
# property, so a statement that can never match on a real graph read as GREEN.


class _StrictGraph:
    """Models the REAL graph: case-sensitive labels, per-label key properties.

    A key resolves ONLY when the statement names the node's real label AND the
    property the record keys that label on. That is what makes the defects
    observable: with a lowercased label, or a hardcoded ``n.id`` on a ``:Source``,
    nothing resolves, the pass deletes nothing, and `make_room` reports "still
    over target" — a silent no-op rather than an error.
    """

    graph_name = "org_test_g_live"

    def __init__(self, spec: list[dict], *, mb_per_node: float = 40.0) -> None:
        self.nodes = {i: dict(item, id=i) for i, item in enumerate(spec, start=1)}
        self.mb_per_node = mb_per_node
        self.statements: list[str] = []
        self.deleted: list[str] = []

    def query(self, statement: str, params: dict) -> object:
        class _R:
            result_set = []  # noqa: RUF012 — a throwaway fake, not a real class

        self.statements.append(statement)
        if "DETACH DELETE" in statement:
            # The statement's key property is whatever `make_room` grouped by.
            prop = "url" if "n.url" in statement else (
                "eventId" if "n.eventId" in statement else "id")
            removed = 0
            for row in params["rows"]:
                node = self.nodes.get(int(row["id"]))
                if node and node["prop"] == prop and node["key"] == row["key"]:
                    self.nodes.pop(int(row["id"]))
                    self.deleted.append(node["key"])
                    removed += 1
            _R.result_set = [[removed]]
            return _R()
        if "RETURN id(n)" in statement:
            for node in self.nodes.values():
                if (f":{node['label']}" in statement
                        and f"n.{node['prop']} " in statement + " "
                        and node["key"] == params.get("key")):
                    _R.result_set = [[node["id"]]]
                    return _R()
            _R.result_set = []
            return _R()
        _R.result_set = []
        return _R()

    def reading(self):
        from tortoise.graph_storage import GraphStorageReading

        total = len(self.nodes) * self.mb_per_node
        return GraphStorageReading(
            graph_name=self.graph_name, total_mb=total, indices_mb=0.0,
            samples=100, repeats=1, readings_mb=(total,),
            min_mb=total, max_mb=total, spread_mb=0.0,
            measured_at=datetime.now(UTC).isoformat(), ok=True, error=None)


def test_the_resolver_names_the_REAL_label_not_the_lowercased_family():
    """P1-2: `MATCH (n:object)` matches nothing; the label is `:Object`.

    `_family` lowercases for RANKING. The first cut interpolated that family
    straight into Cypher, so on a real graph every candidate was unresolvable and
    eviction could never remove anything — while the report blamed the pass bound.
    """
    graph = _StrictGraph([
        {"label": "Object", "prop": "id", "key": "hub"},
        {"label": "Point", "prop": "id", "key": "cold"},
    ])
    folded = _fold({("Object", "hub"): (None, 1.0), ("Point", "cold"): (None, 1.0)})

    report = make_room(
        graph, target_mb=40.0, measure=graph.reading,
        record_probe=lambda c: True, folded=folded, now=NOW,
        batch=5, max_passes=3, dry_run=False)

    assert report.removed == 2, report.as_dict()
    assert sorted(graph.deleted) == ["cold", "hub"]
    resolvers = [s for s in graph.statements if "RETURN id(n)" in s]
    assert resolvers, "the resolver never ran"
    assert any(":Object" in s for s in resolvers), resolvers
    assert any(":Point" in s for s in resolvers), resolvers
    assert not any(":object" in s or ":point" in s for s in resolvers), (
        f"a lowercased family reached Cypher: {resolvers}")


def test_a_source_batch_resolves_and_deletes_on_its_OWN_key_property():
    """P1-2b: `:Source` keys on `url`, not `id` — one property for the batch is wrong."""
    graph = _StrictGraph([
        {"label": "Source", "prop": "url", "key": "https://example.test/a"},
        {"label": "Point", "prop": "id", "key": "cold"},
    ])
    folded = _fold({("Source", "https://example.test/a"): (None, 1.0),
                    ("Point", "cold"): (None, 1.0)})

    report = make_room(
        graph, target_mb=40.0, measure=graph.reading,
        record_probe=lambda c: True, folded=folded, now=NOW,
        batch=5, max_passes=3, dry_run=False)

    assert report.removed == 2, report.as_dict()
    assert "https://example.test/a" in graph.deleted, (
        "a Source must delete on `n.url`; binding `n.id` matches nothing")
    assert any(":Source" in s for s in graph.statements)
    assert any("n.url" in s for s in graph.statements)


def test_a_pin_returning_a_truthy_non_bool_HOLDS_the_node():
    """P1-4: `is True` DELETED a pinned node whose predicate returned `1`.

    The sibling `evict` spells this `bool(...)` and says why: `1`, `"pinned"` and
    `numpy.True_` are truthy and none of them is `True`. For a PIN the safe
    direction is the opposite of gate 3's.
    """
    from tortoise.cache_evictor import evict_selected

    graph = _StrictGraph([{"label": "Point", "prop": "id", "key": "p"}])
    report = evict_selected(
        graph, [Candidate(node_id=1, key="p", population="point")],
        record_probe=lambda c: True,
        pinned=lambda c: 1,          # truthy, and NOT the literal True
        key_prop="id", dry_run=False)

    assert graph.deleted == [], "a truthy pin must hold the node back"
    assert [c.key for c in report.skipped_pinned] == ["p"]
    assert report.deleted == ()
    assert report.verdict == "HELD", (
        "an all-held batch deleted nothing; `EVICTED` is the lying-monitor word")


def test_the_class_booster_has_traction_on_the_NEVER_READ_mass():
    """P1-3: `heat * booster` is `0 * 3 == 0`, so the booster bought nothing.

    The never-read population is the policy's PRIMARY candidate pool, and hubs are
    MORE likely to be never-read than Points (they are joined through, and the
    ledger records returned rows). Recency must still dominate.
    """
    ranked = rank(
        _fold({("Object", "hub"): (None, 1.0),
               ("Point", "cold"): (None, 1.0),
               ("Point", "fresh"): (0.0, 1.0)}),
        now=NOW)
    by_key = {c.key: c for c in ranked}

    assert by_key["hub"].heat == 0.0 and by_key["cold"].heat == 0.0
    assert by_key["hub"].score > by_key["cold"].score, (
        "both are never-read, so only the booster can separate them")
    assert [c.key for c in select(ranked, batch=1)] == ["cold"], (
        "the never-read POINT leaves before the never-read HUB")
    assert by_key["fresh"].score > by_key["hub"].score, (
        "a Point read today must still beat a hub nothing has ever read")


# ── 7. the review round's P0/P1s ───────────────────────────────────────────


def test_a_FAILED_re_read_is_never_reported_as_ok():
    """P0 — a broken instrument must not become a PASS.

    `graph_storage._failed_reading` reports `total_mb=0.0` with `ok=False`, so a
    tail that compares `after_mb` against the target would compute "freed
    everything" from a measurement that never happened, and a door keyed on
    `report.ok` would admit the write.
    """
    from tortoise.graph_storage import GraphStorageReading

    graph = FakeGraph(["cold", "colder"])
    folded = LedgerFold()
    for key in ("cold", "colder"):
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)

    readings = iter([
        graph.reading(),
        GraphStorageReading(
            graph_name=graph.name, total_mb=0.0, indices_mb=0.0, samples=0,
            repeats=0, readings_mb=(), min_mb=0.0, max_mb=0.0, spread_mb=0.0,
            measured_at="", ok=False, error="graph query failed"),
    ])

    report = make_room(graph, target_mb=0.0, measure=lambda: next(readings),
                       record_probe=_probe_servable({"cold", "colder"}),
                       folded=folded, now=NOW, batch=1, max_passes=1,
                       dry_run=False)
    assert report.ok is False, report.as_dict()
    assert report.after_mb is None, "a failed reading must not publish a figure"
    assert "re-measurement failed" in (report.reason or "")


def test_rank_ignores_another_tenants_rows():
    """P1 — one tenant's coldness must not decide another tenant's eviction."""
    folded = LedgerFold()
    folded.rows[("acme", "Point", "acme-key")] = StockRow(label="Point", key="acme-key")
    folded.rows[("globex", "Point", "globex-key")] = StockRow(
        label="Point", key="globex-key", read_count=1, last_read_at=_ago(0.0))

    acme = [c.key for c in rank(folded, now=NOW, tenant="acme")]
    assert acme == ["acme-key"], "globex's row must not enter acme's ranking"


def test_a_hook_whose_re_read_is_UNMEASURABLE_still_serves_the_write():
    """P1 — an exception path may not turn a served write into a refusal.

    Without the hook this write is served via the `#13829` fold denial. With the
    hook, the post-eviction re-read can come back unusable (here: NaN) — and that
    must leave the ORIGINAL reading in force, not raise `QuotaCheckError` about a
    figure nobody had before the hook ran.
    """
    figures = iter([244.0, float("nan")])

    def read(org: str) -> MeterReading:
        return MeterReading(used=next(figures, 244.0),
                            measured_at=datetime.now(UTC).isoformat(),
                            estimated=True)

    # Declared truth-carried: today's behaviour is SERVED with a fold denial.
    from tortoise.allowance_gate import cache_fold_denial, clear_cache_fold_denial
    clear_cache_fold_denial()
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters={"graph_storage": read}, truth_carried=True,
                       make_room=lambda dim, org, allowance, stop: True)
    denial = cache_fold_denial()
    assert denial is not None, (
        "the write must still be served on the #13829 arm — the failed re-read "
        "keeps the original reading")
    assert denial.dimension == "graph_storage"


def test_a_peer_delete_inside_the_window_is_not_counted_as_ours():
    """P1 — `nodes_evicted` must be the STATEMENT's count, not the complement's."""
    from tortoise.cache_evictor import evict_selected

    class _PeerRacingGraph(FakeGraph):
        """Removes another planned node just before our DELETE runs."""

        def query(self, statement: str, params: dict):
            if "DETACH DELETE" in statement and not getattr(self, "_raced", False):
                self._raced = True
                victim = self.resident.pop(1, None)  # a peer got there first
                assert victim == "a"
            return super().query(statement, params)

    graph = _PeerRacingGraph(["a", "b"])
    outcome = evict_selected(
        graph,
        [Candidate(node_id=1, key="a", population="Point"),
         Candidate(node_id=2, key="b", population="Point")],
        record_probe=_probe_servable({"a", "b"}),
        dry_run=False,
    )
    assert len(outcome.deleted) == 1, (
        f"our statement removed one node, so one node is ours: {outcome.as_dict()}")
    # ⚠️ WHICH node is not knowable — the engine returns a count, not a set — so the
    # report names the count it can prove and flags the batch as unverified.
    assert outcome.delete_unverified is True


def test_the_record_probe_is_asked_for_the_GRAPH_label_not_the_family():
    """P2 — a probe keyed on `candidate.population` must see `Point`, not `point`.

    `population` is the one label-carrying field a `record_probe` receives, and the
    natural probe maps it to the record's own label. Fed the lowercased FAMILY it
    answered `False` for every candidate, so eviction deleted nothing and the
    report blamed the pass bound — fail-closed, and invisible.
    """
    graph = FakeGraph(["cold"])
    folded = _fold({("Point", "cold"): (None, 8.0)})
    seen: list[str] = []

    def probe(candidate: Candidate) -> bool:
        seen.append(candidate.population)
        return candidate.population == "Point"  # the record's real label

    report = make_room(graph, target_mb=0.0, measure=graph.reading,
                       record_probe=probe, folded=folded, now=NOW,
                       dry_run=False)
    assert seen and set(seen) == {"Point"}, seen
    assert report.removed == 1, report.as_dict()


def test_an_all_pinned_batch_does_not_claim_a_reader_leased_it():
    """P2 — the all-held reason names the causes that are PRESENT."""
    from tortoise.cache_evictor import evict_selected

    graph = FakeGraph(["a", "b"])
    outcome = evict_selected(
        graph,
        [Candidate(node_id=1, key="a", population="Point"),
         Candidate(node_id=2, key="b", population="Point")],
        record_probe=_probe_servable({"a", "b"}),
        pinned=lambda c: True,
        dry_run=False,
    )
    assert outcome.verdict == "HELD"
    assert "pinned" in outcome.reason
    assert "leased" not in outcome.reason, outcome.reason
