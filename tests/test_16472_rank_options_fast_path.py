"""#16472 — the `tortoise_rank_options` fast path (22.9s -> <3s on live-v4).

Two live hot spots are removed:

1. `compute_operator_weight` ran per operator (N+1, up to 5 FalkorDB
   round-trips each) inside `TortoiseEP._affected_factors`. The batch form
   `compute_operator_weights_batch` prices N operators in 3 queries, and
   `_affected_factors` prices every resident operator through it once.
2. `_record_scenario_overlay` scanned `public.journal_event` (`_lifecycle_events`)
   once per overlay call — twice when the 1-hop interior differed from the menu —
   to derive `status` for `Object`/`Subject` keys. The whole hydrated
   Object/Subject set is now folded in ONE batched, record-truthful
   `_lifecycle_events` read at scope end (never from FalkorDB's cached — and
   possibly stale — status; the record is truth, #16385), the 1-hop on Postgres
   is a lightweight indexed walk (no overlay hydration), and the overlay is
   hydrated exactly once for the full interior.

Every assertion here reads an OUTPUT of the shipped engine (a resolved weight, a
query count, a hydrated overlay, a ranked option) — never a helper signature or
a mock call-count that would survive the defect it exists to catch.
"""
from __future__ import annotations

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


def _modulated(base, strength_factor):
    """v3.47 P14: the declared effect M is scaled by the mitigation Point's own
    confidence (m = M ** eps); the rows below carry confidence 0.5, so each
    factor enters as ``M ** 0.5`` and the factors compose log-additively."""
    return base * strength_factor ** 0.5


BASE = 4.0  # unified OPERATOR_BASE_WEIGHT (ONTOLOGY v3.47; was 1.0 pre-#16545)


class TestBatchWeightParity:
    def test_neutral_operator_is_the_unified_base_weight(self):
        proj, queries = _batch_proj(
            [["op-a", "IMPL", *_neutral_rating()]], [], [])
        assert compute_operator_weights_batch(proj, ["op-a"]) == {
            "op-a": pytest.approx(BASE)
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
        # annotator dimensions actually move it off the base.
        assert expected != pytest.approx(BASE)

    def test_nested_input_ops_count_doubles(self):
        proj, _ = _batch_proj(
            [["op-i", "IMPL", *_neutral_rating()]], [["op-i", 1]], [])
        assert compute_operator_weights_batch(proj, ["op-i"]) == {
            "op-i": pytest.approx(BASE * 2.0)
        }

    def test_live_mitigation_modulates_and_composes_log_additively(self):
        # v3.47 P14: modifiers compose log-additively — the product of each
        # M ** eps — not by pre-v3.47 "strongest governs": ×0.80 and ×2.0
        # (eps 0.5 each) compose to sqrt(0.80 * 2.0), NOT to max(2.0, 0.80).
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
            "op-m": pytest.approx(_modulated(BASE, 0.80 * 2.0))
        }

    def test_retracted_mitigations_are_excluded_by_the_query(self):
        # #9962 — a terminal (retracted) mitigation contributes NO modulation.
        # The batch path prices from the mitigation's LIVE state: the
        # mitigations query carries the SAME canonical `_live_only('m.status')`
        # predicate the single form's `_mitigation_modulators` uses, so a
        # retracted neighbour is filtered before the rows reach the arithmetic.
        # Asserted as a WEIGHT (the live mitigation alone modulates by
        # 2.0**0.5 → ~5.657 on the 4.0 base; a re-admitted retracted row
        # would multiply on top and move it to ~8.0), plus the predicate that
        # produces it — the batch arithmetic
        # reads only strength/charge/magnitude/confidence and has NO status
        # field, so the query predicate is the sole filter.
        proj, queries = _batch_proj(
            [["op-r", "IMPL", *_neutral_rating()]], [],
            [["op-r", *_mit(None, MITIGATION_CHARGE_INCREASE, "strong", 0.5)]],
        )
        assert compute_operator_weights_batch(proj, ["op-r"]) == {
            "op-r": pytest.approx(_modulated(BASE, 2.0))
        }
        assert "mitigated_by" in queries[2][0]
        assert _live_only("m.status") in queries[2][0], (
            "the batched mitigations query dropped the canonical live-only "
            "predicate")

    def test_missing_operator_is_neutral(self):
        proj, _ = _batch_proj([], [], [])
        assert compute_operator_weights_batch(proj, ["ghost"]) == {
            "ghost": pytest.approx(BASE)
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
            assert all(w == pytest.approx(BASE) for w in got.values())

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
        # msg_alpha=0.0 the dynamic multiplier is 0.5 × 0.5 = 0.25 →
        # 4.0 base × 0.25 = 1.0.
        got = compute_operator_weights_batch(proj, ["a", "b"], use_dynamic=True)
        assert got == {"a": pytest.approx(1.0), "b": pytest.approx(1.0)}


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
        # The engine's read path is `ro_query` (#16545), so the batch walks
        # (`_affected_factors` batches 1-3) and the 3 weight reads all arrive
        # here; only the weight shapes are counted as weight queries.
        ids = (params or {}).get("ids", [])
        if "coalesce(o.annotator_bias" in q:
            weight_queries.append(q)
            return _q([[oid, op_type, *rating] for oid in ids])
        if "AND p.is_operator = true" in q:
            weight_queries.append(q)
            return _q([[oid, input_op_count] for oid in ids])
        if "mitigated_by" in q:
            weight_queries.append(q)
            return _q([[oid, *m] for oid in ids for m in mitigations])
        if "RETURN DISTINCT o.id, o.op_type, o.label, o.direction" in q:
            return _q(list(op_rows))
        if "RETURN o.id, c.id, r.idx" in q:
            return _q(list(input_rows))
        return _q([])

    def query(q, params=None):
        # The single-form `compute_operator_weight` props/count reads are a
        # DIFFERENT shape (`{id:$id}`, no `IN $ids`): they answer empty here so
        # a revert to the per-operator path cannot silently return the batch
        # value (the single form's totality guard then answers the base weight).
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
    assert expected != pytest.approx(BASE)


# ── 3. `_record_scenario_overlay` folds Object/Subject from the RECORD ─────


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


def test_overlay_record_beats_resident_falkor_status(pg_sdk, monkeypatch):
    """#16472 P1 — record-truth over a resident cache.

    An over-cap restatus/supersede commits to the record and skips FalkorDB
    (#16385), so a resident Object/Subject carries a STALE cached `status`. The
    overlay must fold from the record's `journal_event` stream (ONE batched
    scan), never from FalkorDB's cache — the record is truth (#9974/#10198)."""
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    # obj-0: the record holds a supersession carrier (DERIVED_FROM_RECORD ->
    # `superseded`); FalkorDB would still cache a stale `live`.
    conn.nodes.setdefault("object", {})["obj-0"] = {
        "node_key": "obj-0", "id": "obj-0", "name": "One",
        "object_kind": "service", "superseded_by": "obj-1"}
    # subj-0: the record holds a `restatus` (EntityMutated -> archived);
    # FalkorDB would still cache a stale `live`.
    conn.nodes.setdefault("subject", {})["subj-0"] = {
        "node_key": "subj-0", "id": "subj-0", "name": "Agent",
        "subject_kind": "other"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-0", "Point", "p0", 1, None, None, None, None),
        ("IMPL", "Subject", "subj-0", "Point", "p0", 2, None, None, None, None),
    ]
    conn.lifecycle_rows = [
        {"seq": 1, "event_type": "EntityMutated", "event_kind": None,
         "object_name": None, "about_entities": None,
         "about_entities_camel": None, "label": "Object",
         "node_id": "obj-0", "restatus_status": "archived",
         "birth_status": None},
        {"seq": 2, "event_type": "EntityMutated", "event_kind": None,
         "object_name": None, "about_entities": None,
         "about_entities_camel": None, "label": "Subject",
         "node_id": "subj-0", "restatus_status": "archived",
         "birth_status": None},
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)

    # A resident FalkorDB cache would answer a STALE `live` for both keys (the
    # over-cap cache-fold denial shape of #16385). The overlay must never read
    # it — the record is truth — so the fake's `ro_query` must stay uncalled.
    stale_ro_calls: list[str] = []

    class _StaleGraph:
        def ro_query(self, q, params=None):
            stale_ro_calls.append(q)
            return _q([["obj-0", "live"], ["subj-0", "live"]])

        def query(self, q, params=None):
            return _q([])

    pg_sdk._proj = types.SimpleNamespace(g=_StaleGraph(), close=lambda: None)

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    # The record wins over a stale cached status, on BOTH axes: the carrier
    # (superseded) and the restatus stream (archived) both beat `live`.
    assert overlay["nodes"]["obj-0"]["status"] == "superseded", (
        "the Object's record superseded carrier lost to a resident cached "
        f"status: {overlay['nodes']['obj-0']}")
    assert overlay["nodes"]["subj-0"]["status"] == "archived", (
        "the Subject's record restatus lost to a resident cached status: "
        f"{overlay['nodes']['subj-0']}")
    assert stale_ro_calls == [], (
        f"the overlay consulted FalkorDB's resident cache ({stale_ro_calls}) — "
        "the record is truth; a stale cached status must never be read")
    assert conn.lifecycle_scans == 1, (
        f"expected exactly one batched lifecycle scan, "
        f"got {conn.lifecycle_scans}")

    # The ONE scan used the batch SQL with the exact params: the three name arms
    # carry the sorted names, the id arm carries the sorted ids, and the
    # `targetObjectId` arm (#16224) binds the same id set again.
    journal = [row for row in conn.executed
               if "journal_event" in " ".join(row[0].split())]
    assert len(journal) == 1, (
        f"expected 1 journal_event query, got {len(journal)}")
    sql, params = journal[0]
    flat = " ".join(sql.split())
    assert "= ANY(%s::text[])" in flat
    assert "?| %s::text[]" in flat
    assert params == (
        conn.org_id, "graph-16472",
        ["Agent", "One"], ["Agent", "One"], ["Agent", "One"],
        ["obj-0", "subj-0"], ["obj-0", "subj-0"],
    )


def test_overlay_object_and_subject_sharing_an_id_both_fold(pg_sdk,
                                                              monkeypatch):
    """#16472 P1 (review) — ids are per-label, not global (#9974), so an
    Object and a Subject can share one id. `event_fold_nodes` is keyed by
    (label, id); the second `_bind_node` must not overwrite the first, so BOTH
    fold their own label's events."""
    from tests.test_16461_batched_scenario_overlay import _FakeRecordConn

    conn = _FakeRecordConn("org-16472")
    conn.nodes.setdefault("point", {})["p0"] = {
        "node_key": "p0", "id": "p0", "content": "c", "point_kind": "claim"}
    conn.nodes.setdefault("object", {})["obj-shared"] = {
        "node_key": "obj-shared", "id": "shared", "name": "One",
        "object_kind": "service"}
    conn.nodes.setdefault("subject", {})["subj-shared"] = {
        "node_key": "subj-shared", "id": "shared", "name": "Agent",
        "subject_kind": "other"}
    conn.incident_rows = [
        ("IMPL", "Object", "obj-shared", "Point", "p0", 1, None, None, None,
         None),
        ("IMPL", "Subject", "subj-shared", "Point", "p0", 2, None, None, None,
         None),
    ]
    conn.lifecycle_rows = [
        {"seq": 1, "event_type": "EntityMutated", "event_kind": None,
         "object_name": None, "about_entities": None,
         "about_entities_camel": None, "label": "Object",
         "node_id": "shared", "restatus_status": "archived",
         "birth_status": None},
        {"seq": 2, "event_type": "EntityMutated", "event_kind": None,
         "object_name": None, "about_entities": None,
         "about_entities_camel": None, "label": "Subject",
         "node_id": "shared", "restatus_status": "archived",
         "birth_status": None},
    ]
    _arm_pg_16472(pg_sdk, monkeypatch, conn.org_id, "graph-16472", conn)

    overlay = pg_sdk._record_scenario_overlay(["p0"])
    assert overlay is not None
    assert overlay["nodes"]["obj-shared"]["status"] == "archived", (
        "the Object sharing an id with a Subject was not folded: "
        f"{overlay['nodes']['obj-shared']}")
    assert overlay["nodes"]["subj-shared"]["status"] == "archived", (
        "the Subject sharing an id with an Object was not folded: "
        f"{overlay['nodes']['subj-shared']}")


def test_lifecycle_events_batch_targets_and_ids():
    """#16472: the batch form narrows by names and ids in ONE read, dedupes its
    inputs, and returns ``()`` without touching the cursor when both axes are
    empty."""
    from tortoise.cache_projection import _lifecycle_events

    class _Cur:
        def __init__(self, rows=()):
            self.rows = list(rows)
            self.calls: list[tuple[str, tuple]] = []

        def execute(self, sql, params=()):
            self.calls.append((sql, params))

        def fetchall(self):
            return list(self.rows)

    rows = [
        {"seq": 1, "event_type": "EntityMutated", "event_kind": None,
         "object_name": None, "about_entities": None,
         "about_entities_camel": None, "label": "Object",
         "node_id": "obj-0", "restatus_status": "archived",
         "birth_status": None},
    ]
    cur = _Cur(rows)
    got = _lifecycle_events(
        cur, org_id="o", graph_id="g",
        targets=["One", "One", "", None], target_ids=["obj-0", "obj-0", None],
    )
    assert [e.restatus_status for e in got] == ["archived"]
    assert [e.target_id for e in got] == ["obj-0"]
    (sql, params), = cur.calls
    flat = " ".join(sql.split())
    assert "= ANY(%s::text[])" in flat
    assert "?| %s::text[]" in flat
    # #16224: the fifth arm binds the same id set for the `targetObjectId`
    # coordinate, so the batch carries a second `ids` parameter.
    assert params == ("o", "g", ["One"], ["One"], ["One"],
                      ["obj-0"], ["obj-0"])

    # Both axes empty (nothing but non-strings) -> zero reads.
    empty = _Cur()
    assert _lifecycle_events(
        empty, org_id="o", graph_id="g",
        targets=["", None], target_ids=[None, 3]) == ()
    assert empty.calls == []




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
