"""#16405 — a promoted custom graph must be measured/dumped ONCE, never doubled.

THE FAILURE THIS PINS
---------------------
When an org promotes a custom graph to default, ``organizations.graph_name`` is
moved onto that custom row's namespace while the row itself still reads
``kind='custom'`` (and the demoted legacy default row still reads
``kind='default'`` with its OLD ``team_<org>`` namespace). ``_sweep_graph_list``
then:

1. synthesized the default from ``organizations.graph_name`` (the promoted
   namespace) AND re-emitted the promoted custom row under the same namespace —
   a 2x double-count in ``_record_org_storage`` (223 MB -> 446 MB on prod);
2. skipped the legacy ``kind='default'`` row wholesale, silently dropping the
   ``team_<org>`` namespace it still owns;
3. fed that duplicated list into ``_active_graph_names`` (``Duplicate active
   graph namespace``) and ``_record_graphs`` (``incomplete org storage
   reading``), breaking the live meter and every production eviction pass.

The topology exercised here is the exact prod shape: one ``kind='default'`` row
with a distinct ``team_<org>`` namespace, one ``kind='custom'`` row whose
namespace IS the org pointer, plus sibling custom graphs.
"""
from __future__ import annotations

import time

import pytest

from tortoise.graph_storage import GraphStorageReading

ORG = "3326a01ea34ae595d84de5d8f9"
PROMOTED_GID = "g_2b7e4c9d1a6f8035"
LEGACY_GID = "g_0bcdb207ef7336c3"
SIB1_GID = "g_1111111111111111"
SIB2_GID = "g_2222222222222222"
PROMOTED_NS = f"org_{ORG}_{PROMOTED_GID}"
LEGACY_NS = f"team_{ORG}"
SIB1_NS = f"org_{ORG}_{SIB1_GID}"
SIB2_NS = f"org_{ORG}_{SIB2_GID}"

#: MB the meter reports for each graph when it holds data.
DATA_MB = {PROMOTED_NS: 5.0, LEGACY_NS: 3.0, SIB1_NS: 2.0, SIB2_NS: 1.0}


def _fresh_stamp() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _reading(name: str, total: float, *, ok: bool = True,
             error: str | None = None) -> GraphStorageReading:
    return GraphStorageReading(
        graph_name=name, total_mb=total, indices_mb=0.0, samples=1, repeats=1,
        readings_mb=(total,), min_mb=total, max_mb=total, spread_mb=0.0,
        node_attributes_mb={}, ok=ok, error=error, measured_at=_fresh_stamp())


class _SupabaseSource:
    """Supabase-dialect control plane over the drifted promoted-custom topology.

    ``query(table, select=…, filters=…)`` returning dict rows — the signature
    ``hosted_backup._is_supabase_source`` keys on, so ``org_graph_name`` reads
    ``organizations.graph_name`` (the promoted pointer) while ``graph_metadata``
    overrides the default row's namespace from the legacy ``kind='default'`` row.
    """

    def __init__(self, *, default_rows: list[dict], custom_rows: list[dict],
                 org_graph_name: str) -> None:
        self._org = {"id": ORG, "graph_name": org_graph_name}
        self._graphs = list(default_rows) + list(custom_rows)

    def query(self, table: str, *, select=None, filters=None, order=None, **kw):
        if table == "organizations":
            return [dict(self._org)]
        if table == "graphs":
            rows = list(self._graphs)
            for col, _op, want in (filters or ()):
                if col == "kind":
                    rows = [r for r in rows if r.get("kind") == want]
                elif col == "status":
                    rows = [r for r in rows if r.get("status") == want]
                elif col == "org_id":
                    rows = [r for r in rows if r.get("org_id") == want]
            return [dict(r) for r in rows]
        raise AssertionError(f"unexpected table {table}")


def _supabase_source() -> _SupabaseSource:
    """The prod drift: the org pointer aliases the promoted custom row's
    namespace, while the legacy default row still carries ``team_<org>``."""
    return _SupabaseSource(
        org_graph_name=PROMOTED_NS,
        default_rows=[
            {"id": LEGACY_GID, "org_id": ORG, "name": "default",
             "kind": "default", "namespace": LEGACY_NS, "status": "active",
             "recording": None, "auto_inject": None},
        ],
        custom_rows=[
            {"id": PROMOTED_GID, "org_id": ORG, "name": "live-v4",
             "kind": "custom", "namespace": PROMOTED_NS, "status": "active",
             "recording": None, "auto_inject": None},
            {"id": SIB1_GID, "org_id": ORG, "name": "sib1",
             "kind": "custom", "namespace": SIB1_NS, "status": "active",
             "recording": None, "auto_inject": None},
            {"id": SIB2_GID, "org_id": ORG, "name": "sib2",
             "kind": "custom", "namespace": SIB2_NS, "status": "active",
             "recording": None, "auto_inject": None},
        ],
    )


# ── 1. the sweep list emits every active namespace exactly once ─────────────


def test_sweep_graph_list_emits_the_promoted_graph_once_and_keeps_the_legacy_default():
    from tortoise.backup_sweep import _sweep_graph_list

    rows = _sweep_graph_list(_supabase_source(), ORG)
    namespaces = [r["graph_name"] for r in rows]
    # Four active graphs, four DISTINCT namespaces — the promoted pointer once,
    # the legacy default once, and both siblings.
    assert len(namespaces) == len(set(namespaces)) == 4, rows
    # Default first, pointing at the promoted namespace.
    assert rows[0]["graph_id"] == "default"
    assert rows[0]["graph_name"] == PROMOTED_NS
    # The promoted custom row is NOT emitted a second time (its namespace is the
    # default pointer — the synthesized default already carries it).
    assert [r for r in rows if r["graph_id"] == PROMOTED_GID] == []
    # The distinct legacy default row IS emitted, under its REAL row id (never the
    # "default" literal the synthesized default occupies), as a non-default graph.
    legacy = [r for r in rows if r["namespace"] == LEGACY_NS]
    assert len(legacy) == 1, rows
    assert legacy[0]["graph_id"] == LEGACY_GID
    assert legacy[0]["kind"] == "custom"
    # Both sibling customs survive.
    assert {r["graph_name"] for r in rows} == {
        PROMOTED_NS, LEGACY_NS, SIB1_NS, SIB2_NS}


def test_record_org_storage_measures_the_promoted_graph_once(monkeypatch):
    """#16405 headline: the metering ledger gets the un-doubled org SUM."""
    import tortoise.backup_sweep as bs

    measured: list[str] = []
    recorded: list = []

    class _Db:
        def select_graph(self, name, *a, **kw):
            return object()

    def _measure(p, **kw):
        measured.append(p.graph_name)
        return _reading(p.graph_name, DATA_MB[p.graph_name])

    monkeypatch.setattr(bs, "measure_projection_storage", _measure)
    monkeypatch.setattr(bs, "record_graph_storage",
                        lambda org_id, reading, **kw: recorded.append((org_id, reading)))

    graphs = bs._sweep_graph_list(_supabase_source(), ORG)
    bs._record_org_storage(_Db(), ORG, graphs)

    # The promoted namespace reached the meter EXACTLY once.
    assert measured.count(PROMOTED_NS) == 1, measured
    # Every active graph was measured (the legacy default is not dropped).
    assert sorted(measured) == sorted([PROMOTED_NS, LEGACY_NS, SIB1_NS, SIB2_NS])
    # ONE org reading, the un-doubled SUM.
    assert len(recorded) == 1
    assert recorded[0][0] == ORG
    assert recorded[0][1].total_mb == pytest.approx(sum(DATA_MB.values())), recorded

    # #16435: an unmaterialized legacy `team_<org>` row answers as a missing
    # graph and is counted as 0.0 MB rather than failing the org ledger write.
    from tortoise.graph_storage import _failed_reading

    recorded.clear()

    def _measure_missing_legacy(p, **kw):
        if p.graph_name == LEGACY_NS:
            return _failed_reading(
                p.graph_name, 100, 1, _fresh_stamp(),
                "Invalid graph operation on empty key")
        return _reading(p.graph_name, DATA_MB[p.graph_name])

    monkeypatch.setattr(bs, "measure_projection_storage", _measure_missing_legacy)
    bs._record_org_storage(_Db(), ORG, graphs)
    assert len(recorded) == 1
    assert recorded[0][1].total_mb == pytest.approx(
        DATA_MB[PROMOTED_NS] + DATA_MB[SIB1_NS] + DATA_MB[SIB2_NS]), recorded

    # A non-missing measurement fault still fails closed (no partial ledger write).
    recorded.clear()

    def _measure_transport_fault(p, **kw):
        if p.graph_name == LEGACY_NS:
            return _failed_reading(
                p.graph_name, 100, 1, _fresh_stamp(), "Connection refused")
        return _reading(p.graph_name, DATA_MB[p.graph_name])

    monkeypatch.setattr(bs, "measure_projection_storage", _measure_transport_fault)
    bs._record_org_storage(_Db(), ORG, graphs)
    assert recorded == []


# ── 2. the live meter no longer sees a duplicate namespace ──────────────────


def test_active_graph_names_does_not_raise_on_the_promoted_topology():
    from tortoise.graph_storage import _active_graph_names

    active_rows = [
        {"id": LEGACY_GID, "org_id": ORG, "namespace": LEGACY_NS,
         "status": "active", "kind": "default"},
        {"id": PROMOTED_GID, "org_id": ORG, "namespace": PROMOTED_NS,
         "status": "active", "kind": "custom"},
        {"id": SIB1_GID, "org_id": ORG, "namespace": SIB1_NS,
         "status": "active", "kind": "custom"},
        {"id": SIB2_GID, "org_id": ORG, "namespace": SIB2_NS,
         "status": "active", "kind": "custom"},
    ]
    names = _active_graph_names(_supabase_source(), ORG, active_rows=active_rows)
    assert names == [PROMOTED_NS, LEGACY_NS, SIB1_NS, SIB2_NS]


def test_measure_org_live_storage_counts_a_missing_legacy_default_as_zero(monkeypatch):
    """The un-doubled live total, with a never-materialized ``team_<org>`` at 0 MB."""
    from tortoise import graph_storage

    measured_names: list[str] = []

    class _Db:
        def select_graph(self, name, *a, **kw):
            return object()

    class _Proj:
        def __init__(self):
            self.db = _Db()
            self.graph_name = PROMOTED_NS

    class _Sdk:
        def __init__(self):
            self._proj = _Proj()

    def _sample(p, **kw):
        measured_names.append(p.graph_name)
        if p.graph_name == LEGACY_NS:
            # A registered-but-never-written graph: the engine's own
            # "invalid graph operation on empty key" family.
            raise RuntimeError("Invalid graph operation on empty key")
        return _reading(p.graph_name, DATA_MB[p.graph_name])

    monkeypatch.setattr(graph_storage, "_live_storage_source",
                        lambda sdk: _supabase_source())
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled",
                        lambda: False)
    monkeypatch.setattr(graph_storage, "measure_projection_storage", _sample)
    with graph_storage._live_cache_lock:
        graph_storage._live_cache.clear()
        graph_storage._live_names_cache.clear()

    combined, per_graph = graph_storage.measure_org_live_storage(ORG, sdk=_Sdk())

    assert combined is not None and combined.ok, combined
    # Every ACTIVE graph is present — the legacy default is not dropped.
    assert len(per_graph) == 4, per_graph
    assert per_graph == {
        PROMOTED_NS: 5.0, LEGACY_NS: 0.0, SIB1_NS: 2.0, SIB2_NS: 1.0}
    # The promoted graph was measured once, not twice.
    assert measured_names.count(PROMOTED_NS) == 1, measured_names
    assert combined.total_mb == pytest.approx(8.0)


# ── 3. eviction binds every active row and still refuses true duplicates ────


def _sdk_with_tenant():
    class _Sdk:
        def __init__(self):
            self._record_tenant = (ORG, PROMOTED_GID)
    return _Sdk()


def test_record_graphs_binds_every_active_graph_and_refuses_duplicates(monkeypatch):
    """#16405: live meter fed by _sweep_graph_list supplies ALL 4 graphs so
    _record_graphs binds every row, and still refuses incomplete/duplicate sets."""
    from tortoise import graph_storage, supabase_control
    from tortoise.projection_eviction import _record_graphs

    class _Db:
        def select_graph(self, name, *a, **kw):
            return object()

    class _Proj:
        db = _Db()
        graph_name = PROMOTED_NS

    class _Sdk:
        _proj = _Proj()
        _record_tenant = (ORG, PROMOTED_GID)

    monkeypatch.setattr(graph_storage, "_live_storage_source", lambda sdk: _supabase_source())
    monkeypatch.setattr(graph_storage, "measure_projection_storage", lambda p, **kw: _reading(p.graph_name, DATA_MB[p.graph_name]))
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
    with graph_storage._live_cache_lock:
        graph_storage._live_cache.clear()
        graph_storage._live_names_cache.clear()
    combined, per_graph = graph_storage.measure_org_live_storage(ORG, sdk=_Sdk())
    assert combined is not None and combined.ok
    assert set(per_graph) == {PROMOTED_NS, LEGACY_NS, SIB1_NS, SIB2_NS}

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: object())
    rows = [
        {"id": LEGACY_GID, "org_id": ORG, "namespace": LEGACY_NS, "status": "active", "kind": "default"},
        {"id": PROMOTED_GID, "org_id": ORG, "namespace": PROMOTED_NS, "status": "active", "kind": "custom"},
        {"id": SIB1_GID, "org_id": ORG, "namespace": SIB1_NS, "status": "active", "kind": "custom"},
        {"id": SIB2_GID, "org_id": ORG, "namespace": SIB2_NS, "status": "active", "kind": "custom"},
    ]
    monkeypatch.setattr(graph_storage, "_active_record_rows", lambda source, org, timeout=None: rows)
    result = _record_graphs(_Sdk(), ORG, PROMOTED_NS, PROMOTED_GID, per_graph, time.monotonic() + 60.0)
    assert result == {LEGACY_NS: LEGACY_GID, PROMOTED_NS: PROMOTED_GID, SIB1_NS: SIB1_GID, SIB2_NS: SIB2_GID}

    # An incomplete measured map still refuses (fail-closed, never a partial bind).
    assert _record_graphs(
        _Sdk(), ORG, PROMOTED_NS, PROMOTED_GID,
        {PROMOTED_NS: 5.0, LEGACY_NS: 3.0, SIB1_NS: 2.0},
        time.monotonic() + 60.0) == {}

    # Two distinct rows claiming ONE namespace still refuse.
    dup_rows = [
        {"id": PROMOTED_GID, "org_id": ORG, "namespace": PROMOTED_NS, "status": "active", "kind": "default"},
        {"id": SIB1_GID, "org_id": ORG, "namespace": LEGACY_NS, "status": "active", "kind": "custom"},
        {"id": SIB2_GID, "org_id": ORG, "namespace": LEGACY_NS, "status": "active", "kind": "custom"},
    ]
    monkeypatch.setattr(graph_storage, "_active_record_rows",
                        lambda source, org, timeout=None: dup_rows)
    assert _record_graphs(
        _Sdk(), ORG, PROMOTED_NS, PROMOTED_GID,
        {PROMOTED_NS: 5.0, LEGACY_NS: 3.0, SIB2_NS: 1.0},
        time.monotonic() + 60.0) == {}


def test_cleanly_promoted_twice_drifted_and_pre_graphs_fallback_shapes():
    from tortoise.backup_sweep import _sweep_graph_list, resolve_active_graph
    from tortoise.graph_storage import _active_graph_names

    def row(gid, ns, kind="custom"):
        return {"id": gid, "org_id": ORG, "name": gid, "kind": kind, "namespace": ns, "status": "active", "recording": None, "auto_inject": None}

    clean = _SupabaseSource(org_graph_name=PROMOTED_NS, default_rows=[row(PROMOTED_GID, PROMOTED_NS, "default")], custom_rows=[row(LEGACY_GID, LEGACY_NS), row(SIB1_GID, SIB1_NS)])
    cr = _sweep_graph_list(clean, ORG)
    assert not any(x.get("_invalid") for x in cr)
    assert [(x["graph_id"], x["namespace"]) for x in cr] == [("default", PROMOTED_NS), (LEGACY_GID, LEGACY_NS), (SIB1_GID, SIB1_NS)]
    assert _active_graph_names(clean, ORG, active_rows=[row(PROMOTED_GID, PROMOTED_NS, "default"), row(LEGACY_GID, LEGACY_NS), row(SIB1_GID, SIB1_NS)]) == [PROMOTED_NS, LEGACY_NS, SIB1_NS]

    twice = _SupabaseSource(org_graph_name=PROMOTED_NS, default_rows=[row(SIB1_GID, SIB1_NS, "default")], custom_rows=[row(PROMOTED_GID, PROMOTED_NS)])
    assert not any(x.get("_invalid") for x in _sweep_graph_list(twice, ORG))
    assert [(x["graph_id"], x["namespace"]) for x in _sweep_graph_list(twice, ORG)] == [("default", PROMOTED_NS), (SIB1_GID, SIB1_NS)]

    fb = _sweep_graph_list(_SupabaseSource(org_graph_name=PROMOTED_NS, default_rows=[], custom_rows=[]), ORG)
    assert not any(x.get("_invalid") for x in fb) and [(x["graph_id"], x["namespace"]) for x in fb] == [("default", PROMOTED_NS)]

    # The alias row's real id still resolves to the default surface (#2376) so a
    # graph-bound key on the promoted row is not turned into 403 GRAPH_NOT_FOUND.
    assert resolve_active_graph(_supabase_source(), ORG, PROMOTED_GID)["graph_id"] == "default"
    assert resolve_active_graph(clean, ORG, PROMOTED_GID)["graph_id"] == "default"

    # Duplicate default-namespace rows fail closed everywhere — both the
    # active_rows caller and the plain enumeration.
    dup_src = _SupabaseSource(
        org_graph_name=LEGACY_NS,
        default_rows=[row(LEGACY_GID, LEGACY_NS, "default")],
        custom_rows=[row(SIB2_GID, LEGACY_NS)])
    dup_rows = _sweep_graph_list(dup_src, ORG)
    bad = [x for x in dup_rows if x.get("_invalid")]
    assert len(bad) == 1 and bad[0]["namespace"] == "" and bad[0]["graph_name"] == ""
    assert "Duplicate active graph namespace" in bad[0]["_invalid_reason"]
    with pytest.raises(ValueError, match="Duplicate active graph namespace"):
        resolve_active_graph(dup_src, ORG, SIB2_GID)
    with pytest.raises(ValueError, match="Duplicate active graph namespace"):
        _active_graph_names(dup_src, ORG)
    with pytest.raises(ValueError, match="Duplicate active graph namespace"):
        _active_graph_names(dup_src, ORG, active_rows=[
            row(LEGACY_GID, LEGACY_NS, "default"), row(SIB2_GID, LEGACY_NS)])

    # A default row with no stable id whose namespace drifted from the pointer
    # (torn read) is refused rather than colliding on graph_id="default".
    torn = _sweep_graph_list(_supabase_source(), ORG, active_rows=[
        {"graph_id": "default", "kind": "default", "namespace": LEGACY_NS}])
    torn_bad = [x for x in torn if x.get("_invalid")]
    assert len(torn_bad) == 1 and torn_bad[0]["namespace"] == ""
    assert len({x["graph_id"] for x in torn}) == len(torn)  # no graph_id collision

    # Locator-refusal shape with no stable id must also avoid the default key.
    bad_ns = _sweep_graph_list(_supabase_source(), ORG, active_rows=[
        {"graph_id": "default", "kind": "default",
         "namespace": f"org_{ORG}_g_deadbeefcafebabe"}])
    assert len({x["graph_id"] for x in bad_ns}) == len(bad_ns)
    assert any(x.get("_invalid") and "default Graph row" in x["_invalid_reason"]
               for x in bad_ns)

    # Two distinct rows claiming a NON-default namespace also fail closed.
    dup_nondefault = _SupabaseSource(
        org_graph_name=PROMOTED_NS,
        default_rows=[row(LEGACY_GID, LEGACY_NS, "default")],
        custom_rows=[row(SIB1_GID, LEGACY_NS), row(PROMOTED_GID, PROMOTED_NS)])
    nd_rows = _sweep_graph_list(dup_nondefault, ORG)
    nd_bad = [x for x in nd_rows if x.get("_invalid")]
    assert len(nd_bad) == 1 and nd_bad[0]["graph_id"] == SIB1_GID
    assert "Duplicate active graph namespace" in nd_bad[0]["_invalid_reason"]
