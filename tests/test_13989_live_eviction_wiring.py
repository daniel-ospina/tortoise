"""#15822 — the LIVE meter + the production make-room wiring into the write doors.

THE DEFECT THIS PINS. `#15087`/`#15135` built the policy, the executor and the
gate seam; `#15822` completes the two halves that made them INERT in production:

1. **the meter was the wrong artifact** — `allowance_gate._graph_storage_mb`
   read the durable metering ledger (up to 24 h stale, and summed over retired
   graphs). Evicting the LIVE graph therefore never moved the re-read, which is
   the #13989 measurement: 796 MB against a 102 MB cap, eviction impossible and
   the write refused for ever. `graph_storage.measure_org_live_storage` measures
   the org's ACTIVE graphs LIVE and combines them ORG-WIDE (#11758 keeps the
   allowance per-account, never per-graph).
2. **nothing passed `make_room` to the gate** — `quota.enforce_org_limit`
   called `enforce_allowances` without the hook. It now passes
   `projection_eviction.build_production_make_room(...)`, and ONLY when
   `TORTOISE_PROJECTION_EVICTION_ARMED` is truthy AND the gate's figure is the
   live one (`TORTOISE_LIVE_GRAPH_METER` on, the default — a pass cannot move a
   ledger figure, so arming there would be a destructive no-op).

WHAT IS PINNED HERE, at the coarsest grain that proves the behaviour:

* an over-cap write is genuinely ADMITTED because the projection was evicted —
  through the real gate, with the coldest never-served `:Point` leaving and hot /
  pinned / record-missing nodes held;
* the eviction invalidates the degraded snapshot (`#13123`), flips the `:Meta`
  residency marker to `partial` (`#15546`), and invalidates + re-measures the
  live cache so the gate's re-read SEES the shrink;
* the org total is the sum of ACTIVE graphs only (retired rows are the sweep
  seam's exclusion), and a bounded round can reach cold
  siblings when the write graph cannot absorb the excess alone;
* the kill switch (`ARMED=0`) does nothing, and a `capped`/`pooled`/unobserved
  usage signal REFUSES to rank (fail-closed — never the forbidden ledger);
* `org_quota_state` is strictly READ-ONLY: over cap and armed, it deletes 0;
* a REAL `FalkorProjection` passed as the graph is unwrapped and evicts while
  the `#9124` handle guard is ENFORCING, with the declared eviction write scope.
"""
from __future__ import annotations

import os
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tortoise.allowance_gate import (
    enforce_allowances,
    make_live_graph_storage_meter,
    reset_signal_state_for_tests,
)
from tortoise.graph_storage import GraphStorageReading
from tortoise.projection_eviction import (
    ALLOW_UNOBSERVED_ENV,
    EVICTION_ARMED_ENV,
    _RecordProbe,
    build_production_make_room,
    eviction_armed,
    rank_from_usage_signal,
    reset_production_state_for_tests,
)
from tortoise.quota import org_quota_state
from tortoise.usage_signal import UsageEntry, UsageReading

ORG = "org-15822"
GRAPH = "org_15822"
MB_PER_NODE = 10.0
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

#: ⛔ A LITERAL STAMP IS A CALENDAR BOMB (#9127, third recurrence), AND IT BITES
#: TWICE. (1) The `graph_storage` dimension declares `stale_after_seconds = 24 h`
#: and the REAL gate ages every reading it is handed, so stamping `NOW` into a
#: reading that reaches `enforce_allowances` unarms the cap 24 h after `NOW` —
#: measured at a 24.5 h age: `SERVED (cap unarmed)`. Every gate-facing
#: `measured_at` therefore takes the CLOCK (`_fresh_stamp()`). (2) The PRODUCTION
#: pass ranks with `rank_from_usage_signal(..., now=None)`, which compares
#: `heat()` against the wall clock: frozen `last_served_at` stamps age out of
#: `PRODUCTION_HOT_FLOOR` (measured at +43 d: the served key becomes selectable
#: and `assert "hot" not in graph.deleted` reds on `main` with no code change).
#: `_usage()` therefore stamps with the clock too — there is NO frozen
#: `last_served_at` anywhere in this file. `NOW` remains ONLY as a literal instant
#: where a consumer reads it as data and nothing ages it: `as_of` (whose only
#: would-be ager, `UsageReading.staleness_seconds`, has no caller) and the
#: deliberately-stale `measured_at` the staleness arm builds from it.
def _fresh_stamp() -> str:
    """A `measured_at` the REAL gate can age — the clock, never the frozen NOW."""
    return datetime.now(UTC).isoformat()



# ── fakes ───────────────────────────────────────────────────────────────────


class _FakeGraph:
    """A graph handle that answers the four statements this wiring issues.

    ``MATCH (n:Label) ... RETURN n.<prop>`` (the bounded resident scan),
    ``... RETURN id(n)`` (the resolver), the executor's `DETACH DELETE`
    (id + record key), and the `:Meta` MERGE (the residency declaration).
    """

    def __init__(self, nodes: dict[str, list[str]], name: str = GRAPH) -> None:
        # label -> [keys], with a stable internal id per (label, key).
        self.nodes = {label: list(keys) for label, keys in nodes.items()}
        self.name = name
        self.deleted: list[str] = []
        self.meta: dict[str, object] = {}
        self.lose_delete_reply = False
        self.statements: list[str] = []
        # Optional kind columns per key so a resident scan can carry kind
        # candidates (and therefore exercise altitude resolution).
        self.kind_by_key: dict[str, tuple] = {}
        # Optional seam: called with the requested page size before a resident
        # scan is answered, so a test can age the clock per scan round-trip.
        self.scan_hook: object | None = None
        # Optional RESULTSET_SIZE cap applied to every query reply (without
        # monkeypatching `.query` on the instance, keeping `sdk_privatise` at 0).
        self.cap_result_rows: int | None = None

    # ids are minted positionally over the whole resident set, like the engine
    def _ids(self) -> dict[int, tuple[str, str]]:
        out = {}
        for label in sorted(self.nodes):
            for key in self.nodes[label]:
                out[len(out) + 1] = (label, key)
        return out

    @property
    def node_count(self) -> int:
        return sum(len(keys) for keys in self.nodes.values())

    def reading(self) -> GraphStorageReading:
        total = self.node_count * MB_PER_NODE
        return GraphStorageReading(
            graph_name=self.name, total_mb=total, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(total,), min_mb=total, max_mb=total,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    def query(self, statement: str, params: dict | None = None) -> object:
        params = params or {}
        self.statements.append(statement)

        class _R:
            result_set = []  # noqa: RUF012 — a throwaway fake, not a class

        def _reply(rows: list) -> object:
            _R.result_set = (
                rows[:self.cap_result_rows]
                if self.cap_result_rows is not None
                else rows
            )
            return _R()

        if "MERGE (n:Meta" in statement:
            # ⛔ Not `self.meta.update(...)`: `update` is one of the names
            # `tools/sdk_privatise.py --check` sweeps, and its residue RATCHET
            # counts every untyped `.update(` receiver and REFUSES growth — a
            # plain dict is indistinguishable to the sweep from the SDK's own
            # `update`. Assigning the keys keeps this fake at zero residue.
            for _key, _value in dict(params.get("props") or {}).items():
                self.meta[_key] = _value
            return _reply([])
        if ":Meta" in statement and "DETACH DELETE" not in statement:
            return _reply([[self.meta.get("coverage"), self.meta.get("hot_keys")]])
        if "DETACH DELETE" in statement:
            ids = self._ids()
            removed = 0
            for row in params.get("rows") or []:
                entry = ids.get(int(row["id"]))
                if entry is None:
                    continue
                label, key = entry
                if key != row["key"]:
                    continue
                self.nodes[label].remove(key)
                self.deleted.append(key)
                removed += 1
            if self.lose_delete_reply:
                raise TimeoutError
            return _reply([[removed]])
        if "RETURN collect([k, id(n)" in statement:
            req_keys = set(params.get("keys") or [])
            packed = []
            for node_id, (label, key) in self._ids().items():
                if f":{label}" in statement and key in req_keys:
                    packed.append([key, node_id, 1])
            return _reply([[packed]])
        if "RETURN k, id(n)" in statement:
            req_keys = set(params.get("keys") or [])
            rows = []
            for node_id, (label, key) in self._ids().items():
                if f":{label}" in statement and key in req_keys:
                    rows.append([key, node_id, 1])
            return _reply(rows)
        if "RETURN id(n)" in statement:
            for node_id, (label, key) in self._ids().items():
                if f":{label}" in statement and key == params.get("key"):
                    return _reply([[node_id, 1]])
            return _reply([])
        # the bounded resident scan
        for label in self.nodes:
            if f":{label}" in statement:
                start = params.get("start", 0)
                if self.scan_hook is not None and callable(self.scan_hook):
                    self.scan_hook(int(params["limit"]))
                rows = self.nodes[label][start:start + params["limit"]]
                if self.kind_by_key:
                    rows = [
                        ([key, *self.kind_by_key[key]]
                         if key in self.kind_by_key else key)
                        for key in rows
                    ]
                return _reply([[rows]])
        return _reply([[[]]])


class _FakeDB:
    def __init__(self, graphs: dict[str, _FakeGraph]) -> None:
        self.graphs = graphs
        self.selected: list[str] = []

    def select_graph(self, name: str) -> _FakeGraph:
        self.selected.append(name)
        return self.graphs[name]


class _FakeProj:
    def __init__(self, graph: _FakeGraph, db: _FakeDB) -> None:
        self.g = graph
        self.db = db
        self.graph_name = graph.name


class _FakeSDK:
    def __init__(self, proj: _FakeProj, registry: object | None = None) -> None:
        self._proj = proj
        self._registry = registry
        self._record_tenant = (ORG, "gid-15822")

    def _get_proj(self) -> _FakeProj:
        return self._proj

    def _get_registry(self, *, create: bool = True):
        return self._registry


class _Pins:
    def __init__(self, pinned_keys: set[str]) -> None:
        self.label = "Point"
        self.key_prop = "id"
        self._pinned = pinned_keys
        # ⛔ `.keys` is part of the reading's contract, not an extra: a production
        # pass resolves a `PinBudget` only when a declaration EXISTS (the operator
        # tool's own `if pins.keys:`), so a fake without it models a `PinReading`
        # that cannot be told apart from "no declaration" — and the pass's
        # budget arm became unreachable behind exactly that absence.
        self.keys = frozenset(pinned_keys)

    def gate_reason(self) -> str | None:
        return None

    def gate(self):
        return lambda candidate: candidate.key in self._pinned


def _usage(*served: tuple[str, str], ago_minutes: float = 1.0) -> UsageReading:
    entries = {}
    for label, key in served:
        # ⛔ THE WALL CLOCK, NOT THE FROZEN `NOW` (review cycle 9, P1 — the same
        # calendar bomb the previous round defused on the `measured_at` axis).
        # These entries are ranked by the PRODUCTION path, which calls
        # `rank_from_usage_signal(..., now=None)` and so compares `heat()`
        # against `datetime.now`. A frozen stamp ages out of
        # `PRODUCTION_HOT_FLOOR` and "hot" stops being protected — measured at
        # +43 d, where the served key becomes selectable and
        # `assert "hot" not in graph.deleted` reds on `main` with no code change.
        stamp = (datetime.now(UTC) - timedelta(minutes=ago_minutes)).isoformat()
        entries[(ORG, label, key)] = UsageEntry(
            tenant=ORG, label=label, key=key, last_served_at=stamp,
            first_served_at=stamp, serve_count=3)
    return UsageReading(
        source="test-stream", as_of=NOW.isoformat(), entries=entries,
        served_total=len(served), pruned=0, pruned_before=None, capped=False,
        lines_read=len(served), lines_skipped=0, undated_serves=0,
        unresolved_skips=0, offset=0, replayed=False, stale=False)


def _limits(**overrides) -> dict:
    return {"org_id": ORG, "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


@pytest.fixture(autouse=True)
def _clean_state():
    from tortoise import graph_storage as _gs

    reset_signal_state_for_tests()
    reset_production_state_for_tests()
    # ⛔ THE LIVE CACHES ARE PROCESS-GLOBAL TOO, and leaving them dirty made a
    # test's outcome depend on which test ran before it (review cycle 8, P2): a
    # sibling test warms `_live_names_cache`/`_live_cache`, so a cold-cache test
    # later in the file silently read a population it never enumerated.
    with _gs._live_cache_lock:
        _gs._live_cache.clear()
        _gs._live_names_cache.clear()
    yield
    reset_signal_state_for_tests()
    reset_production_state_for_tests()
    with _gs._live_cache_lock:
        _gs._live_cache.clear()
        _gs._live_names_cache.clear()


@pytest.fixture()
def wiring(monkeypatch):
    """The whole production seam over fakes, returning the pieces a test asserts on."""
    from tortoise import graph_storage

    graph = _FakeGraph({
        "Point": ["cold1", "cold2", "cold3", "cold4", "cold5",
                  "hot", "pinned", "missing"],
        "Object": ["hub1", "hub2"],
    })
    other = _FakeGraph({"Point": ["sibling"]}, name="org_15822_other")
    db = _FakeDB({graph.name: graph, other.name: other})
    sdk = _FakeSDK(_FakeProj(graph, db), registry=object())
    state = {"invalidated": [], "measured": [], "snapshot": [],
             "signal_tenant": "<unread>"}

    # Use the real org meter and cache. Only the engine samples and the
    # registry population are synthetic, independent of the record ID lookup.
    monkeypatch.setattr("tortoise.backup_sweep._sweep_graph_list",
                        lambda *_: [{"graph_name": name} for name in db.graphs])

    def sample(proj):
        state["measured"].append(proj.graph_name)
        return db.graphs[proj.graph_name].reading()

    invalidate = graph_storage.invalidate_live_storage_cache

    def invalidate_and_track(org, name=None):
        state["invalidated"].append((org, name))
        return invalidate(org, name)

    monkeypatch.setattr(graph_storage, "measure_projection_storage", sample)
    monkeypatch.setattr(graph_storage, "invalidate_live_storage_cache", invalidate_and_track)
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_graph_storage",
        lambda _db, name, **_kw: db.graphs[name].reading())
    # The production path reads the signal TENANT-SCOPED (`refresh(tenant=…)`),
    # never `reading()`'s ALL_TENANTS fold — see the assertion in test 1.
    def _refresh(*_args, **kwargs):
        state["signal_tenant"] = kwargs.get("tenant")
        return _usage(("Point", "hot"))

    monkeypatch.setattr("tortoise.usage_signal.refresh", _refresh)
    monkeypatch.setattr(
        "tortoise.projection_eviction._open_record_probe",
        lambda org_id, graph_id, deadline: (
            _RecordProbe(lambda candidate: candidate.key != "missing", lambda: None), lambda: None))
    monkeypatch.setattr(
        "tortoise.resident_pin.read", lambda graph, **_kw: _Pins({"pinned"}))
    # A deployment that DECLARES pins must have a residency window, or the pin
    # control cannot bound what the declaration claims (`PinBudget.resolve`
    # raises, and the pass refuses). Set it here so the fixture models a valid
    # configuration rather than an over-budget claim nobody can measure.
    monkeypatch.setenv("TORTOISE_CACHE_MAX_NODES", "4096")
    monkeypatch.setattr(
        "tortoise.fallback_snapshot.invalidate_graph",
        lambda name: state["snapshot"].append(name) or 1)

    hook = build_production_make_room(sdk, org_id=ORG)
    return {"graph": graph, "db": db, "sdk": sdk, "hook": hook, "state": state,
            "other": other}


# ── 1. the acceptance property: an over-cap write is ADMITTED by evicting ───


def test_an_over_cap_write_is_admitted_because_the_projection_was_evicted(wiring):
    """The end-to-end property, through the REAL gate and the production hook.

    10 nodes x 10 MB = 100 MB… plus the sibling graph — see the assertions. The
    solo cap is 77 MB and the hard stop 115.5 MB; the org measures over the stop,
    the hook evicts, the gate re-reads the live meter, and the write is SERVED.
    The nodes the working set still needs stay resident: hot (served), pinned
    (#14012), and record-missing (#10976 — the executor's per-node gate).
    """
    graph, hook, state = wiring["graph"], wiring["hook"], wiring["state"]
    # 8 Points + 2 Objects in the write graph, 1 Point in the sibling: 110 MB.
    assert graph.node_count == 10

    # (a) the ORDER the policy produces: never-served bulk first, hubs last.
    # The PRODUCTION shape (`now=None`): the entries and the evaluation instant
    # are both the wall clock, so this cannot age into a different answer.
    ranked = rank_from_usage_signal(
        graph, _usage(("Point", "hub1")), tenant=ORG)
    assert ranked[0].label == "point"
    coldest_point = next(c for c in ranked if c.label == "point")
    coldest_object = next(c for c in ranked if c.label == "object")
    assert coldest_point.score < coldest_object.score, (
        "a never-served Point must leave before a never-served Object")

    # (b) the pass, through the gate (used 110 >= stop 115.5? no — bump the cap
    #     down so the org is genuinely past its stop: 77 x 1.5 = 115.5, so use a
    #     smaller allowance to put 110 MB past the stop).
    assert wiring["hook"] is not None
    enforce_allowances(
        _limits(max_graph_storage_mb=70), resource="points",
        meters={"graph_storage": make_live_graph_storage_meter(wiring["sdk"])},
        make_room=hook)

    # The write was SERVED because the projection really shrank.
    assert graph.node_count < 10, graph.nodes
    assert graph.deleted, "nothing was evicted, so nothing was admitted"
    assert "hot" not in graph.deleted
    assert "pinned" not in graph.deleted
    assert "missing" not in graph.deleted

    # `#13123`: the degraded snapshot was invalidated for the graph that shrank.
    assert GRAPH in state["snapshot"]
    # `#15546`: the residency marker is now PARTIAL.
    assert graph.meta.get("coverage") == "partial"
    # The live cache was invalidated for THIS graph and re-measured.
    assert (ORG, GRAPH) in state["invalidated"]
    assert GRAPH in state["measured"]

    # The ranking asked for ONE tenant's partition, not the ALL_TENANTS fold: a
    # pooled reading refuses, so this is what makes the pass possible at all on
    # the multi-tenant hosted stream (#15822 review cycle 2, P1).
    from tortoise.usage_signal import ALL_TENANTS
    assert state["signal_tenant"] == ORG, state["signal_tenant"]
    assert state["signal_tenant"] != ALL_TENANTS

    # (c) the report agrees: the store is open for writes again.
    report = org_quota_state(_limits(max_graph_storage_mb=70), "points",
                             sdk=wiring["sdk"])
    assert report["state"] == "open", report


# ── 2. the org total is ACTIVE graphs only, and an unreachable target stops ──


def test_the_org_total_sums_ACTIVE_graphs_and_a_hopeless_graph_is_not_swept(
        monkeypatch):
    """#11758 is preserved: the cap is the ORG sum, never one graph's size.

    And `shed_target_mb`'s refusal case is honoured: a graph that cannot bring
    the org under the target ON ITS OWN is not swept at all — the #13989
    production shape (a retired graph's bytes are outside this graph's reach).
    """
    from tortoise.graph_storage import measure_org_live_storage

    active = _FakeGraph({"Point": ["a", "b"]}, name="org_x_default")
    custom = _FakeGraph({"Point": ["c"]}, name="org_x_custom")
    db = _FakeDB({active.name: active, custom.name: custom})
    sdk = _FakeSDK(_FakeProj(active, db), registry=object())
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_graph_storage",
        lambda _db, name, **_kw: db.graphs[name].reading())
    rows = [
        {"graph_id": "default", "kind": "default",
         "namespace": active.name, "graph_name": active.name},
        {"graph_id": "g1", "kind": "custom",
         "namespace": custom.name, "graph_name": custom.name},
    ]
    monkeypatch.setattr(
        "tortoise.backup_sweep._sweep_graph_list", lambda source, org: rows)

    combined, per_graph = measure_org_live_storage(ORG, sdk=sdk)
    assert combined is not None and combined.ok
    # 3 nodes over the two ACTIVE graphs, 10 MB each.
    assert combined.total_mb == pytest.approx(30.0)
    assert per_graph == {active.name: 20.0, custom.name: 10.0}

    # A row defect is a REFUSAL, not a silent understatement of the org total.
    # (The name list is cached under the TTL like the readings, so drop it before
    # asserting a NEW enumeration answer.)
    from tortoise import graph_storage as gs
    gs._live_cache.clear()
    gs._live_names_cache.clear()
    bad_rows = [*rows, {"graph_id": "g2", "_invalid": True,
                        "graph_name": "", "_invalid_reason": "id-shaped"}]
    monkeypatch.setattr(
        "tortoise.backup_sweep._sweep_graph_list", lambda source, org: bad_rows)
    assert measure_org_live_storage(ORG, sdk=sdk, force_refresh_graph="none")[0] is None

    # The hopeless-graph arm: the org is 48 MB over a 20 MB target and this graph
    # holds only 2 nodes (20 MB) — the production shape, refused.
    from tortoise.projection_eviction import shed_target_mb
    assert shed_target_mb(20.0, 68.0, 20.0) is None


# ── 3. the kill switch and the fail-closed ranking ──────────────────────────


def test_the_kill_switch_does_nothing_and_an_unusable_signal_never_ranks(
        monkeypatch):
    """⛔ Two independent refusals, both defaulting to NO MUTATION.

    `TORTOISE_PROJECTION_EVICTION_ARMED` is the arming decision (`#13103`); with
    it unset the write door passes NO hook at all. And an order that cannot be
    trusted — a capped stream, a pooled roll-up, an unobserved counter — yields
    NO candidates, so the pass cannot delete the hottest nodes by accident. The
    read ledger is never a fallback (`SEARCH-ARCHITECTURE.md` §7).
    """
    from tortoise import quota

    graphs = {"Point": ["a", "b"]}
    graph = _FakeGraph(graphs)
    sdk = _FakeSDK(_FakeProj(graph, _FakeDB({GRAPH: graph})))

    monkeypatch.delenv(EVICTION_ARMED_ENV, raising=False)
    assert eviction_armed() is False
    _meters, make_room = quota._graph_storage_write_seams(sdk, ORG)
    assert make_room is None, "an unarmed deployment must pass no hook"

    monkeypatch.setenv(EVICTION_ARMED_ENV, "1")
    assert eviction_armed() is True
    _meters, make_room = quota._graph_storage_write_seams(sdk, ORG)
    assert make_room is not None

    base = _usage(("Point", "a"))
    for broken in (
        UsageReading(**{**base.__dict__, "capped": True}),
        UsageReading(**{**base.__dict__, "pooled": True}),
        UsageReading(**{**base.__dict__, "stale": True}),
        UsageReading(**{**base.__dict__, "lines_skipped": 2}),
        # ⛔ THE FIFTH UNTRUSTWORTHY CLASS, AND THE ONLY ONE `orderable` DOES
        # NOT SEE (review cycle 12, P3). An entry the window dropped for having
        # no parseable time is a key the counter can no longer place, and
        # `UsageReading.orderable` does not mention it (`usage_signal.py:1018-
        # 1034`: capped/pooled/stale/served_total/entries/lines_skipped), so
        # this reading IS orderable and the refusal lives only in
        # `rank_from_usage_signal`'s own `hard_block`. Without this row that arm
        # could be deleted with the whole suite green — and the class it guards
        # is served-but-undatable, scored `heat=0.0` and deleted FIRST, i.e. the
        # creation-recency fallback `usage_signal` exists to remove.
        UsageReading(**{**base.__dict__, "pruned_undated": 1}),
    ):
        assert rank_from_usage_signal(graph, broken, tenant=ORG) == []
    # Unobserved: ranked ONLY behind the explicit escape.
    monkeypatch.delenv(ALLOW_UNOBSERVED_ENV, raising=False)
    assert rank_from_usage_signal(graph, _usage(), tenant=ORG) == []
    monkeypatch.setenv(ALLOW_UNOBSERVED_ENV, "1")
    assert [c.key for c in rank_from_usage_signal(graph, _usage(), tenant=ORG)]


def test_an_unattributable_or_pooled_stream_never_ranks():
    """The two shapes that would delete the HOTTEST nodes, both fail closed.

    (a) A reading that is pooled across tenants is already refused by
    `orderable`; (b) a reading whose serves all carry `tenant=None` (no auth
    context when the serve was recorded) has ONE partition and is `orderable`,
    but NONE of its entries is this tenant's — scoring it would make every
    resident key look never-served and delete an arbitrary slice including the
    hottest. That case must refuse too.
    """
    graph = _FakeGraph({"Point": ["cold1", "hot1"]})
    pooled = _usage(("Point", "hot1"))
    entries = dict(pooled.entries)
    entries[("other-org", "Point", "cold1")] = entries[(ORG, "Point", "hot1")]
    pooled_two = UsageReading(**{**pooled.__dict__, "entries": entries,
                                 "served_total": 2, "pooled": True})
    assert rank_from_usage_signal(graph, pooled_two, tenant=ORG) == []

    unattributable = _usage(("Point", "hot1"))
    entries = {((None, label, key)): entry
               for (_t, label, key), entry in unattributable.entries.items()}
    anonymous = UsageReading(**{**unattributable.__dict__, "entries": entries})
    assert anonymous.orderable is True, "the premise: one partition, so orderable"
    assert rank_from_usage_signal(graph, anonymous, tenant=ORG) == []


# ── 4. a REAL projection, with the handle guard ENFORCING ───────────────────


def _has_falkor() -> bool:
    try:
        from redislite.falkordb_client import FalkorDB  # noqa: F401
    except ImportError:
        return False
    return True


def _tmp(name: str) -> str:
    return os.path.join(tempfile.mkdtemp(prefix="tortoise_15822_"), name)


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_a_real_projection_evicts_under_the_ENFORCING_handle_guard(monkeypatch):
    """#9124: the pass is a DECLARED writer, and the projection is unwrapped.

    Before `#15822` this was two failures at once: a `FalkorProjection` was not
    a graph handle (every candidate unresolvable), and the deletes it would have
    issued were UNDECLARED writes that the handle guard refuses once armed. The
    assertions are deliberately blunt: the nodes are gone, no
    `DirectCacheWriteRefused`/`TypeError` was raised, and the `:Meta` marker was
    written — so the declared eviction scope is what let both through.
    """
    from tortoise import projection as projection_mod
    from tortoise.projection import FalkorProjection
    from tortoise.projection_eviction import make_room
    from tortoise.read_ledger import LedgerFold, StockRow

    proj = FalkorProjection(_tmp("evict.db"), graph_name="evict_15822")
    try:
        for i in range(3):
            proj.g._query(f"CREATE (:Point {{id:'k{i}'}})")
        # A journal binding is what makes the handle guard answer at all.
        proj._bind_journal(_tmp("journal.jsonl"))
        monkeypatch.setattr(projection_mod, "_HANDLE_GUARD_ENFORCES", True)

        folded = LedgerFold()
        for i in range(3):
            folded.rows[(None, "Point", f"k{i}")] = StockRow(
                label="Point", key=f"k{i}")

        from tortoise.graph_storage import GraphStorageReading

        def measure() -> GraphStorageReading:
            # ⛔ COUNT THE DATA POPULATION (`:Point`), not every node: the #15546
            # residency marker is a `:Meta` node this pass may create, and a
            # whole-graph count makes the byte target depend on the marker's
            # timing rather than on what the pass deleted.
            count = int(proj.g._query(
                "MATCH (n:Point) RETURN count(n)").result_set[0][0])
            total = float(count) * 40.0
            return GraphStorageReading(
                graph_name=proj.graph_name, total_mb=total, indices_mb=0.0,
                samples=1, repeats=1, readings_mb=(total,), min_mb=total,
                max_mb=total, spread_mb=0.0, measured_at=_fresh_stamp(),
                ok=True, error=None)

        # The projection also holds its own `:Meta` node (40 MB here), so this
        # target is "everything the pass may delete", not zero.
        report = make_room(
            proj, target_mb=40.0, measure=measure,
            record_probe=lambda candidate: True, folded=folded,
            batch=10, max_passes=3, dry_run=False)

        assert report.removed == 3, report.as_dict()
        assert report.ok is True, report.as_dict()
        rows = proj.g._query("MATCH (n:Point) RETURN count(n)").result_set
        assert int(rows[0][0]) == 0
        # #15546 — the pass re-declared the marker PARTIAL on the real graph.
        # `declare_residency` writes `coverage` + `hot_keys` (the source is the
        # reader's provenance, not a stored property) — so the marker is pinned
        # by the facts it carries: PARTIAL, and claiming no key.
        meta = proj.g._query(
            "MATCH (n:Meta {key:'residency'}) RETURN n.coverage, n.hot_keys"
        ).result_set
        assert meta and meta[0][0] == "partial", meta
        assert not meta[0][1], meta
    finally:
        proj.close()


# ── 5. the health report is strictly READ-ONLY ──────────────────────────────


def test_org_quota_state_is_strictly_read_only_even_when_armed(wiring,
                                                              monkeypatch):
    """⛔ A health poll must never delete, and must never OPEN a projection.

    The report re-states the gate's decision (so an over-cap org reads `closed`,
    not `open`), but it is not a write door: it must not perform an eviction, and
    — review P2 — it must not measure either. Constructing the projection runs
    `_auto_health_recover()` (which CREATES a missing graph) and
    `_ensure_indexes()` (schema DDL), so a poll holding the LIVE meter would mint
    graphs and run DDL for every org it reports on. The report reads the cache the
    write door populated instead. This test's old shape could not see that: its
    fake SDK already had `_proj` set, so no attach was ever possible.
    """
    monkeypatch.setenv(EVICTION_ARMED_ENV, "1")
    graph = wiring["graph"]
    before = graph.node_count

    class _ColdSDK:
        """The production shape for a poll: nothing has opened the projection."""

        def __init__(self) -> None:
            self._proj = None
            self.opened = 0

        def _get_proj(self):  # pragma: no cover — it must never be reached
            self.opened += 1
            raise AssertionError(
                "the read-only quota report opened a projection (DDL + a "
                "possible graph mint on a health poll)")

    cold = _ColdSDK()
    # No limit at all: the gate would never consult the storage dimension here,
    # which is the population the defect was measured on.
    unreported = org_quota_state(_limits(), "points", sdk=cold)
    assert cold.opened == 0, "the report opened a projection with no cap to check"
    assert unreported["state"] in {"open", "not_applicable"}, unreported

    # A COLD cache with a cap configured: the report cannot measure, so it must
    # SAY the dimension is unmeasured rather than present a measured `open`.
    cold_cache = org_quota_state(_limits(max_graph_storage_mb=70), "points",
                                 sdk=cold)
    assert cold.opened == 0, "the report opened a projection to check a cap"
    assert cold_cache["state"] == "open", cold_cache
    assert cold_cache.get("dimension_unmeasured") == "graph_storage", cold_cache

    # A WARM cache (what the write doors populate) is the arm the report is for:
    # it reads the same figure the gate refuses on, with no projection at all.
    from tortoise import graph_storage as gs

    # BOTH active graphs, or the org total is understated and the report would
    # read `open` for a different reason than the one under test.
    live_graphs = list(wiring["db"].graphs.values())
    for active in live_graphs:
        gs._live_cache[(ORG, active.name)] = (time.monotonic(), active.reading())
    gs._live_names_cache[ORG] = (
        time.monotonic(), [active.name for active in live_graphs])
    try:
        report = org_quota_state(_limits(max_graph_storage_mb=70), "points",
                                 sdk=cold)
        assert cold.opened == 0, "the report opened a projection on a warm cache"
        assert report["state"] == "closed", report
        assert report.get("dimension_unmeasured") is None, report
        # The refused FIGURE is the cached one (110 MB: both active graphs), which
        # is what proves the report read the cache rather than guessing.
        assert report.get("dimension_used") == 110.0, report

        # ⛔ A TIER WHOSE CAP IS `0` (`free`/`anon`) IS UNARMED, NOT UNMEASURED.
        # `zero_means_unarmed` makes the cap unable to bind, so naming the
        # dimension would caveat every poll for a limit that does not exist.
        free_tier = org_quota_state(_limits(max_graph_storage_mb=0), "points",
                                    sdk=cold)
        assert free_tier.get("dimension_unmeasured") is None, free_tier

        # ⛔ A STALE SNAPSHOT IS UNMEASURED TOO — and that was the other half of
        # the false green: `peek` no longer TTL-checks (a 6-hourly sweep must be
        # able to read the write cache), so the age is the consumer's job, and
        # the gate's own bound for this dimension is 24 h. Without this arm the
        # report published a day-old figure as measured.
        stale = (NOW - timedelta(hours=25)).isoformat()
        for active in live_graphs:
            gs._live_cache[(ORG, active.name)] = (
                time.monotonic(), replace(active.reading(), measured_at=stale))
        stale_report = org_quota_state(_limits(max_graph_storage_mb=70),
                                       "points", sdk=cold)
        assert cold.opened == 0, "the report opened a projection on a stale cache"
        assert stale_report["state"] == "open", stale_report
        assert stale_report.get("dimension_unmeasured") == "graph_storage", (
            stale_report)
    finally:
        gs._live_cache.clear()
        gs._live_names_cache.clear()

    assert graph.node_count == before, "the read-only report evicted nodes"
    assert graph.deleted == []
    assert wiring["state"]["invalidated"] == []


# ── 6. the live cache itself, and the pass's own stop rules ─────────────────


def test_the_live_cache_serves_the_window_and_a_forced_graph_re_measures(monkeypatch):
    """⛔ The cache is the seam that makes the gate's re-read SEE the shrink.

    A stale entry here re-creates the #13989 defect one layer up: the pass
    deletes, the gate re-reads a cached pre-eviction figure, and refuses anyway.
    So: a warm reading answers for its siblings, ``force_refresh_graph`` re-reads
    exactly one graph, and invalidating one graph makes the next call re-measure
    it — with the name ENUMERATION cached too, because it is I/O on a write door.
    """
    from tortoise import graph_storage as gs

    calls: list[str] = []
    first = _FakeGraph({"Point": ["a"]}, name="org_cache_default")
    second = _FakeGraph({"Point": ["b"]}, name="org_cache_custom")
    db = _FakeDB({first.name: first, second.name: second})
    sdk = _FakeSDK(_FakeProj(first, db), registry=object())
    rows = [
        {"graph_id": "default", "kind": "default",
         "namespace": first.name, "graph_name": first.name},
        {"graph_id": "g1", "kind": "custom",
         "namespace": second.name, "graph_name": second.name},
    ]
    monkeypatch.setattr(
        "tortoise.backup_sweep._sweep_graph_list", lambda source, org: rows)

    def _measure(_db, name, **_kw):
        calls.append(name)
        return db.graphs[name].reading()

    monkeypatch.setattr("tortoise.graph_storage.measure_graph_storage", _measure)
    gs._live_cache.clear()
    gs._live_names_cache.clear()

    combined, per_graph = gs.measure_org_live_storage(ORG, sdk=sdk)
    assert combined is not None and combined.total_mb == pytest.approx(20.0)
    assert calls == [first.name, second.name]
    assert per_graph == {first.name: 10.0, second.name: 10.0}

    # Warm: neither graph is re-measured (the names are not re-enumerated either).
    assert gs.measure_org_live_storage(ORG, sdk=sdk)[0].total_mb == pytest.approx(20.0)
    assert calls == [first.name, second.name]

    # Forced: exactly ONE graph is re-read.
    gs.measure_org_live_storage(ORG, sdk=sdk, force_refresh_graph=first.name)
    assert calls == [first.name, second.name, first.name]

    # Invalidation of one graph re-reads exactly that graph next time.
    gs.invalidate_live_storage_cache(ORG, second.name)
    gs.measure_org_live_storage(ORG, sdk=sdk)
    assert calls == [first.name, second.name, first.name, second.name]


def _fold_of(*keys: str):
    from tortoise.read_ledger import LedgerFold, StockRow

    folded = LedgerFold()
    for key in keys:
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)
    return folded


def test_the_pass_stops_on_a_PLATEAU_and_on_its_wall_time_budget():
    """⛔ Two refusal-to-continue rules, both cheaper than a pointless delete.

    A pass that removed nodes and measures no smaller is not progressing, and
    another batch removes more of the graph for a figure it cannot reach. And a
    budget of zero must still stop after the pass that was already running — the
    bound is checked between passes, so the write door is never made to wait for
    a pass it did not ask for.

    Four flat deleting passes must cumulatively cover the 4 MiB evidence threshold.
    """
    from tortoise.graph_storage import GraphStorageReading
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(5000)]
    graph = _FakeGraph({"Point": nodes})

    def _flat() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    plateau = make_room(
        graph, target_mb=0.0, measure=_flat, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=750, max_passes=5, time_budget_s=60, dry_run=False)
    # ⛔ ASSERT THE OBSERVABLE FACTS, not the composed sentence (review cycle 3,
    # P2): a rewording must not redden the test that protects the behaviour —
    # stop once the stalled passes have cumulatively removed enough to cover the
    # whole-MB meter step.
    assert plateau.removed == 3000, plateau.as_dict()
    assert plateau.passes == 4, plateau.as_dict()
    assert plateau.after_mb == 100.0
    assert plateau.ok is False, plateau.as_dict()
    assert "reclamation plateau" in (plateau.reason or "")

    half = {"value": 100.0}

    def _half() -> GraphStorageReading:
        # Emit the CURRENT figure, then shrink once: never reaches the target,
        # and NOT a plateau (the second pass measures smaller than the first, so
        # only the wall-time bound can stop it).
        value = half["value"]
        half["value"] = max(50.0, value - 50.0)
        return GraphStorageReading(
            graph_name=graph.name, total_mb=value, indices_mb=0.0,
            samples=1, repeats=1, readings_mb=(value,),
            min_mb=value, max_mb=value, spread_mb=0.0,
            measured_at=_fresh_stamp(), ok=True, error=None)

    timed = make_room(
        _FakeGraph({"Point": ["a", "b", "c"]}), target_mb=0.0, measure=_half,
        record_probe=lambda c: True, folded=_fold_of("a", "b", "c"),
        batch=1, max_passes=4, time_budget_s=0.0, dry_run=False)
    # One pass (the one the caller waits for), then the spent budget stops the
    # loop — asserted as the facts, not the log sentence.
    assert timed.passes == 1, timed.as_dict()
    assert timed.removed == 1, timed.as_dict()
    assert timed.after_mb == 50.0
    assert timed.ok is False, timed.as_dict()


def test_a_quantized_meter_does_not_falsely_abort_on_a_sub_mb_pass():
    """⛔ #16406: `GRAPH.MEMORY USAGE` rounds the total to whole MB.

    One pass deleting `batch=250` nodes frees ~0.5 MB here, which cannot cross a
    1 MB integer boundary — `int(real_mb)` reads unchanged after pass 1 while the
    reclamation is real. The loop must NOT abort on pass 1: it keeps making
    progress across passes and drains to the target once the cumulative deletes
    cross the boundary.
    """
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(2400)]
    graph = _FakeGraph({"Point": nodes})
    # 2400 * 0.002 = 4.8 MB; a 250-node pass frees 0.5 MB, too small to cross a
    # whole-MB boundary on its own.
    mb_per_node = 0.002

    def _quantized() -> GraphStorageReading:
        total = int(graph.node_count * mb_per_node)  # the 1 MB quantization
        return GraphStorageReading(
            graph_name=graph.name, total_mb=float(total), indices_mb=0.0,
            samples=1, repeats=1, readings_mb=(float(total),),
            min_mb=float(total), max_mb=float(total), spread_mb=0.0,
            measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=3.0, measure=_quantized, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=250, max_passes=4, dry_run=False)

    # Pass 1 frees 0.5 MB (4.8 -> 4.3) but `int()` reads 4 both times — the
    # false plateau. The loop must continue, and pass 2 crosses the boundary
    # (3.8 -> 3) and reaches the target.
    assert report.ok is True, report.as_dict()
    assert report.removed == 500, report.as_dict()
    assert report.passes == 2, report.as_dict()


def test_a_measured_rate_plateau_waits_for_the_quantization_step():
    """At 200 nodes per pass, the 4 MiB evidence threshold takes 15 passes."""
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(4000)]
    graph = _FakeGraph({"Point": nodes})

    def _floor() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=95.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=10.0, measure=_floor, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=200, max_passes=16, time_budget_s=60, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" in (report.reason or ""), report.as_dict()
    assert report.passes == 15, report.as_dict()
    assert report.removed == 3000, report.as_dict()
    assert graph.node_count == 1000, graph.node_count


def test_a_held_all_pass_is_neutral_and_never_read_as_a_plateau():
    """⛔ A held-all pass removed nothing: its diagnosis is `no evictable
    candidates left`, never `reclamation plateau` (#16406 review P3).
    """
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(300)]
    graph = _FakeGraph({"Point": nodes})

    def _flat() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=10.0, measure=_flat, record_probe=lambda c: False,
        folded=_fold_of(*nodes), batch=250, max_passes=4, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert report.removed == 0, report.as_dict()
    assert "no evictable candidates left" in (report.reason or ""), report.as_dict()
    assert "reclamation plateau" not in (report.reason or ""), report.as_dict()


def test_a_neutral_pass_that_observed_a_shrink_restarts_the_stalled_evidence():
    """⛔ An observed shrink (even on a held-all pass — asynchronous index GC)
    is real reclamation: the prior stalled deletions are no longer evidence of
    an unreclaimed plateau, so the streak restarts. Keeping them would let
    372 post-shrink deletions at the measured 186-node low end trip the 1 MB
    threshold (372 ≈ 0.53 MiB) — the false plateau #16406 fixes.
    """
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(2000)]
    graph = _FakeGraph({"Point": nodes})
    readings = iter([100.0, 100.0, 100.0, 50.0, 50.0, 50.0, 50.0])

    def _meter() -> GraphStorageReading:
        value = next(readings)
        return GraphStorageReading(
            graph_name=graph.name, total_mb=value, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(value,), min_mb=value, max_mb=value,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    calls = {"n": 0}

    def _hold_third_pass(c) -> bool:
        index = calls["n"]
        calls["n"] += 1
        return not (372 <= index < 558)

    report = make_room(
        graph, target_mb=10.0, measure=_meter, record_probe=_hold_third_pass,
        folded=_fold_of(*nodes), batch=186, max_passes=6, dry_run=False)

    # Passes 1–2 stall (372), pass 3 is held-all and observes 100→50 (reset),
    # passes 4–6 stall (558 < 732): WITHOUT the reset the plateau would fire on
    # pass 5 (744 ≥ 732), after only 372 post-shrink deletions.
    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" not in (report.reason or ""), report.as_dict()
    assert report.passes == 6, report.as_dict()
    assert report.removed == 930, report.as_dict()


def test_a_plateau_at_the_measured_low_end_still_fires_within_the_pass_bound():
    """At the measured low end of 186 nodes per pass, the threshold takes 16 passes."""
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(4000)]
    graph = _FakeGraph({"Point": nodes})

    def _floor() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=95.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=10.0, measure=_floor, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=186, max_passes=17, time_budget_s=60, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" in (report.reason or ""), report.as_dict()
    assert report.passes == 16, report.as_dict()
    assert report.removed == 2976, report.as_dict()


def test_a_shrinking_pass_resets_the_stalled_evidence():
    """⛔ A pass that removed nodes AND measured smaller clears the stalled
    streak: a prior plateau's evidence must not carry across real reclamation
    and fire early on the next flat pass.
    """
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(2000)]
    graph = _FakeGraph({"Point": nodes})
    readings = iter([100.0, 100.0, 100.0, 90.0, 90.0, 90.0])

    def _meter() -> GraphStorageReading:
        value = next(readings)
        return GraphStorageReading(
            graph_name=graph.name, total_mb=value, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(value,), min_mb=value, max_mb=value,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=10.0, measure=_meter, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=300, max_passes=5, dry_run=False)

    # Passes 1–2 stall (600 nodes), pass 3 shrinks and resets, passes 4–5 stall
    # (600 nodes, below the threshold): WITHOUT the reset the pre-shrink
    # evidence would trip the plateau on pass 4.
    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" not in (report.reason or ""), report.as_dict()
    assert report.passes == 5, report.as_dict()
    assert report.removed == 1500, report.as_dict()


def test_a_genuine_plateau_still_stops_and_never_empties_the_graph():
    """A flat index floor stops the drain after four sufficiently large passes."""
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(4000)]
    graph = _FakeGraph({"Point": nodes})

    def _floor() -> GraphStorageReading:
        # The index floor: total is pinned regardless of node deletions.
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=95.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = make_room(
        graph, target_mb=10.0, measure=_floor, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=750, max_passes=5, time_budget_s=60, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" in (report.reason or "")
    assert report.removed == 3000, report.as_dict()
    assert report.passes == 4, report.as_dict()
    # ⛔ It must NOT empty the graph: a quarter of the nodes remain.
    assert graph.node_count == 1000, graph.node_count


def test_a_large_batch_still_waits_for_the_four_pass_floor(monkeypatch):
    """One large batch crosses the volume threshold but four deleting passes are required."""
    from types import SimpleNamespace

    from tortoise import cache_evictor
    from tortoise import projection_eviction as pe

    # Exercise the pass floor independently of how fast the fake graph runs.
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)

    nodes = [f"k{i}" for i in range(13000)]
    graph = _FakeGraph({"Point": nodes})

    def _flat() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    report = pe.make_room(
        graph, target_mb=0.0, measure=_flat, record_probe=lambda c: True,
        folded=_fold_of(*nodes), batch=3000, max_passes=5, time_budget_s=60, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" in (report.reason or ""), report.as_dict()
    assert report.passes == 4, report.as_dict()
    assert report.removed == 12000, report.as_dict()


def test_a_held_all_flat_pass_neither_resets_nor_advances_the_stalled_streak():
    """A held pass between deleting passes leaves the plateau streak unchanged."""
    from tortoise.projection_eviction import make_room

    nodes = [f"k{i}" for i in range(5000)]
    graph = _FakeGraph({"Point": nodes})

    def _flat() -> GraphStorageReading:
        return GraphStorageReading(
            graph_name=graph.name, total_mb=100.0, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(100.0,), min_mb=100.0, max_mb=100.0,
            spread_mb=0.0, measured_at=_fresh_stamp(), ok=True, error=None)

    calls = {"n": 0}

    def _hold_second_pass(c) -> bool:
        index = calls["n"]
        calls["n"] += 1
        return not (800 <= index < 1600)

    report = make_room(
        graph, target_mb=0.0, measure=_flat, record_probe=_hold_second_pass,
        folded=_fold_of(*nodes), batch=800, max_passes=6, time_budget_s=60, dry_run=False)

    assert report.ok is False, report.as_dict()
    assert "reclamation plateau" in (report.reason or ""), report.as_dict()
    assert report.passes == 5, report.as_dict()
    assert report.removed == 3200, report.as_dict()


def test_eviction_requires_verified_partial_before_losing_a_point(monkeypatch):
    """Inject transport failures and competing declarations on a disposable graph."""
    from types import SimpleNamespace

    from tests._live_utils import _skip_unless_live_uri
    from tortoise import cache_evictor
    from tortoise.cache_projection import declared_key
    from tortoise.projection import FalkorProjection
    from tortoise.projection_eviction import make_room
    from tortoise.record_serve import point_residency
    from tortoise.residency import (
        ResidencyDeclaration,
        declare_residency,
        read_declaration,
    )

    _skip_unless_live_uri()
    name = f"test_16165_{os.urandom(8).hex()}"
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    hot_key = declared_key("Point", "cold")
    proj = FalkorProjection.from_uri(os.environ["TORTOISE_DB_URI"], graph_name=name)
    graph = proj.g
    leases = cache_evictor.ReadLeases()
    monkeypatch.setattr(cache_evictor, "ReadLeases", lambda: leases)
    marker = "MATCH (m:Meta {key:'residency'}) "
    original = graph._query
    candidate = "MATCH (n:Point {id:'cold'}) RETURN id(n)"

    def present():
        return bool(graph._query(candidate).result_set)

    def measure():
        return _FakeGraph({"Point": ["cold"] if present() else []}, name=name).reading()

    def run(handle=graph, **kwargs):
        return make_room(handle, target_mb=0, measure=measure, folded=_fold_of("cold"),
                         record_probe=kwargs.pop("record_probe", lambda c: True),
                         dry_run=kwargs.pop("dry_run", False), **kwargs)

    class WorkerInterrupted(BaseException):
        pass

    def inject(statement, params=None, **kw):
        if "MERGE (n:Meta" in statement:
            if fault == "write":
                raise TimeoutError
            result = original(statement, params, **kw)
            if fault == "lost-write-reply":
                raise TimeoutError
            if fault == "lease":
                leases.acquire(node_id)
            if fault == "deadline":
                clock.monotonic = lambda: 11.0
            if fault == "lost-lock":
                clock.locked = False
            if fault == "bad-keys":
                graph._query(marker + "SET m.hot_keys=[$key]", {"key": hot_key})
            if fault == "bad-coverage":
                graph._query(marker + "SET m.coverage='complete'")
            if fault == "duplicate":
                graph._query("CREATE (:Meta {key:'residency',coverage:'partial',hot_keys:[]})")
            return result
        if "DETACH DELETE" in statement:
            if fault == "late-keys":
                graph._query(marker + "SET m.hot_keys=[$key]", {"key": hot_key})
            if fault == "late-complete":
                graph._query(marker + "SET m.coverage='complete'")
            if fault == "late-duplicate":
                graph._query("CREATE (:Meta {key:'residency',coverage:'partial',hot_keys:[]})")
            if fault == "interrupt":
                original(statement, params, **kw)
                raise WorkerInterrupted
        elif ":Meta" in statement:
            if fault == "readback":
                raise TimeoutError
            if fault in ("bad-keys", "bad-coverage", "duplicate"):
                # A competing repair after a bad read cannot make that read
                # evidence. Isolate readback refusal from the DELETE predicate.
                reply = original(statement, params, **kw)
                graph._query(marker + "DELETE m")
                graph._query("CREATE (:Meta {key:'residency',coverage:'partial',hot_keys:[]})")
                return SimpleNamespace(result_set=reply.result_set[:1])
        elif fault == "capped" and (
            (params or {}).get("key") == "cold"
            or "cold" in ((params or {}).get("keys") or ())
        ):
            return SimpleNamespace(result_set=original(statement, params, **kw).result_set[:1])
        return original(statement, params, **kw)

    def verify_lock():
        if not clock.locked:
            raise RuntimeError("transaction lost")

    def lease_during_probe(candidate):
        leases.acquire(candidate.node_id)
        return True

    transport = SimpleNamespace(query=inject, name=name)
    try:
        node_id = graph._query("CREATE (n:Point {id:'cold'}) RETURN id(n)").result_set[0][0]
        for initial in (ResidencyDeclaration(), ResidencyDeclaration(
                coverage="partial", hot_keys=frozenset({hot_key}))):
            declare_residency(graph, initial)
            before = read_declaration(graph)
            assert before.source == "meta:residency" and before.hot_keys == initial.hot_keys
            for options in ({"dry_run": True}, {"record_probe": lambda c: False},
                            {"pinned": lambda c: True}, {"record_probe": lease_during_probe}):
                run(**options)
                assert present() and read_declaration(graph) == before
            leases.release(node_id)
        # A one-row response cap must not turn ambiguity into proof. A
        # sibling can also arrive after resolution but before the mutation.
        def add_sibling():
            graph._query("CREATE (:Point {id:'cold', sibling:true})")

        for fault in ("capped", "late-sibling"):
            declare_residency(graph, ResidencyDeclaration())
            if fault == "capped":
                add_sibling()
            report = run(transport, before_delete=add_sibling if fault == "late-sibling" else lambda: None)
            assert len(graph._query(candidate).result_set) == 2 and not report.removed, fault
            if fault == "capped":
                assert read_declaration(graph).coverage == "complete"
            graph._query("MATCH (n:Point {sibling:true}) DELETE n")

        for fault in ("write", "lost-write-reply", "readback", "bad-keys", "bad-coverage", "duplicate",
                      "lease", "late-complete", "late-keys", "late-duplicate"):
            graph._query(marker + "DELETE m")
            declare_residency(graph, ResidencyDeclaration())
            report = run(transport)
            assert present() and not report.ok and not report.removed, fault
            if fault == "lease":
                leases.release(node_id)

        for fault, error in (("deadline", TimeoutError), ("lost-lock", RuntimeError)):
            clock = SimpleNamespace(monotonic=lambda: 1.0, locked=True)
            graph._query(marker + "DELETE m")
            declare_residency(graph, ResidencyDeclaration())
            with monkeypatch.context() as m:
                m.setattr(cache_evictor, "time", clock)
                try:
                    report = run(transport, before_delete=verify_lock, deletion_deadline=10.0)
                except error:
                    pass  # The production hook contains transaction and deadline failures.
                else:
                    assert not report.removed and not report.ok
            assert present(), fault

        graph._query(marker + "DELETE m")
        declare_residency(graph, ResidencyDeclaration())
        fault = "interrupt"
        with pytest.raises(WorkerInterrupted):
            run(transport)
        assert not present()
        assert point_residency(graph, found=False, key="cold") == "not-hot"

        # A graph may cap replies to a single row. The sweep must still
        # reach an eligible tail without losing pins or their neighbours.
        from tortoise import resident_pin

        def capped_query(statement, params=None):
            return SimpleNamespace(result_set=original(statement, params).result_set[:1])

        capped = SimpleNamespace(query=capped_query, name=name)
        graph._query("CREATE (:Point {id:'a'}), (:Point {id:'z'})-[:REF]->(:Point {id:'near'}), "
                     "(:Point {id:'ready'}), (:Meta {key:'pins', label:'Point', key_prop:'id', keys:['a','z']})")
        pins = resident_pin.read(capped)
        assert pins.closure == {"a", "z", "near"}
        ranked = rank_from_usage_signal(capped, _usage(("Point", "a")), tenant=ORG)

        def measure_points():
            rows = graph._query("MATCH (n:Point) RETURN n.id").result_set
            return _FakeGraph({"Point": [row[0] for row in rows]}, name=name).reading()

        make_room(capped, target_mb=0, measure=measure_points, ranked=ranked, pinned=pins.gate(),
                  record_probe=lambda c: True, before_delete=lambda: None, dry_run=False)
        assert sorted(graph._query("MATCH (n:Point) RETURN n.id").result_set) == [
            ["a"], ["near"], ["z"]]
        graph._query("CREATE (:Meta {key:'pins', label:'Point', key_prop:'id', keys:['ready']})")
        assert not resident_pin.read(capped).readable
    finally:
        proj.close()


def test_an_UNVERIFIED_delete_still_declares_PARTIAL_coverage(wiring):
    """⛔ An UNVERIFIED delete may have removed rows — declare `partial` (#15546).

    `cache_evictor` reports ``delete_unverified=True`` with an EMPTY ``deleted``
    tuple when the DELETE statement raised, because a raising statement may
    already have removed rows — and it invalidates the degraded snapshot on that
    path (`#13123`). Gating the residency re-declaration on ``removed > 0`` alone
    left the marker claiming COMPLETE coverage over a store that may have lost
    nodes, so a later read could serve `absent` for a node the record holds.
    """
    from tortoise.projection_eviction import make_room

    graph = _FakeGraph({"Point": ["a", "b"]})
    graph.lose_delete_reply = True
    wiring["graph"].lose_delete_reply = True

    out = make_room(
        graph, target_mb=0.0, measure=graph.reading,
        record_probe=lambda candidate: True, folded=_fold_of("a", "b"),
        batch=1, max_passes=1, dry_run=False)

    assert out.removed == 0, out.as_dict()   # no VERIFIED delete was counted
    assert out.delete_unverified and graph.deleted
    assert out.ok is False, out.as_dict()
    assert graph.meta.get("coverage") == "partial", graph.meta
    # A lost response leaves the byte count unknown. Ask for the gate's
    # own fresh measurement without claiming any verified deletion.
    assert wiring["hook"](None, ORG, 70, 105)
    assert wiring["graph"].meta.get("coverage") == "partial"


def test_an_arming_fault_never_disables_the_write_gate(monkeypatch):
    """A broken hook is dropped; the meter and the gate keep working."""
    from tortoise import quota

    monkeypatch.setenv(EVICTION_ARMED_ENV, "1")
    graph = _FakeGraph({"Point": ["a"]})
    sdk = _FakeSDK(_FakeProj(graph, _FakeDB({GRAPH: graph})))

    def _boom(*_args, **_kwargs):
        raise RuntimeError("arming exploded")

    monkeypatch.setattr(
        "tortoise.projection_eviction.build_production_make_room", _boom)
    meters, make_room = quota._graph_storage_write_seams(sdk, ORG)
    assert "graph_storage" in meters, "the meter must survive an arming fault"
    assert make_room is None


# ── 7. the production doors hand the gate a COLD SDK ────────────────────────


def test_the_write_door_opens_the_projection_the_live_meter_needs(monkeypatch):
    """⛔ The points/objects/subject doors build a SDK whose `_proj` is None.

    They then run the gate BEFORE the points count — which is itself the first
    thing that opens the projection (`_count_resource` → `sdk._get_proj()`). A
    meter that may only read an ALREADY-OPEN projection therefore fell back to
    the durable ledger on exactly the doors #15822 exists to fix (review cycle 4,
    P1). The write seam attaches it, and the meter then reports the LIVE figure.
    """
    from tortoise import quota

    class _ColdSDK:
        """The production shape: `_proj` is None until someone opens it."""

        def __init__(self) -> None:
            self._proj = None
            self.opened = 0

        def _get_proj(self):
            self.opened += 1
            self._proj = _FakeProj(_FakeGraph({"Point": ["a"]}),
                                   _FakeDB({}))
            return self._proj

    live = GraphStorageReading(
        graph_name=ORG, total_mb=123.0, indices_mb=0.0, samples=1, repeats=1,
        readings_mb=(123.0,), min_mb=123.0, max_mb=123.0, spread_mb=0.0,
        measured_at=_fresh_stamp(), ok=True, error=None)
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_org_live_storage",
        lambda org, **_kw: (live, {GRAPH: 123.0}))
    # Make the ledger fallback DISTINGUISHABLE: if the seam failed to attach, the
    # meter would report 999 MB instead of the live 123 MB.
    monkeypatch.setattr(
        "tortoise.allowance_gate._graph_storage_mb",
        lambda org: (_ for _ in ()).throw(AssertionError(
            "the gate fell back to the durable ledger on a cold SDK")))

    sdk = _ColdSDK()
    meters, _make_room = quota._graph_storage_write_seams(sdk, ORG)
    # ⛔ LAZY ON PURPOSE (review cycle 5, P2): the seam must NOT open a
    # projection before a reading is actually taken, so a gate that refuses
    # without consulting this dimension never builds a graph handle. Asserted as
    # BEHAVIOUR (the handle is still unopened), not as a mock call count.
    assert sdk._proj is None, "the seam opened a projection before it was needed"
    reading = meters["graph_storage"](ORG)
    assert reading is not None and reading.used == 123.0
    assert reading.per_graph_mb == {GRAPH: 123.0}


def test_an_unopenable_projection_warns_ONCE_and_then_only_debugs(caplog):
    """⛔ One WARNING per process, per-attempt detail at DEBUG (review cycle 6, P3).

    Nothing caches the attach failure — `_get_proj` leaves `_proj` `None` — so a
    wedged engine would otherwise emit a WARNING WITH A TRACEBACK on every gated
    write of every tenant, on the hot path, drowning the signal it exists to
    give. This is the same latch `quota.py` uses for its sibling signal, and the
    test seam (`reset_signal_state_for_tests`) clears it so the assertion does not
    depend on test order.
    """
    import logging

    from tortoise.allowance_gate import make_live_graph_storage_meter

    class _DeadSDK:
        _proj = None

        def _get_proj(self):
            raise RuntimeError("engine unreachable")

    meter = make_live_graph_storage_meter(_DeadSDK())
    with caplog.at_level(logging.DEBUG, logger="tortoise.allowance_gate"):
        meter(ORG)
        meter(ORG)
        meter(ORG)

    warnings = [
        record for record in caplog.records
        if record.levelno >= logging.WARNING
        and "could not open the projection" in record.getMessage()
    ]
    assert len(warnings) == 1, (
        f"the attach failure warned {len(warnings)}x — a wedged engine would "
        "flood the hot path with one traceback per gated write")
    assert any(
        record.levelno == logging.DEBUG
        and "still cannot be opened" in record.getMessage()
        for record in caplog.records), (
        "the repeated failures must stay observable at DEBUG")


def test_the_hook_is_NOT_armed_when_the_gate_reads_the_ledger(monkeypatch):
    """⛔ A destructive pass that cannot move the gate's figure must not be armed.

    With `TORTOISE_LIVE_GRAPH_METER=0` the gate refuses on the DURABLE LEDGER,
    which eviction provably cannot move. An armed hook would pay a full live org
    measurement and delete real nodes (measured: 7 of 10, and the re-read still
    over the stop) for zero benefit — a destructive no-op, and not the
    "byte-identical to pre-#15822" the flag pair documents. The hook is armed only
    when the figure the gate reads is the live one.
    """
    from tortoise import quota

    monkeypatch.setenv("TORTOISE_PROJECTION_EVICTION_ARMED", "1")
    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "0")

    class _ColdSDK:
        _proj = None

        def _get_proj(self):  # pragma: no cover — it must never be reached
            raise AssertionError("the ledger path opened a projection")

    meters, hook = quota._graph_storage_write_seams(_ColdSDK(), ORG)

    assert hook is None, (
        "the eviction hook is armed while the gate reads the ledger — every "
        "pass would delete nodes and leave the refusal unchanged")
    assert meters, "the gate still needs its ledger meter"


def test_the_write_door_hands_the_gate_BOTH_its_live_seams(monkeypatch):
    """⛔ DEFECT #2, AT THE LINE THAT FIXES IT (review cycle 12, P2).

    `quota.enforce_org_limit` is where #15822's second half lives: it resolves
    `_graph_storage_write_seams(sdk, org_id)` and hands the result to the gate as
    `meters=` and `make_room=`. Every OTHER assertion in this file drives those
    two seams DIRECTLY (`quota._graph_storage_write_seams(...)` /
    `enforce_allowances(...)`), so dropping EITHER keyword from the door's call
    left the whole file green and the defect returned silently — measured:
    `drop both` and `drop only meters=` both reddened nothing before this row
    existed (`agent-infra#3442`: the assertions were aimed one layer below the
    changed line).

    A spy stands in for the gate, so no engine and no reading is involved: what
    is measured is only *did the DOOR pass it, and only when armed*. The two
    arms are separate because they are separate decisions — the meter is always
    the live one, the hook only exists for an ARMED deployment.
    """
    from tortoise import allowance_gate, quota

    graph = _FakeGraph({"Point": ["a"]})
    sdk = _FakeSDK(_FakeProj(graph, _FakeDB({GRAPH: graph})))
    seen: list[dict] = []

    def _spy(limits, **kwargs):
        seen.append(kwargs)
        return None  # the legacy `points` arm below is unlimited (`max_points=None`)

    monkeypatch.setattr(allowance_gate, "enforce_allowances", _spy)
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)
    monkeypatch.delenv(EVICTION_ARMED_ENV, raising=False)

    quota.enforce_org_limit(_limits(max_graph_storage_mb=70), "points", sdk=sdk)
    assert seen, "the door never reached the allowance gate"
    assert set(seen[-1].get("meters") or {}) == {"graph_storage"}, (
        "the door handed the gate no LIVE graph-storage meter, so the cap is "
        "back on the durable ledger — defect #1 returns silently")
    assert seen[-1].get("make_room") is None, (
        "an UNARMED deployment must be handed no hook (pre-#15822, byte for "
        "byte): a sweep here deletes real nodes for a flag nobody set")

    monkeypatch.setenv(EVICTION_ARMED_ENV, "1")
    quota.enforce_org_limit(_limits(max_graph_storage_mb=70), "points", sdk=sdk)
    assert set(seen[-1].get("meters") or {}) == {"graph_storage"}
    assert seen[-1].get("make_room") is not None, (
        "the door resolved NO hook while ARMED — defect #2 (nothing passed "
        "`make_room` to the gate) is back, and no other row reads this call")


def test_the_kill_switch_restores_the_ledger_meter_and_opens_nothing(monkeypatch):
    """`TORTOISE_LIVE_GRAPH_METER=0` is the pre-#15822 path, byte for byte.

    The gate then reads the durable ledger and must NOT pay for a projection to
    learn that; and the capacity notice must read the SAME ledger (not `None`,
    which would silently stop every notice on a deployment that turned the live
    meter off).
    """
    from tortoise import quota
    from tortoise.allowance_gate import (
        MeterReading,
        make_cached_graph_storage_meter,
    )

    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "0")
    monkeypatch.setattr("tortoise.allowance_gate._graph_storage_mb",
                        lambda org: MeterReading(used=7.0))

    class _ColdSDK:
        def __init__(self) -> None:
            self._proj = None
            self.opened = 0

        def _get_proj(self):
            self.opened += 1
            raise AssertionError("the live meter was off — nothing may open")

    sdk = _ColdSDK()
    meters, _make_room = quota._graph_storage_write_seams(sdk, ORG)
    gate_reading = meters["graph_storage"](ORG)
    assert gate_reading is not None and gate_reading.used == 7.0
    notice_reading = make_cached_graph_storage_meter()(ORG)
    assert notice_reading is not None and notice_reading.used == 7.0, (
        "the notice must fall back to the SAME ledger the gate refuses on")
    assert sdk.opened == 0


# ── 8. one pass per graph, not one per request ──────────────────────────────


def test_a_second_pass_declines_on_the_live_lock_and_inside_the_cooldown(wiring):
    """⛔ Precondition D: a write storm must not pay an eviction per request.

    Two rules, both on the write door: a peer pass holding the lock makes this
    one DECLINE rather than queue, and a pass that already ran inside
    `TORTOISE_EVICTION_COOLDOWN_S` does not run again. Nothing asserted either
    behaviour before (review cycle 4, P3) — a regression is a per-request
    eviction, i.e. a self-inflicted outage that no test would catch.

    ⛔ The key is the ORG, not `(org, graph)` (review cycle 13, P3): the quantity
    a pass restores is the org total, so two graphs of one org must not run
    concurrently and each shed the whole org excess — measured: two 50 MB graphs
    against cap 60 / stop 90 each target 10 MB, leaving the org 40 MB BELOW its
    target, deleting record-served nodes and flipping `:Meta` to PARTIAL.
    """
    from types import SimpleNamespace

    from tortoise.projection_eviction import _lock_for

    hook, graph = wiring["hook"], wiring["graph"]
    dimension = SimpleNamespace(dimension="graph_storage")

    lock = _lock_for((ORG, ""))
    assert lock.acquire(blocking=False), "the fixture cannot take its own lock"
    try:
        before = list(graph.deleted)
        assert hook(dimension, ORG, 70.0, 105.0) is False
        assert graph.deleted == before, "a peer pass ran under a live lock"
    finally:
        lock.release()

    # The first real attempt evicts; the second, immediately after, is inside the
    # 30 s cooldown and must not touch the graph again.
    hook(dimension, ORG, 70.0, 105.0)
    after_first = list(graph.deleted)
    assert after_first, "the first pass evicted nothing, so the cooldown is vacuous"
    assert hook(dimension, ORG, 70.0, 105.0) is False
    assert graph.deleted == after_first, "a second pass ran inside the cooldown"

    # ⛔ TWO KEYS, and the difference is load-bearing (review cycle 14, P2): the
    # COOLDOWN is per (org, graph) because its scope is one graph's write storm,
    # while the LOCK is per org because the quantity a pass restores is the org
    # total. An org-wide cooldown stamp would refuse a SIBLING graph's pass for
    # the whole window — and a pass only sends the gate to its re-read on True,
    # so that graph's write would be refused on an un-refreshed figure.
    from tortoise.projection_eviction import _EVICTION_LAST_ATTEMPT

    assert (ORG, GRAPH) in _EVICTION_LAST_ATTEMPT, (
        "the pass did not stamp its own graph's cooldown")
    assert (ORG, "") not in _EVICTION_LAST_ATTEMPT, (
        "the cooldown was stamped ORG-wide — a sibling graph's pass is now "
        "refused for the whole window on an un-refreshed figure")


# ── 8. the two bounds a live write door must never get wrong ────────────────


def test_an_org_already_UNDER_its_target_is_never_swept(wiring, monkeypatch):
    """⛔ No sweep for a budget nobody exceeded (review cycle 5, P2).

    `shed_target_mb` answers the graph's own `size` when the org is at or under
    its target ("Nothing to shed" in its own words), and `make_room`'s early
    return compares a FRESHLY taken `measure_graph_storage` sample against that
    size. Those are two different computations over the same graph — the live
    `GRAPH.MEMORY USAGE` fold produced `size`, the per-graph sample produces
    `before` — so sampling noise alone can make `before > target` and delete a
    batch on an org that is already under its target.

    The drift is what this test injects: the fresh sample reads 0.5 MB above the
    live figure, which is the whole distance between "no sweep" and "one batch
    of cold nodes deleted for a budget nobody exceeded".
    """
    from types import SimpleNamespace

    from tortoise.graph_storage import GraphStorageReading

    hook, graph = wiring["hook"], wiring["graph"]
    base = graph.reading()

    def _drifted(_db, _name, **_kw):
        return GraphStorageReading(
            graph_name=base.graph_name, total_mb=base.total_mb + 0.5,
            indices_mb=0.0, samples=1, repeats=1,
            readings_mb=(base.total_mb + 0.5,), min_mb=base.total_mb + 0.5,
            max_mb=base.total_mb + 0.5, spread_mb=0.0,
            measured_at=base.measured_at, ok=True, error=None)

    monkeypatch.setattr("tortoise.graph_storage.measure_graph_storage", _drifted)

    # The org reads 110 MB (see the fixture) against an allowance of 200 MB, so
    # `org_target_mb = min(200, 300 * 0.90) = 200` — under the target.
    moved = hook(SimpleNamespace(dimension="graph_storage"), ORG, 200.0, 300.0)
    assert graph.deleted == [], (
        "the pass deleted nodes for a budget nobody exceeded")
    # ⛔ AND IT REPORTS True: the hook's word never authorises a write — the gate
    # re-reads the meter and decides on that figure — but the gate only TAKES that
    # re-read when the hook answers True (`allowance_gate._make_room` returns
    # ``None`` for anything else, skipping the refresh). A ``False`` here leaves
    # the gate refusing on the very figure this hook just proved stale — the
    # stale-cache case the docstring above describes (review cycle 6, P2).
    assert moved is True, (
        "an under-target org must send the gate to its own re-read; False "
        "suppresses that read and the gate refuses on a stale figure")


def test_an_org_the_gate_SEES_over_stop_is_admitted_once_the_hook_re_measures(
        monkeypatch):
    """⛔ The stale-cache divergence, end to end through the REAL write door (P2).

    ⛔ DRIVEN BY THE COMPONENTS THIS DIFF CHANGES (review cycle 12, P3). The
    previous cut built ITS OWN counter meter and ITS OWN stub hook and handed
    both to `enforce_allowances`, so no mutation of this diff could redden it —
    it pinned `allowance_gate._make_room`, which this PR does not touch, while
    reading as coverage of the divergence fix. Every part here is the production
    one: `quota.enforce_org_limit` (the door wiring defect #2 lives in), the real
    `make_live_graph_storage_meter` over the real live cache, and
    `build_production_make_room`.

    The divergence is MEASURED, not simulated:

    1. the live meter is warmed while the org holds 110 MB — over the 105 MB stop;
    2. the org then really shrinks to 50 MB OUT-OF-BAND (a peer lane's pass, a
       deleted graph) and this process's cache is not told;
    3. a write arrives: the gate's own read serves the STALE 110 (over the stop,
       so the hook IS consulted), and the hook refreshes both graphs,
       measures 50 against its 70 MB target, and answers `True`;
    4. the gate's re-read sees 50 and the write is SERVED — nothing deleted.

    This requires the live meter, a complete refresh and a request for the
    gate to re-read even when the org is already under target.
    """
    from tortoise import quota

    graph = _FakeGraph({"Point": [f"p{i}" for i in range(10)]})  # 100 MB
    other = _FakeGraph({"Point": ["sibling"]}, name=ORG + "_other")  # 10 MB
    db = _FakeDB({graph.name: graph, other.name: other})
    # A non-None registry: `_live_storage_source` resolves the control-plane
    # handle through it, and `None` makes every live read fall back to the ledger
    # (`measure_org_live_storage` -> `(None, {})`) — which would make this test
    # pass for the wrong reason.
    sdk = _FakeSDK(_FakeProj(graph, db), registry=object())
    rows = [
        {"graph_id": "default", "kind": "default",
         "namespace": graph.name, "graph_name": graph.name},
        {"graph_id": "g1", "kind": "custom",
         "namespace": other.name, "graph_name": other.name},
    ]
    monkeypatch.setattr(
        "tortoise.backup_sweep._sweep_graph_list", lambda source, org: rows)
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_graph_storage",
        lambda _db, name, **_kw: db.graphs[name].reading())
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)
    monkeypatch.setenv(EVICTION_ARMED_ENV, "1")

    meter = make_live_graph_storage_meter(sdk)
    # (1) warm the cache at 110 MB against a cap of 70 (stop = 105 MB).
    assert meter(ORG).used == pytest.approx(110.0, abs=0.01)
    # (2) the org really shrinks (40 MB + the 10 MB sibling); the cache is NOT
    #     invalidated — this is the divergence, and it must still be served.
    graph.nodes["Point"] = graph.nodes["Point"][:4]
    assert meter(ORG).used == pytest.approx(110.0, abs=0.01), (
        "premise: the live cache still serves the over-stop figure")

    # (3)+(4) through the REAL door: an over-stop refusal would raise.
    quota.enforce_org_limit(_limits(max_graph_storage_mb=70), "points", sdk=sdk)

    assert graph.deleted == [], (
        "the org was already under its target — a pass swept for a budget "
        "nobody exceeded")
    # The gate's RE-READ instrument now answers the fresh figure: that is what
    # makes the re-read an authority rather than a second look at the stale one.
    assert meter(ORG).used == pytest.approx(50.0, abs=0.01), (
        "the gate's re-read instrument still serves the stale figure")


def test_the_PARTIAL_marker_lands_BEFORE_the_between_pass_measurement():
    """⛔ The `:Meta` marker must not lag the deletes (#15546, review cycle 5 P2).

    The re-declaration used to live only in `make_room`'s `finally` — after the
    last pass. Between passes the code calls `measure()` (a 100-sample
    `GRAPH.MEMORY USAGE` fold) and then deletes another batch, so a `finally`-only
    declaration left a window in which the graph had lost nodes while `:Meta`
    still claimed COMPLETE coverage: a concurrent reader is served `absent` for a
    node the record holds. The marker is now written by the pass that deleted,
    BEFORE that pass's re-measurement — which is what the reading captured here
    asserts.
    """
    from tortoise.projection_eviction import make_room

    graph = _FakeGraph({"Point": ["a", "b", "c", "d"]})
    coverage_at_each_reading: list[object] = []

    def _measure():
        coverage_at_each_reading.append(graph.meta.get("coverage"))
        return graph.reading()

    out = make_room(
        graph, target_mb=10.0, measure=_measure,
        record_probe=lambda candidate: True,
        folded=_fold_of("a", "b", "c", "d"),
        batch=1, max_passes=3, dry_run=False)

    assert out.removed >= 1, out.as_dict()
    assert graph.meta.get("coverage") == "partial", graph.meta
    # The FIRST reading is taken before anything was deleted, so it sees no
    # declaration — that is the honest COMPLETE state, not a pass.
    assert coverage_at_each_reading[0] is None, coverage_at_each_reading
    # Every reading taken AFTER a delete already sees `partial`. Under the
    # `finally`-only declaration these all read `None`.
    assert coverage_at_each_reading[1:], "the pass took no post-delete reading"
    assert all(value == "partial" for value in coverage_at_each_reading[1:]), (
        f"the marker lagged the deletes: {coverage_at_each_reading}")


# ── 9. the graph the door writes is IN the population the total sums ────────


def test_the_org_total_never_omits_the_graph_the_door_writes(monkeypatch):
    """⛔ An understated cap input is a silent fail-open (review cycle 6, P2).

    The population comes from the CONTROL PLANE's active rows; the write lands in
    `proj.graph_name`. When the two disagree — a measured class in this repo
    (#669's silent no-op, #15138's phantom scheme) — a total summed over the
    enumerated names OMITS the very graph about to grow, so the cap under-binds
    and nothing refuses. The measurement therefore ADDS the live graph when the
    enumeration does not list it, and reports the divergence once.

    The instrument is the real `measure_org_live_storage` over a fake engine, so
    what is measured is the total it returns, not the guard's wording.
    """
    from tortoise.graph_storage import measure_org_live_storage

    listed = _FakeGraph({"Point": ["a", "b"]}, name=f"{ORG}_listed")
    live = _FakeGraph({"Point": ["a", "b", "c", "d"]}, name=f"{ORG}_live")
    db = _FakeDB({listed.name: listed, live.name: live})

    class _SDK:
        _proj = _FakeProj(live, db)

        def _get_registry(self, *, create: bool = True):
            # ⛔ A SOURCE IS REQUIRED even though `_active_graph_names` is patched
            # below: the function resolves the control-plane source FIRST and
            # returns `(None, {})` without one, so a fake without this answered
            # from a leaked cache rather than from the enumeration it claims to
            # exercise (review cycle 8, P2).
            return object()

    # The control plane lists the OTHER graph only — the divergence.
    monkeypatch.setattr("tortoise.graph_storage._active_graph_names",
                        lambda _source, _org: [listed.name])
    # One measurement path for both graphs: the fake engine's own reading.
    monkeypatch.setattr(
        "tortoise.graph_storage.measure_projection_storage",
        lambda ns: db.graphs[ns.graph_name].reading())

    combined, per_graph = measure_org_live_storage(ORG, sdk=_SDK())

    assert combined is not None and combined.ok, combined
    assert live.name in per_graph, (
        "the total omitted the graph the door writes — the cap under-binds "
        "silently on a figure that provably excludes the graph about to grow")
    assert per_graph[live.name] == live.reading().total_mb
    assert combined.total_mb >= live.reading().total_mb + listed.reading().total_mb, (
        "the combined org total must be the sum INCLUDING the live graph")

    # ⛔ THE SNAPSHOT THE CAPACITY NOTICE AND THE HEALTH REPORT READ MUST AGREE
    # (review cycle 7, P2). `peek_org_live_storage` walks the SNAPSHOT population
    # (`_live_names_cache`), not the measured list, so a names tuple left at the
    # enumeration's value serves a complete-LOOKING sum that omits the live graph
    # — the notice and the gate would then disagree about the same org, and the
    # health report would call a refused store "open".
    from tortoise.graph_storage import peek_org_live_storage

    peeked, peeked_per_graph = peek_org_live_storage(ORG)
    assert peeked is not None and peeked.ok, peeked
    assert peeked.total_mb == combined.total_mb, (
        "the notice's cached snapshot understates the figure the gate refuses "
        f"on ({peeked.total_mb} vs {combined.total_mb})")
    assert live.name in peeked_per_graph, (
        "the snapshot omitted the graph the door writes")


def test_a_broken_live_read_enforces_a_FRESH_ledger_row_and_is_unarmed_without_one(
        monkeypatch):
    """⛔ The fallback is ENFORCED — the docstring said the opposite, and it cost a review round.

    `make_live_graph_storage_meter(sdk=None)` is the documented "a door that
    cannot hand over its handle" case. The paragraph above that function used to
    claim a write door "must not be refused because OUR instrument could not
    run"; the fallback is `_graph_storage_mb`, whose reading is READABLE and
    stamped, so `unmeasured_is_unarmed` (which `_stale` gates) never applies and
    the gate refuses exactly as it did before #15822 — the #13989 over-refusal,
    on the ledger figure. This pins the DIRECTION so the prose cannot drift back.
    """
    from tortoise.allowance_gate import MeterReading, enforce_allowances
    from tortoise.quota import QuotaExceededError

    # The #13989 measurement: 796 MB of ledger against a 102 MB pro cap.
    monkeypatch.setattr(
        "tortoise.allowance_gate._graph_storage_mb",
        lambda org: MeterReading(used=796.0, measured_at=_fresh_stamp()))

    limits = {"org_id": ORG, "max_graph_storage_mb": 102}
    with pytest.raises(QuotaExceededError) as refused:
        enforce_allowances(
            limits, org_id=ORG, resource="points",
            meters={"graph_storage": make_live_graph_storage_meter(None)})

    assert refused.value.limit == pytest.approx(153.0), refused.value   # 1.5x hard stop
    assert refused.value.used == pytest.approx(796.0), refused.value

    # ⛔ THE OTHER ARM: an ABSENT ledger row is the dimension's declared
    # `unmeasured_is_unarmed`, so the write is SERVED. Pinning only the refusal
    # would tell a reader the fallback always refuses — the same over-claim in
    # the other direction.
    from tortoise.allowance_gate import ABSENT

    monkeypatch.setattr(
        "tortoise.allowance_gate._graph_storage_mb", lambda org: ABSENT)
    assert enforce_allowances(
        limits, org_id=ORG, resource="points",
        meters={"graph_storage": make_live_graph_storage_meter(None)}) is None, (
        "an unrunnable instrument with no ledger row must serve the write")


# ── 10. the armed pin budget actually REFUSES an over-budget claim ──────────


def test_an_over_budget_pin_declaration_refuses_the_sweep(wiring, monkeypatch):
    """⛔ The refusal the budget arm exists for must be REACHABLE (review cycle 9, P3).

    `PinReading.over_budget()` answers ``None`` without a budget, so reading the
    declaration with no `budget=` made the over-budget refusal unreachable on the
    door that runs unattended on customer writes — while `tools/cache_evict.py`
    resolved a `PinBudget` and re-read for the same control. The previous cycle
    armed the arm; this pins that it can still FIRE, because a control that cannot
    fire is the class-A defect ("inert enforcer") the arming was for.

    The fake IS a real `PinReading` (review cycle 10, P3): its closure exceeds the
    RESOLVED budget, so the refusal comes from `over_budget()` and not from a
    hard-coded string — mutation-verified, deleting `budget=` from
    `_run_production_pass` reds the behavioural assertion below.
    """
    from types import SimpleNamespace

    from tortoise import resident_pin

    monkeypatch.setenv("TORTOISE_CACHE_MAX_NODES", "100")
    # ⛔ AN UNRELATED KNOB MUST NOT DISARM THE BUDGET (review cycle 11, P3): the
    # window is resolved with a known-good batch, so a malformed
    # `TORTOISE_CACHE_EVICT_BATCH` cannot report the window as unusable and skip
    # the invariant.
    monkeypatch.setenv("TORTOISE_CACHE_EVICT_BATCH", "not-a-number")

    def _read(graph, *, budget=None):
        # ⛔ THE FAKE IS THE REAL READING'S SHAPE (review cycle 10, P3): a
        # `PinReading` whose closure exceeds its budget refuses, and one read
        # WITHOUT a budget answers `over_budget() is None` — which is precisely
        # the unreachability the arming fixed. A fake with a hard-coded refusal
        # string would pass with `budget=` removed and pin nothing.
        if budget is None:
            return resident_pin.PinReading(
                label="Point", key_prop="id", keys=frozenset({"pinned"}),
                closure=frozenset({"pinned"}))
        return resident_pin.PinReading(
            label="Point", key_prop="id", keys=frozenset({"pinned"}),
            closure=frozenset(
                f"pinned-neighbour-{i}" for i in range(budget.max_nodes + 2)),
            budget=budget)

    monkeypatch.setattr("tortoise.resident_pin.read", _read)

    graph, hook = wiring["graph"], wiring["hook"]
    before = graph.node_count

    moved = hook(SimpleNamespace(dimension="graph_storage"), ORG, 70.0, 105.0)

    assert moved is False, (
        "an over-budget pin declaration must stop the sweep — a real "
        "`PinReading` whose closure exceeds its resolved budget refuses")
    assert graph.deleted == [], (
        "the pass deleted nodes while a pin declaration was over budget — "
        "honouring it lets pins take over the fast layer")
    assert graph.node_count == before


def test_a_read_only_report_is_not_counted_as_a_SERVED_write(monkeypatch):
    """⛔ A probe is not a write (review P2).

    `org_quota_state` asks the real gate what it WOULD decide, with a cache-only
    meter. On a cold cache the dimension is unarmed, so without a report-only seam
    the gate recorded one `("graph_storage", reason)` in `unarmed_served_counts()`
    and logged "the write is SERVED" — per poll, for a write that never happened.
    That counter is #9559's instrument for telling a broken meter from free-tier
    traffic, and `mcp_server`'s health path calls this report on every probe, so
    probes would dominate it on any process whose cache is cold for an org.

    The DECISION is unchanged — the report still publishes `dimension_unmeasured` —
    only the recording is silenced.
    """
    from tortoise import graph_storage as gs
    from tortoise.allowance_gate import unarmed_served_counts

    gs._live_cache.clear()
    gs._live_names_cache.clear()

    class _ColdSDK:
        _proj = None

        def _get_proj(self):  # pragma: no cover — it must never be reached
            raise AssertionError("the read-only report opened a projection")

    before = dict(unarmed_served_counts())
    for _ in range(3):
        report = org_quota_state(_limits(max_graph_storage_mb=70), "points",
                                 sdk=_ColdSDK())
        assert report["state"] == "open", report
        assert report.get("dimension_unmeasured") == "graph_storage", report
    after = dict(unarmed_served_counts())

    assert after == before, (
        "a health poll moved the under-enforcement counter: "
        f"{before} -> {after} — that instrument is how #9559 tells a broken "
        "meter from free-tier traffic")


# ── 11. the health report survives the ABSENT ledger sentinel ──────────────


def test_the_health_report_survives_an_ABSENT_ledger_row(monkeypatch):
    """⛔ A sentinel is not a reading, and a report must never raise (P2).

    With the live meter OFF the report's meter is the ledger, and the ledger
    returns the `ABSENT` sentinel for an org with no row — every NEW tenant, and
    every tenant at each billing boundary. `_stale` dereferences `measured_at`,
    which the sentinel does not have, so the report raised `AttributeError` out
    of a surface whose contract is "never raises: an unreadable shape is
    `unknown`". The gate treats that row as `unmeasured_is_unarmed` (SERVED), so
    the report must describe it as unmeasured, not crash.
    """
    from tortoise.allowance_gate import ABSENT

    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "0")
    monkeypatch.setattr("tortoise.allowance_gate._graph_storage_mb",
                        lambda org: ABSENT)

    report = org_quota_state(_limits(max_graph_storage_mb=102), "points")

    assert report["state"] == "open", report
    assert report.get("dimension_unmeasured") == "graph_storage", report


# ── 12. a FAILED live reading is not a zero-megabyte measurement ───────────


def test_a_failed_live_reading_is_never_converted_to_a_zero(monkeypatch):
    """⛔ The conversion seam must refuse a failed reading (review cycle 13, P3).

    `_failed_reading` carries `total_mb=0.0` AND a real instant, so converting it
    without checking `ok` yields a healthy-looking `used=0.0` that
    `cached_graph_storage_usable` calls MEASURED — a broken instrument read as
    zero and ENFORCED (every write served), the cardinal fail-open this module
    forbids, and it suppresses `dimension_unmeasured` too. Both producers check
    `ok` first today, so this was latent; the guard belongs on the seam.
    """
    from tortoise.allowance_gate import (
        _live_meter_reading,
        cached_graph_storage_usable,
    )
    from tortoise.graph_storage import _failed_reading

    failed = _failed_reading(
        GRAPH, 100, 1, _fresh_stamp(), "the engine socket closed")

    assert _live_meter_reading(failed, {GRAPH: 0.0}) is None, (
        "a FAILED live reading was converted into a measurement — a broken "
        "instrument then reads as 0 MB and every write is served")
    assert cached_graph_storage_usable(_live_meter_reading(failed, None)) is False


# ── 13. a spent budget must not open (and leak) the record connection ──────


def test_a_spent_budget_refuses_before_opening_the_record_probe(
        wiring, monkeypatch, caplog):
    """⛔ The budget arm ran AFTER the probe was opened (review cycle 15, P2).

    `_open_record_probe` returns a REAL connection, and returning on the
    budget-exhausted arm without closing it leaked one connection per attempt
    (once per cooldown, per org) on the write door — the exact leak the sibling
    arm's own comment forbids. Measured before the fix: OPENED=1 CLOSED=0. The
    arm is not exotic: the resident scan between the two budget checks runs to
    the same deadline.

    The instrument is the production hook over the `wiring` fakes with a small
    budget and a ranking step that overruns it, so the arm is reached
    deterministically. Mutation-verified: restoring the pre-fix order (probe
    opened above the check) reds this on `opened == []`.
    """
    import logging
    from types import SimpleNamespace

    import tortoise.projection_eviction as pe

    # ⛔ THE BUDGET EXPIRES MID-PASS, not before ranking (a zero budget is
    # refused by an EARLIER arm that opens nothing either, so it would prove
    # nothing): a small budget plus a ranking step that overruns it is exactly
    # what a long resident scan does on a large graph, and it lands on the
    # pre-pass arm deterministically.
    real_env_seconds = pe._env_seconds

    def _small_budget(name, default):
        if name == pe.EVICTION_TIME_BUDGET_ENV:
            return 0.05
        return real_env_seconds(name, default)

    monkeypatch.setattr(pe, "_env_seconds", _small_budget)

    real_rank = pe.rank_from_usage_signal

    def _slow_rank(graph, usage, **kwargs):
        # The ranking itself succeeds (no deadline, so the order is complete)
        # but it OVRRUNS the budget — the phase the pre-pass arm exists for.
        time.sleep(0.15)
        return real_rank(graph, usage, tenant=kwargs.get("tenant"),
                         now=kwargs.get("now"))

    monkeypatch.setattr(pe, "rank_from_usage_signal", _slow_rank)

    opened = []

    def _open(org_id, graph_id, deadline):
        opened.append((org_id, graph_id))
        return _RecordProbe(lambda candidate: True, lambda: None), (lambda: None)

    monkeypatch.setattr(pe, "_open_record_probe", _open)

    with caplog.at_level(logging.WARNING, logger="tortoise.projection_eviction"):
        moved = wiring["hook"](SimpleNamespace(dimension="graph_storage"),
                               ORG, 70.0, 105.0)

    assert moved is False
    assert any("was spent before the pass" in r.getMessage()
               for r in caplog.records), (
        "the spent-budget arm was not reached — this test would prove nothing")
    assert opened == [], (
        "the spent-budget refusal opened a record connection before returning "
        "— that leaks one connection per attempt on the write door")
    assert wiring["graph"].deleted == [], "a spent budget must not delete"


def test_the_record_probe_is_CLOSED_on_every_path_that_opens_it(wiring, monkeypatch):
    """⛔ The probe that OPENS must be closed — the sibling half of the row above.

    `_open_record_probe` hands back a real pooled record connection, and
    `_PooledConnection.close()` is the ONLY path that parks a borrow (the
    wrapper defines no `__del__`). An arm that opens and returns without that
    call therefore does not leak a socket — it silently discards the borrow, so
    every attempt on the write door pays a fresh connect instead of reusing the
    pool.

    The row above pins the arm that must NOT open; this one pins the disposal of
    the arm that does, which nothing else observes (measured: deleting
    `close_probe()` from `make_room`'s `finally` left the whole file green).
    Mutation-verified: that deletion reds this row and only this row.
    """
    from types import SimpleNamespace

    import tortoise.projection_eviction as pe

    events: list[str] = []

    def _open(org_id, graph_id, deadline):
        events.append("open")
        return _RecordProbe(lambda candidate: True, lambda: None), (lambda: events.append("close"))

    monkeypatch.setattr(pe, "_open_record_probe", _open)

    # An OVER-STOP org with room to move: the pass runs and reaches the probe.
    wiring["hook"](SimpleNamespace(dimension="graph_storage"), ORG, 70.0, 105.0)

    assert events.count("open") == 1, (
        f"the pass did not open the probe it is meant to use: {events}")
    assert events.count("close") == 1, (
        "a record connection was opened and never closed — the borrow is never "
        f"parked, so every attempt pays a fresh connect: {events}")


def test_dense_points_cannot_hide_other_servable_labels():
    graph = _FakeGraph({
        "Point": [b"\xff", *[str(i) for i in range(5100)]],
        **{label: [label] for label in (
            "Object", "Event", "Subject", "Source", "Document", "Operator", "GraphEvent")},
    })
    ranked = rank_from_usage_signal(graph, _usage(("Point", "hot")), tenant=ORG)
    assert len(ranked) <= 5000
    assert {c.label for c in ranked} == {"point", "object", "event", "subject", "source"}


def _hosted_rows(monkeypatch, rows):
    """Only the control plane is synthetic. Use the real meter and graph handles."""
    from tortoise import supabase_control

    class Control:
        truncated = False
        custom_unavailable = False

        def query(self, table, *, filters, **kwargs):
            if table == "organizations":
                return [{"id": rows[0]["org_id"], "graph_name": rows[0]["namespace"]}]
            kind = next(value for key, _, value in filters if key == "kind")
            if kind == "custom" and self.custom_unavailable:
                raise RuntimeError("custom graphs unavailable")
            return [{**row, "name": row["id"]} for row in rows if row["kind"] == kind]

        def query_with_total(self, table, *, count_exact=False, **kwargs):
            # PostgREST normally sends a wildcard total unless asked to count.
            return rows, (len(rows) + int(self.truncated) if count_exact else None)

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", Control)
    monkeypatch.setenv("TORTOISE_EVICTION_COOLDOWN_S", "0")
    return Control


@pytest.mark.parametrize("default_nodes", [4, 8])
def test_incomplete_eviction_refresh_cannot_admit_a_write_or_poison_the_meter(
        monkeypatch, default_nodes):
    """A default-only answer would look either below target or just below stop."""
    from tortoise.graph_storage import (
        invalidate_live_storage_cache,
        measure_org_live_storage,
        peek_org_live_storage,
    )
    from tortoise.quota import QuotaExceededError

    rows = [dict(org_id=ORG, id=gid, kind="custom" if i else "default",
                 namespace=f"org_{ORG}_{gid}" if i else f"org_{ORG}", status="active")
            for i, gid in enumerate(("g_0000000000000001", "g_0000000000000002"))]
    control = _hosted_rows(monkeypatch, rows)
    default, sibling = [
        _FakeGraph({"Point": [str(k) for k in range(count)]}, name=row["namespace"])
        for row, count in zip(rows, (default_nodes, 11 - default_nodes), strict=True)]
    db = _FakeDB({default.name: default, sibling.name: sibling})
    sdk = _FakeSDK(_FakeProj(default, db))
    sdk._record_tenant = (ORG, rows[0]["id"])
    monkeypatch.setattr("tortoise.usage_signal.refresh", lambda **kw: _usage())
    monkeypatch.setattr("tortoise.graph_storage.measure_graph_storage",
                        lambda _db, name, **kw: db.graphs[name].reading())
    meter = make_live_graph_storage_meter(sdk)
    hook = build_production_make_room(sdk, org_id=ORG)
    # No warm snapshot exists on a new worker. The dashboard's optional
    # custom lookup can fail while the exact active census still succeeds.
    control.truncated = True
    assert measure_org_live_storage(ORG, sdk=sdk) == (None, {})
    assert peek_org_live_storage(ORG)[0] is None
    control.truncated = False
    control.custom_unavailable = True
    assert peek_org_live_storage(ORG)[0] is None
    with pytest.raises(QuotaExceededError) as cold:
        enforce_allowances(_limits(max_graph_storage_mb=70), resource="points",
                           meters={"graph_storage": meter}, make_room=hook)
    assert (cold.value.used, cold.value.limit) == (110, 105)
    assert peek_org_live_storage(ORG)[0].total_mb == 110
    control.custom_unavailable = False
    assert meter(ORG).used == 110
    control.custom_unavailable = True
    with pytest.raises(QuotaExceededError) as refused:
        enforce_allowances(_limits(max_graph_storage_mb=70), resource="points",
                           meters={"graph_storage": meter}, make_room=hook)
    assert (refused.value.used, refused.value.limit) == (110, 105)
    assert not hook(None, ORG, 70, 105)
    control.custom_unavailable = False
    assert peek_org_live_storage(ORG)[0].total_mb == meter(ORG).used == 110

    # A healthy initial sample cannot license a partial one under the lock.
    def lose_custom_graphs(*_):
        control.custom_unavailable = True
        return _RecordProbe(lambda _: True, lambda: None), lambda: None

    with monkeypatch.context() as patch:
        patch.setattr("tortoise.usage_signal.refresh", lambda **kw: _usage(("Point", "hot")))
        patch.setattr("tortoise.resident_pin.read", lambda *_: _Pins(set()))
        patch.setattr("tortoise.projection_eviction._open_record_probe", lose_custom_graphs)
        assert not hook(None, ORG, 70, 105)
        assert control.custom_unavailable
    control.custom_unavailable = False
    assert peek_org_live_storage(ORG)[0].total_mb == meter(ORG).used == 110
    assert not default.deleted and not sibling.deleted

    # Even with all the names, a truncated identity query cannot publish a
    # changed per-graph reading into the previous complete snapshot.
    sibling.nodes.clear()
    control.truncated = True
    assert not hook(None, ORG, 70, 105)
    assert peek_org_live_storage(ORG)[0].total_mb == 110

    # A real shrink still reaches the gate once a complete refresh succeeds.
    control.truncated = False
    enforce_allowances(_limits(max_graph_storage_mb=70), resource="points",
                       meters={"graph_storage": meter}, make_room=hook)
    assert meter(ORG).used == default_nodes * MB_PER_NODE

    # Legacy hosted names can be measured even when they cannot be bound
    # safely enough for deletion. Keep counting the custom sibling too.
    invalidate_live_storage_cache(ORG)
    legacy = "team_myapp"
    db.graphs[legacy] = db.graphs.pop(default.name)
    default.name = sdk._proj.graph_name = rows[0]["namespace"] = legacy
    sibling.nodes["Point"] = [str(k) for k in range(11 - default_nodes)]
    monkeypatch.setattr("tortoise.usage_signal.refresh", lambda **kw: _usage(("Point", "hot")))
    monkeypatch.setattr("tortoise.resident_pin.read", lambda *a, **kw: _Pins(set()))
    monkeypatch.setattr("tortoise.projection_eviction._open_record_probe",
                        lambda *_: (_RecordProbe(lambda _: True, lambda: None), lambda: None))
    monkeypatch.setattr("tortoise.fallback_snapshot.invalidate_graph", lambda name: 1)
    monkeypatch.setenv("TORTOISE_CACHE_MAX_NODES", "4096")
    hook = build_production_make_room(sdk, org_id=ORG)
    with pytest.raises(QuotaExceededError) as legacy_stop:
        enforce_allowances(_limits(max_graph_storage_mb=70), resource="points",
                           meters={"graph_storage": meter}, make_room=hook)
    assert (legacy_stop.value.used, legacy_stop.value.limit) == (110, 105)
    assert not default.deleted and not sibling.deleted


def test_invalid_identity_and_a_held_graph_do_not_license_other_deletes(wiring, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tortoise import projection_eviction as pe

    sdk, db = wiring["sdk"], wiring["db"]
    rows = []
    for i in range(5):
        gid = f"g_{i:016x}"
        name = f"org_{ORG}_{gid}" if i else f"org_{ORG}"
        rows.append(dict(org_id=ORG, id=gid, kind="custom" if i else "default",
                         namespace=name, status="active"))
    db.graphs = {r["namespace"]: _FakeGraph(
        {"Point": [f"held{k}" for k in range(260)], "Subject": ["servable"]},
        name=r["namespace"]) for r in rows}
    graph = db.graphs[rows[0]["namespace"]]
    sdk._proj = _FakeProj(graph, db)
    sdk._record_tenant = (ORG, rows[0]["id"])
    control = _hosted_rows(monkeypatch, rows)
    hook = wiring["hook"]
    control.truncated = True
    assert not hook(None, ORG, 1, 2)
    assert not any(g.deleted for g in db.graphs.values())
    control.truncated = False
    default = rows.pop(0)
    assert not hook(None, ORG, 1, 2)
    rows.insert(0, default)
    sdk._proj.g = db.graphs[rows[1]["namespace"]]
    assert not hook(None, ORG, 1, 2)
    sdk._proj.g = graph
    assert not any(g.deleted for g in db.graphs.values())
    original = rows[-1]
    for change in ({"id": "default"}, {"id": rows[1]["id"]}, {"org_id": "foreign"},
                   {"namespace": f"org_{ORG}_g_aaaaeeee"}, {"status": "deleted"}):
        rows[-1] = {**original, **change}
        assert not hook(None, ORG, 1, 2)
        assert not any(g.deleted for g in db.graphs.values())
    rows[-1] = original
    assert not hook(None, "foreign", 1, 2)
    assert not build_production_make_room(sdk, org_id=ORG, graph_id=rows[1]["id"])(
        None, ORG, 1, 2)

    entered, resume = Event(), Event()
    probed = []

    def probe(c):
        entered.set()
        if not resume.wait(timeout=5):
            return False
        probed.append(c.key)
        return c.key == "servable"

    monkeypatch.setattr(pe, "_open_record_probe", lambda *_: (_RecordProbe(probe, lambda: None), lambda: None))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(hook, None, ORG, 1, 2)
        try:
            assert entered.wait(timeout=3)
            assert not hook(None, ORG, 1, 2)
        finally:
            resume.set()
        running.result(timeout=5)
    assert 0 < len(probed) <= 1000
    for _ in range(3):
        hook(None, ORG, 1, 2)
    assert all(g.deleted == ["servable"] for g in db.graphs.values())

    # The same protection must not strand a later Point outside the first
    # scan window, even when all keys on that first page are held.
    for g in db.graphs.values():
        g.nodes["Point"].append("servable")
    for _ in range(4):
        hook(None, ORG, 1, 2)
    assert all("servable" not in g.nodes["Point"] for g in db.graphs.values())

    # A legacy URL pin also protects Source neighbours by URL. Comparing
    # those strings to IDs would silently evict the entire pinned set.
    from tortoise.resident_pin import PinReading

    sibling = db.graphs[rows[1]["namespace"]]
    for g in db.graphs.values():
        g.nodes = {"Source": ["servable"]}
        g.deleted.clear()
    with monkeypatch.context() as patch:
        legacy = PinReading(label="Source", key_prop="url", keys=frozenset({"url-a"}),
                            closure=frozenset({"url-a", "url-b"}))
        patch.setattr("tortoise.resident_pin.read", lambda g, **kw:
                      legacy if g.name == sibling.name else _Pins(set()))
        for _ in range(3):
            hook(None, ORG, 1, 2)
    assert sibling.deleted == [] and sibling.nodes["Source"] == ["servable"]
    assert all(g.deleted == ["servable"] for g in db.graphs.values() if g is not sibling)

    # A single batch now suffices. No later graph may spend the same excess.
    for g in db.graphs.values():
        g.nodes = {"Subject": ["servable"]}
        g.deleted.clear()
    assert hook(None, ORG, 45, 48)
    assert sum(len(g.deleted) for g in db.graphs.values()) == 1

    # One graph shrinks the org below the stop but still above the target.
    # A failing sibling must stop the pass without suppressing the gate's
    # independent re-read of that confirmed shrink.
    for g in db.graphs.values():
        g.nodes = {"Subject": ["servable"]}
        g.deleted.clear()

    def fail_after_shrink(c):
        if any(g.deleted for g in db.graphs.values()):
            raise RuntimeError("second record unavailable")
        return True

    monkeypatch.setattr(pe, "_open_record_probe", lambda *_: (
        _RecordProbe(fail_after_shrink, lambda: None), lambda: None))
    assert hook(None, ORG, 30, 45)
    assert sum(len(g.deleted) for g in db.graphs.values()) == 1

    # The same rule applies when two batches belong to the same graph.
    for g in db.graphs.values():
        g.nodes = {}
        g.deleted.clear()
    graph.nodes = {"Point": [f"key{i}" for i in range(251)]}
    assert hook(None, ORG, 1, 20)
    assert len(graph.deleted) == 250

    # The graph can also shrink between the locked org reading and the
    # executor's first sample. The gate still needs its own fresh reading.
    def shrunk(_db, name):
        db.graphs[name].nodes["Point"] = db.graphs[name].nodes["Point"][:remaining]
        return db.graphs[name].reading()

    def unavailable(c):
        raise RuntimeError("record unavailable after peer shrink")

    monkeypatch.setattr(pe, "_open_record_probe", lambda *_: (
        _RecordProbe(unavailable, lambda: None), lambda: None))
    monkeypatch.setattr("tortoise.graph_storage.measure_graph_storage", shrunk)
    for remaining in (1, 8):
        graph.nodes = {"Point": [f"key{i}" for i in range(11)]}
        graph.deleted.clear()
        assert hook(None, ORG, 70, 105)
        assert graph.node_count == remaining
        assert not graph.deleted

    # A fresh org sample can establish the same thing before we have
    # any candidates. Even an entirely protected graph gets the gate read.
    graph.nodes = {"Operator": [f"op{i}" for i in range(8)]}
    assert hook(None, ORG, 70, 105)
    assert not graph.deleted


def test_expired_batch_and_a_lease_taken_during_the_probe_hold_candidates(wiring, monkeypatch):
    from types import SimpleNamespace

    from tortoise import cache_evictor
    from tortoise import projection_eviction as pe
    from tortoise.cache_evictor import Candidate, ReadLeases, evict_selected

    graph = wiring["graph"]
    leases = ReadLeases()

    def leased(c):
        leases.acquire(c.node_id)
        return True

    evict_selected(graph, [Candidate(node_id=1, key="hub1", population="Object")],
                   record_probe=leased, leases=leases, dry_run=False)
    assert not graph.deleted
    reached = []
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)

    def slow(c):
        nonlocal elapsed
        reached.append(c.key)
        elapsed += 0.1
        return True

    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "0.05")
    monkeypatch.setattr(pe, "_open_record_probe", lambda *_: (_RecordProbe(slow, lambda: None), lambda: None))
    assert not wiring["hook"](None, ORG, 70, 105)
    assert reached and not graph.deleted

    # One remote read can fit even when the full batch cannot. A fresh
    # attempt must be able to commit that work within the same overall bound.
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "0")
    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "0.17")
    assert wiring["hook"](None, ORG, 70, 105)
    assert graph.deleted

    # A page of held keys may itself take longer than one attempt. Resume
    # from the first unexamined key, even if no probe yet answered yes.
    graph.nodes = {"Point": [f"held{i:03}" for i in range(250)], "Subject": ["ready"]}
    graph.deleted.clear()

    def slow_miss(c):
        nonlocal elapsed
        elapsed += 0.025
        return c.key == "ready"

    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "4")
    monkeypatch.setattr(pe, "_open_record_probe", lambda *_: (_RecordProbe(slow_miss, lambda: None), lambda: None))
    for _ in range(4):
        wiring["hook"](None, ORG, 1, 2)
    assert graph.deleted == ["ready"]
    graph.nodes = {"Point": [""] * 1000 + ["ready"]}
    graph.deleted.clear()
    for _ in range(2):
        wiring["hook"](None, ORG, 1, 2)
    assert graph.deleted == ["ready"]


def test_four_active_graphs_drain_using_only_their_own_postgres_rows(monkeypatch):
    """Real memory measurements, RLS-scoped reads, lock contention and guarded deletes."""
    from contextlib import ExitStack, closing

    from tests._live_utils import _skip_unless_live_uri
    from tests.test_record_serve_live import (
        _ensure_record_schema,
        _record_admin,
        _record_app_dsn,
        _seed_tenant,
    )
    from tortoise import graph_storage, record_serve
    from tortoise import projection_eviction as pe
    from tortoise.projection import FalkorProjection

    _skip_unless_live_uri()
    org = f"test_15914_{os.urandom(6).hex()}"
    gids = [f"g_{os.urandom(8).hex()}" for _ in range(4)]
    rows = [dict(id=gid, kind="custom" if i else "default", status="active", org_id=org,
                 namespace=f"org_{org}_{gid}" if i else f"org_{org}")
            for i, gid in enumerate(gids)]
    with ExitStack() as stack:
        admin = stack.enter_context(closing(_record_admin()))
        # Schema setup rolls back any open transaction during cleanup.
        admin.autocommit = True
        _ensure_record_schema(admin)
        admin.autocommit = False
        projections = []
        for i, row in enumerate(rows):
            gid = row["id"]
            _seed_tenant(admin, (org, gid))
            proj = FalkorProjection.from_uri(
                os.environ["TORTOISE_DB_URI"], graph_name=row["namespace"])
            stack.callback(proj.close)
            projections.append(proj)
            keys = [f"cold-{i}-{j}" for j in range(48)]
            proj.g._query(
                "UNWIND $keys AS k CREATE (:Point {id:k, content:$payload})",
                {"keys": keys, "payload": "x" * 32768})
            # A cold key whose only record is in the NEXT graph must survive.
            proj.g._query("CREATE (:Point {id:$key}), (:Operator {id:'operator'}), "
                          "(:Point {id:'duplicate'}), (:Point {id:'duplicate'}), "
                          "(:Point:Document {id:'multi'})", {"key": f"cold-{(i+1)%4}-0"})
            with admin.cursor() as cur:
                point_keys = [*keys, "duplicate", "multi"]
                columns = {"Source": "url", "Event": "event_id",
                           "Subject": "name", "Object": "name"}
                cur.executemany(
                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key, created_at) "
                    "VALUES (%s,%s,%s,%s,now()-interval '1 day')",
                    [(org, gid, "Point", k) for k in point_keys]
                    + [(org, gid, label, label) for label in columns])
                cur.executemany(
                    "INSERT INTO public.point (org_id,graph_id,node_key,id) VALUES (%s,%s,%s,%s)",
                    [(org, gid, k, k) for k in point_keys])
                for label, column in columns.items():
                    cur.execute(
                        f"INSERT INTO public.{label.lower()} (org_id,graph_id,node_key,id,{column}) "
                        "VALUES (%s,%s,%s,%s,%s)", (org, gid, label, label, label))
                    proj.g._query(f"CREATE (:{label} {{id:$key}})", {"key": label})
        admin.commit()
        # Enforce the projection's write declaration on the triggering graph
        # and the sibling handles opened from it.
        monkeypatch.setattr(projections[0], "_journal_backed", True)
        _hosted_rows(monkeypatch, rows)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", _record_app_dsn())
        monkeypatch.setenv(pe.ALLOW_UNOBSERVED_ENV, "1")
        monkeypatch.setattr("tortoise.usage_signal.refresh", lambda **kw: _usage())
        sdk = _FakeSDK(projections[0])
        sdk._record_tenant = (org, gids[0])
        hook = build_production_make_room(sdk, org_id=org)

        # Setup that runs past the budget must leave the lock free for a
        # timely worker, even before the late caller returns its handle.
        with monkeypatch.context() as patch:
            from types import SimpleNamespace

            clock = SimpleNamespace(now=0.0)
            patch.setattr(pe, "time", SimpleNamespace(monotonic=lambda: clock.now))
            open_record = record_serve.open_record

            def delayed_open():
                conn = open_record()
                clock.now = 5.0
                return conn

            patch.setattr(record_serve, "open_record", delayed_open)
            late, release = pe._open_record_probe(org, gids[0], 4.0)
            try:
                timely, finish = pe._open_record_probe(org, gids[1], 9.0)
                try:
                    assert late is None and timely is not None
                finally:
                    finish()
            finally:
                release()

        def measured():
            total, per = graph_storage.measure_org_live_storage(org, sdk=sdk, ttl_seconds=0)
            assert total and total.ok and len(per) == 4
            return total.total_mb

        before = measured()
        target = before / 5
        assert target > 0
        # Abort the transaction after a successful batch probe. A second worker can
        # now acquire the lock, so even the first positive result must be void.
        read_batch = record_serve.read_nodes_batch
        outcomes = []

        def fault(conn, **kw):
            if not outcomes:
                props_map = read_batch(conn, **kw)
                if not props_map:
                    return {}
                peer, close = pe._open_record_probe(org, gids[1])
                outcomes.append((bool(props_map), peer is None))
                close()
                return props_map
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1/0")
            finally:
                peer, close = pe._open_record_probe(org, gids[1])
                outcomes.append(peer is not None)
                close()

        with monkeypatch.context() as patch:
            patch.setattr(record_serve, "read_nodes_batch", fault)
            assert not hook(None, org, target, target * 1.5)
        assert outcomes == [(True, True), True]
        assert all(p.g._query("MATCH (n:Point) RETURN count(n)").result_set == [[52]]
                   for p in projections)
        recycled = []
        invalidated = set()
        monkeypatch.setattr("tortoise.fallback_snapshot.invalidate_graph",
                            lambda name: invalidated.add(name) or 1)

        real_open_probe = pe._open_record_probe

        def _open_probe_with_recycle(o_id, g_id, deadline=None):
            probe, close_p = real_open_probe(o_id, g_id, deadline)
            if probe is None or g_id != gids[0]:
                return probe, close_p
            orig_verify = probe.verify

            def verify_with_recycle():
                if not recycled:
                    g = projections[0].g
                    old = g._query("MATCH (n:Point {id:'cold-0-0'}) RETURN id(n)").result_set
                    with pe._eviction_write_scope("simulate a concurrent replacement"):
                        g._query("MATCH (n:Point {id:'cold-0-0'}) DETACH DELETE n")
                        new = g._query("CREATE (n:Operator {id:'cold-0-0'}) RETURN id(n)").result_set
                    recycled.append(bool(old) and old == new)
                return orig_verify()

            return pe._RecordProbe(probe.read, verify_with_recycle), close_p

        with monkeypatch.context() as patch:
            patch.setattr(pe, "_open_record_probe", _open_probe_with_recycle)
            patch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "30")
            assert hook(None, org, target, target * 1.5)
        assert recycled == [True]
        assert invalidated == {r["namespace"] for r in rows}
        cached, _ = graph_storage.measure_org_live_storage(org, sdk=sdk)
        assert cached and cached.ok and cached.total_mb < target
        after = measured()
        print(f"org storage (MB) before={before:g} target={target:g} after={after:g}")
        assert after < target, (before, target, after)
        for i, proj in enumerate(projections):
            survivors = proj.g._query("MATCH (n) WHERE n.id IS NOT NULL RETURN n.id").result_set
            assert sorted(r[0] for r in survivors) == sorted(
                [f"cold-{(i+1)%4}-0", "duplicate", "duplicate", "multi", "operator"]
                + (["cold-0-0"] if i == 0 else []))
            assert proj.g._query(
                "MATCH (n:Meta {key:'residency'}) RETURN n.coverage").result_set == [["partial"]]
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.point WHERE org_id=%s", (org,))
            assert cur.fetchone()[0] == 4 * 50


def test_slow_resident_scan_stops_under_subdeadline_and_still_evicts(
        wiring, monkeypatch):
    """#16061: resident scanning must stop under a sub-deadline so eviction runs.

    Before the fix, `_run_production_pass` handed the entire pass `deadline` to
    `rank_from_usage_signal`, and `_scan_label` issued one query sized to the
    label's whole share of `scan_limit`. A slow scan across `EVICTABLE_LABELS`
    or a dense label spent the full budget before the pre-pass check, logging
    `"time budget was spent before the pass"` and evicting 0 nodes forever.
    """
    from types import SimpleNamespace

    from tortoise import cache_evictor
    from tortoise import projection_eviction as pe

    graph = wiring["graph"]
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)
    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "4.0")
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "0")

    scan_limits: list[int] = []

    def _slow_scan(limit):
        nonlocal elapsed
        scan_limits.append(limit)
        elapsed += 1.0

    graph.scan_hook = _slow_scan

    # Part A: scanning all 5 EVICTABLE_LABELS would take 5.0s (> 4.0s budget).
    # With a 40% scan sub-deadline (1.6s), scanning stops after 2 labels (2.0s)
    # and the eviction pass still deletes the collected cold candidates.
    graph.nodes = {
        "Point": ["cold1", "cold2", "cold3", "cold4", "cold5",
                  "hot", "pinned", "missing"],
        "Event": ["ev1"],
        "Source": ["src1"],
        "Object": ["hub1", "hub2"],
        "Subject": ["sub1"],
    }
    moved = wiring["hook"](SimpleNamespace(dimension="graph_storage"),
                           ORG, 70.0, 105.0)

    assert moved is True
    assert {"cold1", "cold2", "cold3", "cold4", "cold5", "ev1"} <= set(graph.deleted)
    assert "hot" not in graph.deleted
    assert "pinned" not in graph.deleted
    assert "missing" not in graph.deleted
    assert len(scan_limits) < len(pe.EVICTABLE_LABELS)
    assert elapsed < 4.0

    # Part B: a single dense label is scanned in bounded pages and stops under
    # the sub-deadline rather than burning the whole 4.0s budget.
    elapsed = 0.0
    scan_limits.clear()
    graph.deleted.clear()
    pe._NEXT_CANDIDATE.clear()
    graph.nodes = {"Point": [f"p{i:04d}" for i in range(1000)]}

    moved = wiring["hook"](SimpleNamespace(dimension="graph_storage"),
                           ORG, 70.0, 105.0)

    assert moved is True
    assert scan_limits and max(scan_limits) < len(graph.nodes["Point"])
    assert graph.deleted
    assert elapsed < 4.0


def test_cold_altitude_registry_load_does_not_starve_eviction(wiring, monkeypatch):
    """#16061: lazy pack-registry load must not spend the eviction reserve.

    Resolving the registry lazily inside `rank_from_usage_signal`'s scoring loop
    ran AFTER the scan sub-deadline and could consume the entire remaining pass
    budget (measured ~1.1 s cold, much longer under CPU steal), pushing the pass
    past its outer deadline so the non-empty ranking was discarded and
    `make_room` never ran. The bounded ranking path must degrade to altitude
    `None` (a soft-order-only loss) instead of overrunning the deadline.
    """
    from types import SimpleNamespace

    from tortoise import cache_evictor
    from tortoise import projection_eviction as pe

    graph = wiring["graph"]
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)
    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "4.0")
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "0")

    graph.nodes = {
        "Point": ["cold1", "cold2", "cold3", "cold4", "cold5",
                  "hot", "pinned", "missing"],
    }
    graph.kind_by_key = {key: ("decision",) for key in graph.nodes["Point"]}

    load_calls: list[int] = []

    def _slow_cold_load():
        nonlocal elapsed
        load_calls.append(1)
        elapsed += 4.5  # longer than the whole 4 s pass budget
        return object()

    monkeypatch.setattr(pe, "_loaded_altitude_registry", lambda: None)
    monkeypatch.setattr(pe, "_default_altitude_registry", _slow_cold_load)
    warm_calls: list[int] = []
    monkeypatch.setattr(pe, "_warm_altitude_registry_async",
                        lambda: warm_calls.append(1))

    moved = wiring["hook"](SimpleNamespace(dimension="graph_storage"),
                           ORG, 70.0, 105.0)

    assert moved is True
    assert {"cold1", "cold2", "cold3", "cold4", "cold5"} <= set(graph.deleted)
    assert "hot" not in graph.deleted
    assert "pinned" not in graph.deleted
    assert "missing" not in graph.deleted
    assert elapsed < 4.0
    assert load_calls == [], (
        "a deadline-bounded rank synchronously loaded the cold registry")
    assert warm_calls == [1], (
        "a deadline-bounded rank on a cold registry never warmed it off-path")


def test_altitude_registry_warm_runs_off_path_and_backs_off(monkeypatch):
    """#16061: the cold-registry warm must run in the background, reset its
    in-flight guard, and not respawn a persistently failing load every pass."""
    import threading
    import time
    from types import SimpleNamespace

    from tortoise import projection_eviction as pe

    clock = [0.0]
    monkeypatch.setattr(
        pe, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(pe, "_ALTITUDE_WARMING", False)
    monkeypatch.setattr(pe, "_ALTITUDE_WARM_FAILED_AT", None)

    loads: list[int] = []
    started = threading.Event()
    release = threading.Event()

    def _failing_load():
        loads.append(1)
        started.set()
        release.wait(5.0)
        return None

    monkeypatch.setattr(pe, "_default_altitude_registry", _failing_load)

    pe._warm_altitude_registry_async()
    assert started.wait(5.0), "the warm load never ran"
    pe._warm_altitude_registry_async()  # in flight: must not spawn a second
    assert loads == [1]
    release.set()
    for _ in range(500):
        if not pe._ALTITUDE_WARMING:
            break
        time.sleep(0.01)
    assert not pe._ALTITUDE_WARMING
    assert pe._ALTITUDE_WARM_FAILED_AT == 0.0

    # Inside the retry window the failed load is not respawned.
    clock[0] = pe.ALTITUDE_WARM_RETRY_S / 2
    pe._warm_altitude_registry_async()
    assert loads == [1]

    # Past the window it retries; a success clears the failure stamp.
    clock[0] = pe.ALTITUDE_WARM_RETRY_S + 1.0
    succeeded = threading.Event()

    def _succeeding_load():
        loads.append(1)
        succeeded.set()
        return object()

    monkeypatch.setattr(pe, "_default_altitude_registry", _succeeding_load)
    pe._warm_altitude_registry_async()
    assert succeeded.wait(5.0), "the retry never ran"
    for _ in range(500):
        if not pe._ALTITUDE_WARMING:
            break
        time.sleep(0.01)
    assert not pe._ALTITUDE_WARMING
    assert pe._ALTITUDE_WARM_FAILED_AT is None
    assert loads == [1, 1]


def test_resident_scoring_respects_rank_deadline_and_still_evicts(
        wiring, monkeypatch):
    """#16061: scoring a fetched resident page must honor the rank deadline.

    `_scan_label` was bounded, but scoring every fetched key (heat + altitude
    resolution) had no deadline check. Under host CPU steal one page's scoring
    could outrun the whole pass deadline, so `rank_from_usage_signal` returned a
    non-empty ranking AFTER the outer deadline and `_run_production_pass`
    discarded it (`time budget was spent before the pass`).
    """
    from types import SimpleNamespace

    from tortoise import cache_evictor
    from tortoise import projection_eviction as pe

    graph = wiring["graph"]
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)
    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "4.0")
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "0")

    graph.nodes = {
        "Point": [f"cold{i:03d}" for i in range(100)]
                 + ["hot", "pinned", "missing"],
    }
    graph.kind_by_key = {key: ("decision",) for key in graph.nodes["Point"]}
    monkeypatch.setattr(pe, "_loaded_altitude_registry", lambda: object())

    real_altitude = pe._altitude_for_kind

    def _slow_altitude(raw_kind, registry, label=None):
        nonlocal elapsed
        elapsed += 0.15
        return real_altitude(raw_kind, registry, label=label)

    monkeypatch.setattr(pe, "_altitude_for_kind", _slow_altitude)

    # The persisted cursor must not skip the unscored tail of a page whose
    # scoring the rank deadline cut short.
    scanned_graph = _FakeGraph(
        {"Point": [f"cold{i:03d}" for i in range(40)]})
    scanned_graph.kind_by_key = {
        key: ("decision",) for key in scanned_graph.nodes["Point"]}
    offsets: dict[str, int] = {}
    pe.rank_from_usage_signal(
        scanned_graph, _usage(("Point", "cold000")), tenant=ORG,
        scan_limit=200, deadline=1.0, scan_deadline=100.0,
        scan_offsets=offsets)
    assert 0 < offsets.get("Point", 0) < 40, offsets

    # A page fetched, then ZERO entries scored (the deadline expired during
    # the scan): the cursor must stay at the page start, not skip past it.
    elapsed = 0.0

    def _spend_scan(_limit):
        nonlocal elapsed
        elapsed += 1.0

    scanned_graph.scan_hook = _spend_scan
    offsets = {}
    pe.rank_from_usage_signal(
        scanned_graph, _usage(("Point", "cold000")), tenant=ORG,
        scan_limit=200, deadline=1.0, scan_deadline=100.0,
        scan_offsets=offsets)
    assert offsets.get("Point", 0) == 0, offsets

    # An exhausted tail page wraps the cursor to 0; expiry during scoring must
    # not pin it back into the tail.
    wrap_graph = _FakeGraph({"Point": [f"tail{i:02d}" for i in range(5)]})
    wrap_graph.kind_by_key = {
        key: ("decision",) for key in wrap_graph.nodes["Point"]}
    wrap_graph.scan_hook = _spend_scan
    offsets = {"Point": 3}
    elapsed = 0.0
    pe.rank_from_usage_signal(
        wrap_graph, _usage(("Point", "tail00")), tenant=ORG,
        scan_limit=200, deadline=1.0, scan_deadline=100.0,
        scan_offsets=offsets)
    assert offsets.get("Point", 0) == 0, offsets
    elapsed = 0.0

    moved = wiring["hook"](SimpleNamespace(dimension="graph_storage"),
                           ORG, 70.0, 105.0)

    assert moved is True
    assert graph.deleted, "the bounded ranking never reached make_room"
    assert elapsed < 4.0


def test_open_record_probe_refuses_expired_deadline_without_opening_connection(
        monkeypatch):
    """#16061: an expired deadline must exit before opening a Postgres conn."""
    from tortoise import projection_eviction as pe
    from tortoise import record_serve

    opened: list[int] = []

    def _should_not_open():
        opened.append(1)
        raise AssertionError("open_record called despite expired deadline")

    monkeypatch.setattr(record_serve, "open_record", _should_not_open)

    probe, close_probe = pe._open_record_probe(
        ORG, "g_16061", deadline=time.monotonic() - 1.0)
    assert probe is None
    close_probe()
    assert opened == []


def test_detached_bg_pass_evicts_when_cold_measure_exceeds_sync_4s_budget(
        wiring, monkeypatch):
    """#16061: when measure_org + usage_signal consume >4s (blocking the sync
    write-door pass), the detached background pass runs immediately with its
    30s budget despite the sync cooldown and evicts the cold nodes."""
    from types import SimpleNamespace

    from tortoise import cache_evictor, graph_storage
    from tortoise import projection_eviction as pe

    graph = wiring["graph"]
    elapsed = 0.0
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(pe, "time", clock)
    monkeypatch.setattr(cache_evictor, "time", clock)
    monkeypatch.setenv(pe.EVICTION_TIME_BUDGET_ENV, "4.0")
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "30.0")

    real_measure = graph_storage.measure_org_live_storage

    def _slow_measure(*args, **kwargs):
        nonlocal elapsed
        elapsed += 4.2  # exceeds 4.0s sync write-door budget, well under 30s bg
        return real_measure(*args, **kwargs)

    monkeypatch.setattr(graph_storage, "measure_org_live_storage", _slow_measure)

    # 1. Synchronous write-door pass exhausts its 4.0s budget during measure_org
    # and stamps the 30s synchronous cooldown without deleting anything.
    sync_moved = wiring["hook"](
        SimpleNamespace(dimension="graph_storage"), ORG, 70.0, 105.0)
    assert sync_moved is False
    assert graph.deleted == []

    # 2. Detached background pass runs right away (t=4.2s, well inside the 30s
    # sync cooldown) with the 30s detached budget and DEFAULT_BG_PASSES (20),
    # and deletes the cold nodes.
    seen_max_passes: list[int] = []
    real_make_room = pe.make_room

    def _spy_make_room(*args, **kwargs):
        seen_max_passes.append(kwargs["max_passes"])
        return real_make_room(*args, **kwargs)

    monkeypatch.setattr(pe, "make_room", _spy_make_room)

    bg_moved = pe._run_org_bounded_pass(
        wiring["sdk"], org_id=ORG, allowance_mb=70.0, stop_mb=105.0)
    assert bg_moved is True
    assert seen_max_passes == [pe.DEFAULT_BG_PASSES]
    assert {"cold1", "cold2", "cold3", "cold4", "cold5"} <= set(graph.deleted)
    assert "hot" not in graph.deleted
    assert "pinned" not in graph.deleted
    assert "missing" not in graph.deleted


def test_open_record_probe_prefetch_batches_per_label_and_honors_holds(monkeypatch):
    """#16061: `_open_record_probe` prefetches one batch per label via
    `read_nodes_batch(..., fold_lifecycle=False)`, never N+1 `read_node`,
    enforces `_sourceTrustSeed` / `Event.eventId` holds, and clears on error."""
    import contextlib

    from tortoise import projection_eviction as pe
    from tortoise import record_projection, record_serve
    from tortoise.cache_evictor import Candidate

    class _FakeCur:
        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return (True, datetime(2026, 12, 19, tzinfo=UTC))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeConn:
        def cursor(self):
            return _FakeCur()

        def rollback(self):
            pass

        def close(self):
            pass

    @contextlib.contextmanager
    def _fake_scope(_conn, _org_id):
        yield _FakeCur()

    batch_calls: list[dict] = []

    def _fake_read_nodes_batch(conn, *, org_id, graph_id, label, keys,
                               cur=None, fold_lifecycle=True, identity_births=None):
        identity_births.update(dict.fromkeys(keys, datetime(2026, 12, 1, tzinfo=UTC)))
        batch_calls.append({
            "label": label,
            "keys": list(keys),
            "fold_lifecycle": fold_lifecycle,
        })
        if label == "Point":
            return {"p_ok": {"id": "p_ok"}}
        if label == "Source":
            return {
                "src_ok": {"id": "src_ok"},
                "src_seed": {"id": "src_seed", "_sourceTrustSeed": True},
            }
        if label == "Event":
            return {
                "ev_ok": {"id": "ev_ok", "eventId": "ev_ok"},
                "ev_mismatch": {"id": "ev_mismatch", "eventId": "other_ev"},
            }
        return {}

    def _forbid_single_read(*_args, **_kwargs):
        raise AssertionError("single-row read_node must not be called for prefetched keys")

    monkeypatch.setattr(record_serve, "open_record", lambda: _FakeConn())
    monkeypatch.setattr(record_projection, "scope_connection", _fake_scope)
    monkeypatch.setattr(record_serve, "read_nodes_batch", _fake_read_nodes_batch)
    monkeypatch.setattr(record_serve, "read_node", _forbid_single_read)

    probe, close_probe = pe._open_record_probe(ORG, "g_16061")
    assert probe is not None
    try:
        cands = [
            Candidate(node_id=-1, key="p_ok", population="Point"),
            Candidate(node_id=-1, key="p_missing", population="Point"),
            Candidate(node_id=-1, key="src_ok", population="Source"),
            Candidate(node_id=-1, key="src_seed", population="Source"),
            Candidate(node_id=-1, key="ev_ok", population="Event"),
            Candidate(node_id=-1, key="ev_mismatch", population="Event"),
        ]
        verdicts = probe.read.prefetch(cands)
        assert len(batch_calls) == 3
        assert all(c["fold_lifecycle"] is False for c in batch_calls)
        assert verdicts == {
            ("Point", "p_ok"): True,
            ("Point", "p_missing"): False,
            ("Source", "src_ok"): True,
            ("Source", "src_seed"): False,
            ("Event", "ev_ok"): True,
            ("Event", "ev_mismatch"): False,
        }
        assert probe.read(cands[0]) is True
        assert probe.read(cands[1]) is False
        assert probe.read(cands[2]) is True
        assert probe.read(cands[3]) is False
        assert probe.read(cands[4]) is True
        assert probe.read(cands[5]) is False

        # Mid-batch SQL error across a 2-label batch (Point succeeds & populates
        # cache, Source raises) MUST clear the partial cache and re-raise.
        def _mid_batch_error(conn, *, org_id, graph_id, label, keys,
                             cur=None, fold_lifecycle=True, identity_births=None):
            identity_births.update(dict.fromkeys(keys, datetime(2026, 12, 1, tzinfo=UTC)))
            if label == "Point":
                return {"p_ok": {"id": "p_ok"}}
            raise RuntimeError("sql boom")

        monkeypatch.setattr(record_serve, "read_nodes_batch", _mid_batch_error)
        with pytest.raises(RuntimeError, match="sql boom"):
            probe.read.prefetch([cands[0], cands[2]])
        # A single-key retry must query again with the same identity check.
        monkeypatch.setattr(record_serve, "read_nodes_batch", _fake_read_nodes_batch)
        assert probe.read(cands[0]) is True
        assert len(batch_calls) == 4
    finally:
        close_probe()


def test_make_room_skips_held_prefix_without_resolving_and_batch_resolves_tail(
        monkeypatch):
    """#16061: when a held prefix (points missing from Postgres) sits ahead of
    servable Events, `make_room` skips `_resolver` on the held batch and
    batch-resolves the servable Events in ONE UNWIND query."""
    from types import SimpleNamespace

    from tortoise import projection_eviction as pe

    held_points = [f"p_missing_{i}" for i in range(6)]
    evictable_events = [f"ev_ok_{i}" for i in range(4)]
    graph = _FakeGraph({"Point": held_points, "Event": evictable_events})

    def _measure():
        remaining_mb = 167.0 - len(graph.deleted) * 20.0
        return SimpleNamespace(ok=True, total_mb=remaining_mb, error=None)

    ranked = (
        [pe.ScoredKey(label="point", key=k, score=0.01, heat=0.0, booster=1.0,
                      classified=True) for k in held_points]
        + [pe.ScoredKey(label="event", key=k, score=0.02, heat=0.0, booster=1.5,
                        classified=True) for k in evictable_events]
    )

    prefetched_batches: list[int] = []

    def _probe(cand):
        return cand.population == "Event"

    def _prefetch(cands):
        prefetched_batches.append(len(cands))
        return {(c.population, c.key): (c.population == "Event") for c in cands}

    _probe.prefetch = _prefetch

    report = pe.make_room(
        graph,
        target_mb=100.0,
        measure=_measure,
        record_probe=_probe,
        before_delete=lambda: None,
        ranked=ranked,
        batch=6,
        max_passes=4,
        hot_floor=pe.PRODUCTION_HOT_FLOOR,
        dry_run=False,
    )

    assert report.removed == 4
    assert sorted(graph.deleted) == sorted(evictable_events)
    assert prefetched_batches == [6, 4]
    # Zero resolver queries for the 6 held Points; exactly ONE batched UNWIND
    # resolver query for all 4 servable Events with in-DB uniqueness, eventId
    # check, and single-row packed collect() output (RESULTSET_SIZE-proof).
    resolver_queries = [
        s for s in graph.statements
        if "RETURN collect([k, id(n)" in s or "RETURN id(n)" in s
    ]
    assert len(resolver_queries) == 1
    assert "UNWIND $keys AS k" in resolver_queries[0]
    assert "WITH k, collect(n) AS matches WHERE size(matches) = 1" in resolver_queries[0]
    assert "WHERE n.id = k AND coalesce(n.eventId, n.id) = k" in resolver_queries[0]
    assert "RETURN collect([k, id(n), size(labels(n))])" in resolver_queries[0]
    assert ":Event" in resolver_queries[0]

    # Also verify the non-Event (Point) strict batched resolver emits in-DB
    # uniqueness + packed 1-row collect() and resolves an evictable tail past
    # pinned keys even when every query reply is truncated to 1 row
    # (RESULTSET_SIZE=1 simulation).
    capped_graph = _FakeGraph({"Point": ["near", "ready", "z"]})
    capped_graph.cap_result_rows = 1
    pt_ranked = [
        pe.ScoredKey(label="point", key=k, score=0.01, heat=0.0, booster=1.0,
                     classified=True)
        for k in ("near", "ready", "z")
    ]
    pt_report = pe.make_room(
        capped_graph,
        target_mb=100.0,
        measure=lambda: SimpleNamespace(
            ok=True, total_mb=167.0 - len(capped_graph.deleted) * 100.0, error=None),
        record_probe=lambda _c: True,
        pinned=lambda c: c.key in {"near", "z"},
        before_delete=lambda: None,
        ranked=pt_ranked,
        batch=10,
        max_passes=2,
        hot_floor=pe.PRODUCTION_HOT_FLOOR,
        dry_run=False,
    )
    assert pt_report.removed == 1
    assert capped_graph.deleted == ["ready"]
    pt_resolver_queries = [
        s for s in capped_graph.statements if "RETURN collect([k, id(n)" in s
    ]
    assert len(pt_resolver_queries) == 1
    assert "WITH k, collect(n) AS matches WHERE size(matches) = 1" in pt_resolver_queries[0]
    assert "RETURN collect([k, id(n), size(labels(n))])" in pt_resolver_queries[0]


def test_read_nodes_batch_fold_lifecycle_false_skips_event_stream(monkeypatch):
    """#16061: `read_nodes_batch(..., fold_lifecycle=False)` validates rows
    through `node_from_row` without querying `journal_event` lifecycle folds."""
    from tortoise import cache_projection, record_serve

    row = {
        "org_id": ORG,
        "graph_id": "g_16061",
        "node_key": "obj_1",
        "id": "obj_1",
        "name": "Tortoise",
        "object_kind": "product-strategy:product",
        "props": {},
    }
    monkeypatch.setattr(record_serve, "_rows", lambda *_a, **_kw: [row])

    lifecycle_calls: list[int] = []

    def _spy_lifecycle(*_a, **_kw):
        lifecycle_calls.append(1)
        return ()

    monkeypatch.setattr(cache_projection, "_lifecycle_events", _spy_lifecycle)
    monkeypatch.setattr(
        record_serve, "carrier_population_nodes",
        lambda *_a, nodes=(), **_kw: lifecycle_calls.append(2) or nodes,
    )

    got_no_fold = record_serve.read_nodes_batch(
        object(), org_id=ORG, graph_id="g_16061", label="Object",
        keys=["obj_1"], cur=object(), fold_lifecycle=False,
    )
    assert got_no_fold["obj_1"]["id"] == "obj_1"
    assert got_no_fold["obj_1"]["name"] == "Tortoise"
    assert lifecycle_calls == []

    # Default fold_lifecycle=True still invokes lifecycle folds.
    got_folded = record_serve.read_nodes_batch(
        object(), org_id=ORG, graph_id="g_16061", label="Object",
        keys=["obj_1"], cur=object(),
    )
    assert got_folded["obj_1"]["id"] == "obj_1"
    assert lifecycle_calls == [1, 2]




def test_over_stop_compacts_even_when_usage_signal_refuses_ranking(wiring, monkeypatch, caplog):
    import logging

    from tortoise import projection_eviction as pe

    graph = wiring["graph"]
    usage = _usage(("Point", "hot"))
    stale = UsageReading(**{**usage.__dict__, "stale": True})
    monkeypatch.setattr("tortoise.usage_signal.refresh", lambda **_: stale)
    compacted = []

    def compact(handle, *, before_mutate, deadline):
        before_mutate()
        compacted.append(handle.name)
        return ["Point"]

    monkeypatch.setattr(pe, "_compact_bloated_fulltext_indexes", compact)
    with caplog.at_level(logging.WARNING, logger=pe.__name__):
        assert pe.rank_from_usage_signal(graph, stale, tenant=ORG) == []
        wiring["hook"](None, ORG, 70.0, 105.0)
    assert graph.name in compacted
    assert graph.deleted == []
    messages = [record.getMessage() for record in caplog.records]
    assert sum("usage signal is not orderable" in msg for msg in messages) == len(compacted)
    assert any("compacted_fulltext_labels" in msg for msg in messages)
