"""#16472 — the `tortoise_rank_options` fast path (22.9s -> <3s on live-v4).

Two live hot spots are removed:

1. `compute_operator_weight` ran per operator (N+1, up to 5 FalkorDB
   round-trips each) inside `TortoiseEP._affected_factors`. The batch form
   `compute_operator_weights_batch` prices N operators in 3 queries, and
   `_affected_factors` prices every resident operator through it once.
2. `_record_scenario_overlay` scanned `public.journal_event` (`_lifecycle_events`)
   once per overlay call — twice when the 1-hop interior differed from the menu —
   to derive `status` for `Object`/`Subject` keys already resident in FalkorDB.
   The resident subset is now read from FalkorDB in one `WHERE n.id IN $ids`
   `ro_query` per fold label, and the resident keys fold the record's own
   lifecycle events through one keyed query per fold label (no tenant-wide
   journal scan — the keyed statement still scans the tenant's journal_event
   range server-side, `#16473` P1/P3). The 1-hop on Postgres is a
   lightweight indexed walk (no overlay hydration), and the overlay is hydrated
   exactly once for the full interior.

Every assertion here reads an OUTPUT of the shipped engine (a resolved weight, a
query count, a hydrated overlay, a ranked option) — never a helper signature or
a mock call-count that would survive the defect it exists to catch.
"""
from __future__ import annotations

import re
import types

import pytest

from tortoise.live import _live_only
from tortoise.weights import (
    MITIGATION_CHARGE_DECREASE,
    MITIGATION_CHARGE_INCREASE,
    compute_operator_weight,
    compute_operator_weights_batch,
)


def _q(result_set):
    return types.SimpleNamespace(result_set=result_set)


def _neutral_rating():
    # bias is INVERTED inside annotation_factor, so all-0.5 == exactly 1.0.
    return (0.5, 0.5, 0.5, 0.5)


def _batch_proj(prop_rows, input_rows, mit_rows):
    """A fake ``proj.g`` answering the 3 batched weight reads (``ro_query``)."""
    queries: list[tuple[str, dict]] = []
    queue = [prop_rows, input_rows, mit_rows]

    def ro_query(q, params=None):
        queries.append((q, params or {}))
        return _q(queue.pop(0))

    return types.SimpleNamespace(
        g=types.SimpleNamespace(ro_query=ro_query)), queries


def _single_proj(op_type="IMPL", rating=None, *, op_targets=0, mitigations=()):
    """The three-query shape ``compute_operator_weight`` reads, canned."""
    rating = _neutral_rating() if rating is None else rating
    queue = [
        [[op_type, *rating]],
        [[op_targets]],
        [[c for c in m] for m in mitigations],
    ]

    def query(q, params=None):
        return _q(queue.pop(0))

    return types.SimpleNamespace(g=types.SimpleNamespace(query=query))


def _single_weight(op_type="IMPL", rating=None, *, op_targets=0, mitigations=()):
    return compute_operator_weight(
        _single_proj(op_type=op_type, rating=rating, op_targets=op_targets,
                     mitigations=mitigations), "op")


def _mit(strength, charge, magnitude, confidence):
    return [strength, charge, magnitude, confidence]


# ── 1. `compute_operator_weights_batch` vs the single form ─────────────────


class TestBatchWeightParity:
    def test_neutral_operator_is_exactly_one(self):
        proj, queries = _batch_proj(
            [["op-a", "IMPL", *_neutral_rating()]], [], [])
        assert compute_operator_weights_batch(proj, ["op-a"]) == {
            "op-a": pytest.approx(1.0)
        }
        assert len(queries) == 3

    def test_nand_with_annotator_dimensions_matches_single_form(self):
        rating = (0.2, 0.9, 0.8, 0.7)
        expected = _single_weight("NAND", rating=rating)
        proj, _ = _batch_proj(
            [["op-n", "NAND", *rating]], [], [])
        got = compute_operator_weights_batch(proj, ["op-n"])
        assert got["op-n"] == pytest.approx(expected)
        # A NAND at neutral carries the structural base — the control that the
        # annotator dimensions actually move it off 1.0.
        assert expected != pytest.approx(1.0)

    def test_nested_input_ops_count_doubles(self):
        proj, _ = _batch_proj(
            [["op-i", "IMPL", *_neutral_rating()]], [["op-i", 1]], [])
        assert compute_operator_weights_batch(proj, ["op-i"]) == {
            "op-i": pytest.approx(2.0)
        }

    def test_live_mitigation_modulates_and_strongest_wins(self):
        # The WEAKER displacement is listed FIRST so the test distinguishes
        # "strongest governs" from "first wins": ×0.80 first, ×2.0 second.
        mitigations = [
            _mit(None, MITIGATION_CHARGE_DECREASE, "slight", 0.5),
            _mit(None, MITIGATION_CHARGE_INCREASE, "strong", 0.5),
        ]
        proj, _ = _batch_proj(
            [["op-m", "IMPL", *_neutral_rating()]], [], [
                ["op-m", *mitigations[0]],
                ["op-m", *mitigations[1]],
            ])
        assert compute_operator_weights_batch(proj, ["op-m"]) == {
            "op-m": pytest.approx(2.0)
        }

    def test_retracted_mitigations_are_excluded_by_the_query(self):
        # The mitigations query must carry the SAME canonical `_live_only`
        # predicate the single form's `_mitigation_modulators` uses — a
        # hand-rolled `status <> 'retracted'` re-admits the other terminal
        # words (#9962/#2901), so the predicate is asserted VERBATIM, not by
        # substring. It must also exclude DRAFT (the non-terminal half).
        proj, queries = _batch_proj(
            [["op-r", "IMPL", *_neutral_rating()]], [], [])
        compute_operator_weights_batch(proj, ["op-r"])
        mit_sql = queries[2][0]
        assert "mitigated_by" in mit_sql
        assert _live_only("m.status") in mit_sql, (
            "the batched mitigations query dropped the canonical live-only "
            "predicate")

    def test_missing_operator_is_neutral(self):
        proj, _ = _batch_proj([], [], [])
        assert compute_operator_weights_batch(proj, ["ghost"]) == {
            "ghost": pytest.approx(1.0)
        }

    def test_empty_and_deduped_input_issues_zero_queries(self):
        proj, queries = _batch_proj([], [], [])
        assert compute_operator_weights_batch(proj, ["", None, 3, "", None]) == {}
        assert queries == []
        assert compute_operator_weights_batch(proj, []) == {}
        assert queries == []

    def test_query_count_is_constant_across_10_vs_100_operators(self):
        for n in (10, 100):
            ids = [f"op-{i}" for i in range(n)]
            prop_rows = [[oid, "IMPL", *_neutral_rating()] for oid in ids]
            input_rows = [[oid, 0] for oid in ids]
            proj, queries = _batch_proj(prop_rows, input_rows, [])
            got = compute_operator_weights_batch(proj, ids)
            assert len(got) == n
            assert len(queries) == 3, (
                f"{n} operators cost {len(queries)} queries; the batch is O(1)")
            assert all(w == pytest.approx(1.0) for w in got.values())

    def test_dynamic_mode_delegates_per_id(self):
        def query(q, params=None):
            if "RETURN o.op_type" in q:
                return _q([["IMPL", *_neutral_rating()]])
            if "RETURN count(p)" in q:
                return _q([[0]])
            if "mitigated_by" in q:
                return _q([])
            if "msg_alpha" in q:
                return _q([[0.0]])
            raise AssertionError(f"unexpected query: {q}")

        proj = types.SimpleNamespace(g=types.SimpleNamespace(query=query))
        # use_dynamic=True cannot batch; it delegates per id (5 queries per
        # operator: props + count + 2 dynamic rels + mitigations). With
        # msg_alpha=0.0 the dynamic multiplier is 0.5 × 0.5 = 0.25.
        got = compute_operator_weights_batch(proj, ["a", "b"], use_dynamic=True)
        assert got == {"a": pytest.approx(0.25), "b": pytest.approx(0.25)}


# ── 2. `_affected_factors` prices resident operators in ONE batch ──────────


def _fake_ep_proj(n_operators, *, op_type="IMPL", rating=None,
                  input_op_count=0, mitigations=()):
    """A fake ``proj.g`` answering `_affected_factors`'s batch walks.

    Batch 1 returns ``n_operators`` operators, Batch 2 returns two live Point
    inputs per operator (idx 0/1), Batch 3 returns no direct edges, and the
    weight batch returns the configured props / nested-op count / mitigations.
    Every query is recorded so the caller can count the weight-batch ones.
    """
    rating = _neutral_rating() if rating is None else rating
    op_rows = [[f"op-{i}", op_type, None, None] for i in range(n_operators)]
    input_rows = []
    for i in range(n_operators):
        for j in (0, 1):
            input_rows.append([
                f"op-{i}", f"claim-{i}-{j}", j, "live", False, False, None,
                "asserted", ["Point"], False,
            ])
    weight_queries: list[str] = []

    def weight_query(q, params=None):
        # The weight batch is READ-ONLY (`ro_query`).
        weight_queries.append(q)
        ids = (params or {}).get("ids", [])
        if "coalesce(o.annotator_bias" in q:
            return _q([[oid, op_type, *rating] for oid in ids])
        if "AND p.is_operator = true" in q:
            return _q([[oid, input_op_count] for oid in ids])
        if "mitigated_by" in q:
            return _q([[oid, *m] for oid in ids for m in mitigations])
        return _q([])

    def query(q, params=None):
        # The single-form `compute_operator_weight` props/count reads are a
        # DIFFERENT shape (`{id:$id}`, no `IN $ids`): they answer empty here so
        # a revert to the per-operator path cannot silently return the batch
        # value (the single form's totality guard then answers 1.0).
        if "RETURN DISTINCT o.id, o.op_type, o.label, o.direction" in q:
            return _q(list(op_rows))
        if "RETURN o.id, c.id, r.idx" in q:
            return _q(list(input_rows))
        return _q([])

    return types.SimpleNamespace(
        g=types.SimpleNamespace(query=query, ro_query=weight_query),
    ), weight_queries


def test_affected_factors_weight_query_count_is_constant_across_5_and_40():
    from tortoise.ep import TortoiseEP

    for n in (5, 40):
        proj, weight_queries = _fake_ep_proj(n)
        ep = TortoiseEP(proj)
        # A claim set that anchors all operators (any non-empty id works — the
        # fake answers Batch 1 with the full operator list regardless).
        factors = ep._affected_factors({"claim-0-0"})
        assert len(factors) == n, factors
        assert len(weight_queries) == 3, (
            f"{n} operators cost {len(weight_queries)} weight queries; "
            "the resident batch must be O(1)")


def test_affected_factors_weight_matches_single_form():
    from tortoise.ep import TortoiseEP

    rating = (0.2, 0.9, 0.8, 0.7)
    mitigations = [_mit(None, MITIGATION_CHARGE_INCREASE, "strong", 0.5)]
    proj, _ = _fake_ep_proj(
        1, op_type="NAND", rating=rating, input_op_count=1,
        mitigations=mitigations)
    factors = TortoiseEP(proj)._affected_factors({"claim-0-0"})
    assert len(factors) == 1
    assert factors[0][0] == "op-0"
    weight = factors[0][3]
    # The batch result must equal the single-form oracle on the same shape.
    expected = compute_operator_weight(
        _single_proj(op_type="NAND", rating=rating, op_targets=1,
                     mitigations=mitigations), "op")
    assert weight == pytest.approx(expected)
    assert expected != pytest.approx(1.0)


# ── 3. `_record_scenario_overlay` mixed FalkorDB residency ─────────────────


class _FakeGraph:
    """FalkorDB stub answering the resident Object/Subject `ro_query`s and an
    empty ``query`` (so the EP scenario runs on an otherwise-empty graph).

    Each row is projected from the query's OWN ``RETURN`` list, not a canned
    7-column tuple: a mutant that drops a stage column from the Cypher (leaving
    the Python ``cols`` tuple intact) shifts the zipped values and reddens the
    stage-position test instead of staying green (#16473 P3).
    """

    _POSITION_ORDER = (
        "isClosed", "pipelineSlot", "pipelineOutcome",
        "pipelineStageSince", "pipelineStageKey", "pipelineStageId",
    )

    def __init__(self, resident_status):
        self.resident_status = resident_status
        self.ro_calls: list[str] = []
        self.query_calls: list[str] = []

    def ro_query(self, q, params=None):
        self.ro_calls.append(q)
        label = "Object" if "n:Object" in q else "Subject"
        match = re.search(r"\bRETURN\s+(.*)$", q, re.IGNORECASE | re.DOTALL)
        ret_cols = [
            part.strip().split(".")[-1].strip()
            for part in (match.group(1).split(",") if match else "")
        ]
        ret_cols = [c for c in ret_cols if c and c != "id"]
        ids = (params or {}).get("ids", [])
        rows = []
        for k in ids:
            if k not in self.resident_status[label]:
                continue
            val = self.resident_status[label][k]
            # A bare value is the `status`; a sequence is (status, *position
            # cols) for :Object's stage fold (isClosed/pipelineSlot/…).
            seq = list(val) if isinstance(val, (list, tuple)) else [val]
            by_name = {"status": seq[0] if seq else None}
            for name, v in zip(self._POSITION_ORDER, seq[1:], strict=False):
                by_name[name] = v
            rows.append([k, *[by_name.get(c) for c in ret_cols]])
        return _q(rows)

    def query(self, q, params=None):
        self.query_calls.append(q)
        return _q([])


def _fake_proj(resident_status):
    graph = _FakeGraph(resident_status)
    proj = types.SimpleNamespace(g=graph)
    proj.close = lambda: None
    return proj, graph


def _arm_pg_16472(sdk, monkeypatch, org_id, graph_id, conn):
    from tortoise import record_serve, record_writer

    monkeypatch.setattr(sdk, "_record_tenant", (org_id, graph_id))
    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda: "postgresql://fake")
    monkeypatch.setattr(record_serve, "open_record", lambda: conn)


@pytest.fixture
def pg_sdk(tmp_path):
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "fold.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        yield sdk
    finally:
        sdk.close()


def test_overlay_resident_objects_skip_lifecycle_scan(pg_sdk, monkeypatch):
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service"}
    conn.nodes.setdefault("subject", {})["subj-0"] = {
        "node_key": "subj-0", "id": "subj-0", "name": "Agent",
        "subject_kind": "other"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
        ("IMPL", "Subject", "subj-0", "Point", "p0", 2, None, None, None, None),
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    # obj-0 and subj-0 are resident in FalkorDB with cached statuses.
    proj, graph = _fake_proj({
        "Object": {"obj-0": "live"}, "Subject": {"subj-0": "archived"}})
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    # The record is SILENT for both keys (no lifecycle event, no carrier), so
    # the cached FalkorDB status is what answers.
    assert overlay["nodes"]["obj-0"]["status"] == "live", (
        "the resident Object's cached FalkorDB status was not preserved")
    assert overlay["nodes"]["subj-0"]["status"] == "archived", (
        "the resident Subject's cached FalkorDB status was not preserved")
    assert conn.lifecycle_scans == 0, (
        "resident Object/Subject still triggered a tenant-wide journal scan")
    # ...but their record lifecycle events are probed by ONE keyed query per
    # fold label (both NAME and ID coordinates), never the whole stream.
    assert conn.keyed_lifecycle_queries >= 1, (
        "resident Object/Subject did not consult the record's own lifecycle "
        "events (#16473 P1: the cache must not override record truth)")
    keyed = [sql for sql, _ in conn.executed
             if "journal_event" in sql and "unnest(%s::text[])" in sql]
    assert keyed, "no keyed lifecycle query was issued for the resident keys"
    assert all("ANY(%s)" in sql for sql in keyed)
    # One static ro_query per fold label; the resident path issues no
    # tenant-wide journal scan.
    assert any("n:Object" in q for q in graph.ro_calls)
    assert any("n:Subject" in q for q in graph.ro_calls)


def test_overlay_resident_object_uses_record_newer_status(
        pg_sdk, monkeypatch):
    """#16473 P1: when the record carries a lifecycle event newer than the
    resident FalkorDB cache (CacheFoldDenial / deferred fold), the record's
    folded status WINS over the stale cached one."""
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
    ]
    conn.lifecycle_rows = [{
        "seq": 7, "event_type": "EntityMutated", "event_kind": None,
        "object_name": None, "about_entities": None,
        "about_entities_camel": None, "label": "Object",
        "node_id": "obj-0", "restatus_status": "archived",
        "birth_status": None, "node_id_raw": "obj-0",
    }]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    # The resident cache still says `live` — the record is ahead of it.
    proj, _graph = _fake_proj({"Object": {"obj-0": "live"}, "Subject": {}})
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    assert overlay["nodes"]["obj-0"]["status"] == "archived", (
        "the stale resident cache overrode the record's newer EntityMutated "
        f"status: {overlay['nodes']['obj-0']}")
    assert conn.lifecycle_scans == 0


def test_overlay_resident_object_with_no_status_keeps_status_absent(
        pg_sdk, monkeypatch):
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    # Resident but with `n.status IS NULL` — the live cached state is ABSENT.
    proj, _graph = _fake_proj({"Object": {"obj-0": None}, "Subject": {}})
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    assert "status" not in overlay["nodes"]["obj-0"], (
        "a resident Object with NULL cached status and a silent record must "
        f"stay status-absent: {overlay['nodes']['obj-0']}")
    assert conn.lifecycle_scans == 0


def test_overlay_resident_object_carrier_survives_null_cache_status(
        pg_sdk, monkeypatch):
    """#16473 P1: a record supersession carrier derives `superseded`; a NULL
    cached FalkorDB status must NOT erase it (the pre-fix `props.pop`)."""
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service", "superseded_by": "obj-1"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    proj, _graph = _fake_proj({"Object": {"obj-0": None}, "Subject": {}})
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    assert overlay["nodes"]["obj-0"]["status"] == "superseded", (
        "the record's supersession carrier was erased by a NULL cached "
        f"status: {overlay['nodes']['obj-0']}")
    assert conn.lifecycle_scans == 0


def test_overlay_resident_object_preserves_stage_position_props(
        pg_sdk, monkeypatch):
    """#16472 P1: a resident Object's connector/pack STAGE props are
    projection-owned and live ONLY in FalkorDB (not in the record row), so the
    resident fast path must read them from the cache — or a stage-closed Object
    re-reads as live. ``#9974``/``#10198`` parity for the position axis."""
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    # status + the six STAGE position props, all resident in FalkorDB.
    proj, _graph = _fake_proj({
        "Object": {"obj-0": ("archived", True, "terminal", "done",
                             "2026-01-01", "pipeline-key", "stage-id")},
        "Subject": {},
    })
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    node = overlay["nodes"]["obj-0"]
    assert node["status"] == "archived"
    assert node["isClosed"] is True, (
        "the stage-closed position prop was not read from FalkorDB")
    assert node["pipelineSlot"] == "terminal"
    assert node["pipelineOutcome"] == "done"
    assert node["pipelineStageSince"] == "2026-01-01"
    assert node["pipelineStageKey"] == "pipeline-key"
    assert node["pipelineStageId"] == "stage-id"
    assert conn.lifecycle_scans == 0, (
        "a resident Object with stage props still triggered a tenant-wide "
        "journal scan")


def test_overlay_mixed_residency_folds_only_the_absent_key(
        pg_sdk, monkeypatch):
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service"}
    conn.nodes.setdefault("object", {})["obj-1"] = {
        "node_key": "obj-1", "id": "obj-1", "name": "Two",
        "object_kind": "service"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
        ("IMPL", "Object", "obj-1", "Point", "p0", 2, None, None, None, None),
    ]
    conn.lifecycle_rows = [{
        "seq": 1, "event_type": "EntityMutated", "event_kind": None,
        "object_name": None, "about_entities": None,
        "about_entities_camel": None, "label": "Object",
        "node_id": "obj-1", "restatus_status": "archived",
        "birth_status": None, "node_id_raw": "obj-1",
    }]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)
    # obj-0 resident (live), obj-1 ABSENT from FalkorDB -> folds from the stream.
    proj, _graph = _fake_proj({"Object": {"obj-0": "live"}, "Subject": {}})
    pg_sdk._proj = proj

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    assert overlay["nodes"]["obj-0"]["status"] == "live", (
        "the resident Object lost its cached FalkorDB status")
    assert overlay["nodes"]["obj-1"]["status"] == "archived", (
        "the cache-absent Object did not fold its journal_event status")
    assert conn.lifecycle_scans == 1, (
        f"expected exactly one tenant-wide lifecycle scan for the absent key, "
        f"got {conn.lifecycle_scans}")
    assert conn.keyed_lifecycle_queries >= 1


# ── 4. `_rank_options` with `interior != menu` hydrates the overlay ONCE ────


def test_rank_options_one_hop_hydrates_overlay_once(pg_sdk, monkeypatch):
    """The 1-hop on Postgres resolves claims without a menu overlay, so the
    interior overlay is hydrated exactly once and resident Objects cost zero
    lifecycle scans."""
    from tortoise import record_serve, record_writer

    sdk = pg_sdk
    org_id, graph_id = "org-16472", "graph-16472"
    decision_id = "pg-decision-16472"
    opt_a, opt_b = "opt-a", "opt-b"
    claim_1 = "claim-1"
    op_1 = "op-1"
    op_2 = "op-2"  # a nested operator among the 1-hop candidates, to strip

    executed: list[tuple[str, tuple | None]] = []
    lifecycle_scans: list[int] = []

    class _PgCur:
        def __init__(self):
            self._rows = []
            self._one = None

        def execute(self, sql, params=None):
            executed.append((sql, params))
            norm = " ".join(sql.split())
            if "set_config" in norm or "pg_roles" in norm:
                self._one = (org_id, False)
            elif "journal_event" in norm:
                lifecycle_scans.append(1)
                self._rows = []
                self._one = None
            elif "FROM public.event" in norm:
                self._one = (decision_id, "decision",
                             "2026-12-15T01:00:00Z")
            elif "FROM public.point" in norm and "point_kind = 'decision'" in norm:
                self._one = None
            elif "consideredIn" in norm and "FROM public.relation" in norm:
                self._rows = [
                    (opt_a, "consideredIn"),
                    (opt_b, "consideredIn"),
                    (opt_a, "selectedIn"),
                ]
                self._one = None
            elif "rel_type IN ('IMPL', 'NAND')" in norm:
                has_src = "src_key = ANY(%s)" in norm
                has_tgt = "tgt_key = ANY(%s)" in norm
                if has_src and has_tgt:
                    # The overlay's incident relation read (both ends anchored).
                    self._rows = []
                elif has_tgt:
                    # (b) operators whose output reaches a menu member.
                    self._rows = [(op_1,)]
                elif has_src:
                    # (d1) operators' outgoing claim ids, LABEL-AWARE, with a
                    # nested operator (op-2) among the Point targets to strip.
                    self._rows = [
                        ("Point", opt_a),
                        ("Point", claim_1),
                        ("Point", op_2),
                    ]
                else:
                    self._rows = []
                self._one = None
            elif "FROM public.relation" in norm:
                self._rows = []
                self._one = None
            elif "FROM public.point" in norm and "is_operator = true" in norm:
                keys = (params[2] if len(params) > 2
                        and isinstance(params[2], (list, tuple)) else [])
                # (c)/(d2): op-1 and op-2 are the genuine operators.
                self._rows = [
                    (op,) for op in (op_1, op_2) if op in keys
                ]
                self._one = None
            elif "FROM public." in norm:
                self._rows = []
                self._one = None
            else:
                self._rows = []
                self._one = None

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._one

        def close(self):
            return None

    class _PgConn:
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
        if label != "Point":
            return {}
        return {
            key: {
                "id": key,
                "content": key,
                "status": "live" if key != opt_b else "draft",
                "point_kind": "claim",
            }
            for key in keys if key in (opt_a, opt_b, claim_1)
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
    # The JSONL/fallback arm must NOT be used on Postgres; the overlay-form
    # helper is the thing the lightweight walk replaces.
    def _boom(*_a, **_k):
        raise AssertionError(
            "_record_rank_one_hop_and_overlay called on the PG path")
    monkeypatch.setattr(sdk, "_record_rank_one_hop_and_overlay", _boom)

    ranked = sdk._rank_options(decision_id)

    assert len(overlay_calls) == 1, (
        f"_rank_options hydrated the overlay {len(overlay_calls)} times; the "
        "1-hop must not hydrate a menu overlay first")
    assert claim_1 in overlay_calls[0], (
        f"the 1-hop claim was not added to the interior: {overlay_calls[0]}")
    assert op_2 not in overlay_calls[0], (
        f"a nested operator was not stripped from the 1-hop interior: "
        f"{overlay_calls[0]}")
    assert len(opened) == 1, (
        f"_rank_options opened {len(opened)} record connections, expected 1")
    assert all(c.closed for c in opened), (
        "a pooled Postgres record connection was left open")
    assert lifecycle_scans == [], (
        "a Points-only interior still triggered a journal_event scan")
    assert ranked["decision_id"] == decision_id
    assert ranked["selected"] == [opt_a]
    roles = {r["option_id"]: r["role"] for r in ranked["options"]}
    assert roles == {opt_a: "selected", opt_b: "rejected"}
    # The 1-hop claim is inside the calculation's scope, so its evidence is
    # folded into the ranking rather than dropped.
    scope = ranked.get("scope")
    assert scope is not None and claim_1 in scope, (
        f"the 1-hop claim {claim_1!r} is absent from the reported scope: {scope}")


def test_rank_options_jsonl_arm_reuses_the_menu_overlay(pg_sdk, monkeypatch):
    """#16473 F3: on the JSONL/fallback arm the 1-hop helper hydrates the menu
    overlay, and `_rank_options` reuses it when the interior did not grow — the
    same interior is never shaped twice."""
    sdk = pg_sdk
    out = sdk.write_question(["opt a", "opt b"], [], 0)
    # Select the JSONL/fallback truth-store arm explicitly (a projected SDK
    # with no unprojected journal writes reports source=None).
    monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)

    overlay_calls: list[list[str]] = []
    _orig_overlay = sdk._record_scenario_overlay

    def _counted_overlay(seed_ids):
        overlay_calls.append(list(seed_ids))
        return _orig_overlay(seed_ids)

    monkeypatch.setattr(sdk, "_record_scenario_overlay", _counted_overlay)
    ranked = sdk._rank_options(out["decision_id"])

    assert len(overlay_calls) == 1, (
        f"JSONL/fallback arm hydrated the scenario overlay "
        f"{len(overlay_calls)} times; the menu overlay the 1-hop helper built "
        "must be reused when the interior did not grow")
    assert ranked["decision_id"] == out["decision_id"]
