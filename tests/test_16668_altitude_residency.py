"""#16668 — altitude-aware soft retention for projection eviction.

Extends `projection_eviction.py`'s recency × class-multiplier score with the
bounded SKOS `Concept.behavior.altitude` multiplier (`#10061` / `#16667`):

1. At equal read recency, a Business Spine Object (`product-strategy:feature`,
   `core:goal`) outranks an Execution Object (`dev:epic`) and a Daily Ops Object
   (`dev:code`, `dev:issue`).
2. A fresh, recently served Daily Ops item STILL outranks an old/untouched
   Spine item — soft retention, not a pin (`#13990` C4 + owner ruling).
3. Under a burst of one-off Daily Ops writes (and another tenant's hot entries
   in the same signal), Spine items survive the eviction sweep while the burst
   is evicted first — no thrash and no `resident_pin.pin()` involvement.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tortoise.concept_cache import VALID_ALTITUDES
from tortoise.pack_registry import PackRegistry
from tortoise.projection_eviction import (
    ALTITUDE_BOOSTER,
    PRODUCTION_HOT_FLOOR,
    _altitude_for_kind,
    make_room,
    rank_from_usage_signal,
    select,
)
from tortoise.usage_signal import UsageEntry, UsageReading

REPO = Path(__file__).resolve().parents[1]
ORG = "org-16668"
OTHER_ORG = "org-16668-other"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def registry() -> PackRegistry:
    reg = PackRegistry(REPO / "packs")
    reg.load_all()
    assert reg.errors == {}, reg.errors
    return reg


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _usage(*entries: tuple[str, str, str, float]) -> UsageReading:
    """A UsageReading from ``(tenant, label, key, days_ago)`` entries."""
    out: dict[tuple[str, str, str], UsageEntry] = {}
    for tenant, label, key, days_ago in entries:
        stamp = _ago(days_ago)
        out[(tenant, label, key)] = UsageEntry(
            tenant=tenant, label=label, key=key, last_served_at=stamp,
            first_served_at=stamp, serve_count=2)
    return UsageReading(
        source="test-16668", as_of=NOW.isoformat(), entries=out,
        served_total=len(out), pruned=0, pruned_before=None, capped=False,
        lines_read=len(out), lines_skipped=0, undated_serves=0,
        unresolved_skips=0, offset=0, replayed=False, stale=False)


class _Graph:
    """Minimal graph handle for the resident scan, Meta marker and DELETE."""

    name = "org_16668_g"

    def __init__(self, nodes: list[tuple[str, str, object]]) -> None:
        # label -> [(key, kind)] where kind is a slug or a {prop: value} map.
        self.nodes: dict[str, list[tuple[str, object]]] = {}
        for label, key, kind in nodes:
            self.nodes.setdefault(label, []).append((key, kind))
        self.deleted: list[str] = []
        self.meta: dict[str, object] = {}

    @property
    def node_count(self) -> int:
        return sum(len(items) for items in self.nodes.values())

    def _ids(self) -> dict[int, tuple[str, str]]:
        out: dict[int, tuple[str, str]] = {}
        for label in sorted(self.nodes):
            for key, _kind in self.nodes[label]:
                out[len(out) + 1] = (label, key)
        return out

    def reading(self):
        from tortoise.graph_storage import GraphStorageReading

        total = float(self.node_count)
        return GraphStorageReading(
            graph_name=self.name, total_mb=total, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(total,), min_mb=total, max_mb=total,
            spread_mb=0.0, measured_at=datetime.now(UTC).isoformat(), ok=True,
            error=None)

    def query(self, statement: str, params: dict | None = None) -> object:
        params = params or {}

        class _R:
            result_set = []  # noqa: RUF012 — throwaway fake result container

        if "MERGE (n:Meta" in statement:
            for key, value in dict(params.get("props") or {}).items():
                self.meta[key] = value
            _R.result_set = []
            return _R()
        if ":Meta" in statement and "DETACH DELETE" not in statement:
            _R.result_set = [[self.meta.get("coverage"),
                              self.meta.get("hot_keys")]]
            return _R()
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
                self.nodes[label] = [
                    (k, kind) for k, kind in self.nodes[label] if k != key
                ]
                self.deleted.append(key)
                removed += 1
            _R.result_set = [[removed]]
            return _R()
        if "RETURN id(n)" in statement:
            for node_id, (label, key) in self._ids().items():
                if f":{label}" in statement and key == params.get("key"):
                    _R.result_set = [[node_id]]
                    return _R()
            _R.result_set = []
            return _R()
        # the bounded resident scan: keys + kind metadata
        for label in self.nodes:
            if f"MATCH (n:{label})" in statement:
                start = int(params.get("start", 0))
                limit = int(params["limit"])
                page = self.nodes[label][start:start + limit]
                raw_prop = {
                    "Object": "objectKind", "Subject": "subjectKind",
                    "Point": "pointKind", "Event": "eventKind",
                    "Source": "sourceKind",
                }.get(label, "kind")

                def _props(kind, raw_prop=raw_prop):
                    if isinstance(kind, dict):
                        return dict(kind)
                    return {raw_prop: kind} if kind is not None else {}

                def _expr_value(expr: str, props: dict):
                    expr = expr.strip()
                    match = re.fullmatch(r"coalesce\((.*)\)", expr, re.S)
                    if match:
                        for name in re.findall(r"n\.(\w+)", match.group(1)):
                            if props.get(name) is not None:
                                return props[name]
                        return None
                    name = re.fullmatch(r"n\.(\w+)", expr)
                    return props.get(name.group(1)) if name else None

                collect = re.search(
                    r"RETURN collect\(\[(.*?)\]\)", statement, re.S)
                rows = []
                if collect:
                    # split top-level commas (coalesce(...) nests commas)
                    exprs, depth, buf = [], 0, ""
                    for ch in collect.group(1):
                        if ch == "," and depth == 0:
                            exprs.append(buf)
                            buf = ""
                            continue
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                        buf += ch
                    exprs.append(buf)
                    for key, kind in page:
                        props = _props(kind)
                        rows.append(
                            [key] + [_expr_value(e, props) for e in exprs[1:]])
                # Mimic OpenCypher `collect()`: a pair list is non-null even
                # when an element is null, whereas parallel `collect()`s drop
                # nulls and shift later rows.
                if "collect([" in statement:
                    _R.result_set = [[rows]]
                else:
                    _R.result_set = [[
                        [key for key, _kind in page],
                        [kind for _key, kind in page if kind is not None],
                    ]]
                return _R()
        _R.result_set = [[[]]]
        return _R()


def test_equal_recency_spine_outranks_execution_and_ops(registry):
    """Spine > execution > ops at equal read recency; multiplier is bounded."""
    assert (frozenset({"spine", "execution", "ops"}) == VALID_ALTITUDES)
    assert ALTITUDE_BOOSTER["spine"] > ALTITUDE_BOOSTER["execution"] > ALTITUDE_BOOSTER["ops"]
    assert ALTITUDE_BOOSTER["spine"] <= 2.0, "altitude is soft, not permanent"

    graph = _Graph([
        ("Object", "legacy", None),
        ("Object", "feat", "product-strategy:feature"),
        ("Object", "goal", "core:goal"),
        ("Object", "epic", "dev:epic"),
        ("Object", "code", "dev:code"),
        ("Object", "issue", "dev:issue"),
    ])
    keys = ("legacy", "feat", "goal", "epic", "code", "issue")
    usage = _usage(*((ORG, "Object", key, 3.0) for key in keys))

    ranked = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry)
    by_key = {item.key: item for item in ranked}
    # A null-kind node keeps its position without stealing the next node's
    # altitude, and a bare ConceptCache resolves kind slugs via resolve_altitude.
    assert by_key["legacy"].altitude is None
    assert by_key["legacy"].altitude_booster == 1.0
    assert by_key["feat"].altitude == "spine"
    assert by_key["goal"].altitude == "spine"
    assert by_key["epic"].altitude == "execution"
    assert by_key["code"].altitude == "ops"
    assert by_key["issue"].altitude == "ops"

    via_cache = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry.concept_cache)
    assert {item.key: item.altitude for item in via_cache}["feat"] == "spine"

    assert by_key["feat"].score == pytest.approx(by_key["goal"].score)
    assert by_key["feat"].score > by_key["epic"].score
    assert by_key["epic"].score > by_key["code"].score
    assert by_key["code"].score == pytest.approx(by_key["issue"].score)
    # Coldest-first order puts both ops objects ahead of the spine objects.
    order = [item.key for item in ranked]
    assert order.index("code") < order.index("epic") < order.index("feat")


def test_kind_resolution_uses_label_scheme_and_canonical_ids(registry):
    """:Source documents resolve their genre, and raw slugs cannot cross schemes."""
    graph = _Graph([
        ("Source", "research-doc", {
            "kindConceptId": "cpt_core_document", "documentKind": "research"}),
        ("Source", "brief-doc", {
            "kindConceptId": "cpt_core_document", "documentKind": "brief"}),
        ("Source", "diary", {
            "kindConceptId": "cpt_core_document", "documentKind": "transcript"}),
        # `decision` is a no-altitude Point kind and a spine Event kind: the
        # Point must not borrow the Event's altitude.
        ("Point", "legacy-decision", {"pointKind": "decision"}),
        ("Point", "point-milestone", {"pointKind": "milestone"}),
        ("Point", "point-qualified", {"pointKind": "core:milestone"}),
        ("Event", "event-decision", {"eventKind": "decision"}),
        ("Event", "event-milestone", {"eventKind": "milestone"}),
        ("Object", "pack-kind", {"objectKind": "dev:code"}),
    ])
    usage = _usage(
        *((ORG, "Source", k, 2.0)
          for k in ("research-doc", "brief-doc", "diary")),
        (ORG, "Point", "legacy-decision", 2.0),
        (ORG, "Point", "point-milestone", 2.0),
        (ORG, "Point", "point-qualified", 2.0),
        (ORG, "Event", "event-decision", 2.0),
        (ORG, "Event", "event-milestone", 2.0),
        (ORG, "Object", "pack-kind", 2.0),
    )
    ranked = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry)
    by_key = {item.key: item for item in ranked}
    assert by_key["research-doc"].altitude == "spine"
    assert by_key["brief-doc"].altitude == "execution"
    assert by_key["diary"].altitude == "ops"
    assert by_key["legacy-decision"].altitude is None
    assert by_key["point-milestone"].altitude is None
    assert by_key["point-qualified"].altitude is None
    assert by_key["event-decision"].altitude == "spine"
    assert by_key["event-milestone"].altitude == "execution"
    assert by_key["pack-kind"].altitude == "ops"
    assert (by_key["research-doc"].score > by_key["brief-doc"].score
            > by_key["diary"].score)


def test_resolver_fault_fails_closed_without_fallthrough():
    """A conflicting-kind resolver fault yields no boost, never the next slug."""
    calls = []

    class _FaultyRegistry:
        def resolve_altitude(self, kind):
            calls.append(kind)
            if kind == "cpt_conflict":
                raise RuntimeError("behavior conflict")
            return "spine"

    assert _altitude_for_kind(
        ("cpt_conflict", None, None, "research"), _FaultyRegistry(), "Object"
    ) is None
    assert calls == ["cpt_conflict"]


def test_fresh_daily_ops_outranks_old_untouched_spine(registry):
    """Soft retention: fresh Ops stays live; Spine is perennial, never pinned."""
    graph = _Graph([
        ("Object", "spine-never", "core:goal"),
        ("Object", "spine-stale", "product-strategy:feature"),
        ("Object", "ops-fresh", "dev:code"),
    ])
    usage = _usage(
        (ORG, "Object", "ops-fresh", 0.05),   # served ~72 minutes ago
        (ORG, "Object", "spine-stale", 60.0), # read two months ago
        # spine-never is untouched (never served)
    )
    ranked = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry)
    by_key = {item.key: item for item in ranked}

    assert by_key["spine-never"].heat == 0.0
    assert by_key["ops-fresh"].heat > PRODUCTION_HOT_FLOOR
    assert by_key["ops-fresh"].score > by_key["spine-stale"].score
    assert by_key["spine-stale"].score > by_key["spine-never"].score
    assert [item.key for item in ranked] == [
        "spine-never", "spine-stale", "ops-fresh"]

    # The hot-floor gate protects the fresh Daily Ops key from eviction.
    evictable = select(ranked, batch=10, hot_floor=PRODUCTION_HOT_FLOOR)
    assert "ops-fresh" not in {item.key for item in evictable}
    assert {item.key for item in evictable} == {"spine-never", "spine-stale"}


def test_spine_survives_daily_ops_burst_sweep_without_thrashing(registry):
    """A one-off Daily Ops burst is evicted first; Spine survives with no thrash."""
    burst = [f"ops-{i:02d}" for i in range(30)]
    nodes = [("Object", key, "dev:code") for key in burst]
    nodes += [
        ("Object", "spine-goal", "core:goal"),
        ("Object", "spine-feat", "product-strategy:feature"),
        ("Object", "ops-hot", "dev:code"),
    ]
    graph = _Graph(nodes)
    # Tenant A: only ops-hot was recently served. Tenant B: the whole burst is
    # hot in ANOTHER tenant's partition and must not protect tenant A's keys.
    usage = _usage(
        (ORG, "Object", "ops-hot", 0.001),
        *((OTHER_ORG, "Object", key, 0.001) for key in burst),
    )
    ranked = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry)
    by_key = {item.key: item for item in ranked}
    assert all(by_key[key].heat == 0.0 for key in burst)
    assert all(by_key[key].score < by_key["spine-goal"].score for key in burst)

    target_mb = float(graph.node_count - 12)
    report = make_room(
        graph, target_mb=target_mb, measure=graph.reading,
        record_probe=lambda candidate: True, ranked=ranked, tenant=ORG,
        now=NOW, batch=12, max_passes=1,
        hot_floor=PRODUCTION_HOT_FLOOR, dry_run=False,
    )
    assert report.ok, report.as_dict()
    assert report.removed == 12
    assert set(graph.deleted) <= set(burst)
    assert "spine-goal" not in graph.deleted
    assert "spine-feat" not in graph.deleted
    assert "ops-hot" not in graph.deleted
    remaining = {key for items in graph.nodes.values() for key, _ in items}
    assert {"spine-goal", "spine-feat", "ops-hot"} <= remaining

    # A second selection pass keeps taking the burst prefix — no Spine thrash.
    ranked_again = rank_from_usage_signal(
        graph, usage, tenant=ORG, now=NOW, registry=registry)
    next_batch = select(
        ranked_again, batch=12, hot_floor=PRODUCTION_HOT_FLOOR,
        attempted=[("object", key) for key in graph.deleted])
    assert {item.key for item in next_batch} <= set(burst)
