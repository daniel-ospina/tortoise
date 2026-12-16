"""#16506 — rank a decision's DRAFT mutual-exclusion options via a read-only
scenario NAND projection.

`choice_sets._priceable()` deliberately prices NO persisted pairs for `draft`
members (§6.3), so `tortoise_rank_options` over a decision whose option set is
`mutuallyExclusive` used to compare its candidates with zero competition. The
fix projects synthetic 2-input NAND factors into the scenario overlay only:
nothing is persisted, and pairs already carrying a live NAND operator are not
double-counted.

Runnable:
  uv run python tools/test_lane.py run -- tests/test_16506_rank_draft_choice_sets.py -q
"""
from __future__ import annotations

import json
import types

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture()
def sdk_pair(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "rank_draft.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        yield sdk, events / "events.jsonl"
    finally:
        sdk.close()


def _decision_with_options(sdk, labels, *, status="draft",
                           evidence_for_first=None):
    """Create a decision Event with WorkItem options + a mutuallyExclusive set.

    Returns ``(decision_id, option_ids, set_id)``.
    """
    event = sdk._create_event(f"decision {labels}", eventKind="decision",
                              startedAt="2026-12-16T00:00:00Z",
                              status="live")
    decision_id = event.get("eventId") or event["id"]
    option_ids = []
    for label in labels:
        obj = sdk._create_object(label, objectKind="WorkItem",
                                 status=status)
        oid = obj.get("id") or obj["node"]["id"]
        option_ids.append(oid)
        sdk._create_edge("consideredIn", oid, decision_id)
    created = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source=decision_id, members=option_ids,
    )
    assert created["ok"], created
    if evidence_for_first:
        ev = sdk._create_point("statement", evidence_for_first)["id"]
        sdk._set_point_baseline(ev, 9.0, 1.0)
        sdk._create_operator("IMPL", ev, [option_ids[0]], direction="->")
    return decision_id, option_ids, created["set_id"]


def _option_scores(ranked):
    return {r["option_id"]: r["confidence"] for r in ranked["options"]}


def _persisted_nand_operators(sdk):
    return sdk._get_proj().g.ro_query(
        "MATCH (o:Point) WHERE o.is_operator = true "
        "AND o.op_type = 'NAND' RETURN o.id"
    ).result_set


def _graph_count_snapshot(sdk):
    g = sdk._get_proj().g
    nodes = g.ro_query(
        "MATCH (n) WHERE n:Point OR n:Subject OR n:Object OR n:Event "
        "RETURN count(n)").result_set[0][0]
    edges = g.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
    return nodes, edges


def test_draft_decision_options_compete_via_projected_nand(sdk_pair):
    """(a) A 4-option draft set competes; a 1-option decision does not."""
    sdk, _events = sdk_pair
    solo_id, solo_opts, _ = _decision_with_options(sdk, ["solo"])
    ranked_solo = sdk._rank_options(solo_id)
    assert {r["option_id"] for r in ranked_solo["options"]} == set(solo_opts)
    solo_score = _option_scores(ranked_solo)[solo_opts[0]]
    assert solo_score == pytest.approx(0.5)

    # Four draft options, only the first carries positive evidence. Mutual
    # exclusion via projected NAND factors must pull the unevidenced
    # candidates below their unconstrained 0.5 prior.
    four_id, four_opts, _ = _decision_with_options(
        sdk, ["a", "b", "c", "d"], evidence_for_first="evidence for a")
    ranked_four = sdk._rank_options(four_id)
    assert {r["option_id"] for r in ranked_four["options"]} == set(four_opts)
    scores = _option_scores(ranked_four)
    assert scores[four_opts[0]] > scores[four_opts[1]]
    assert scores[four_opts[1]] < 0.5
    assert any(score != solo_score for score in scores.values()), (
        f"projected NAND factors did not move any score off the solo value: "
        f"{scores} vs solo {solo_score}")
    # The 4-member set projects C(4,2)=6 synthetic member pairs.
    assert ranked_four["basis"]["factors"] >= 6


def test_promoted_pairs_are_not_double_counted(sdk_pair, monkeypatch):
    """(b) Live promoted options already have persisted NAND operators."""
    sdk, _events = sdk_pair
    decision_id, option_ids, _set_id = _decision_with_options(
        sdk, ["live a", "live b"], status="live")
    persisted = _persisted_nand_operators(sdk)
    # 2 source↔member + C(2,2)=1 member↔member = 3 persisted couplings.
    assert len(persisted) == 3, persisted
    ranked = sdk._rank_options(decision_id)
    assert {r["option_id"] for r in ranked["options"]} == set(option_ids)
    assert ranked["basis"]["factors"] == 3, (
        "a promoted pair was double-counted by the synthetic projection: "
        f"factors={ranked['basis']['factors']}, persisted operators={len(persisted)}")
    overlay, projected = sdk._project_choice_set_nand_overlay(
        sdk._get_proj(), {decision_id}, option_ids, None)
    assert projected == 0 and overlay is None
    # The JSONL/record overlay arm sees the same persisted NAND operators and
    # must not add a synthetic duplicate either.
    monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
    ranked_overlay = sdk._rank_options(decision_id)
    assert ranked_overlay["basis"]["factors"] == 3, (
        "the overlay arm double-counted a promoted pair: "
        f"factors={ranked_overlay['basis']['factors']}")


def test_jsonl_overlay_arm_projects_nand(sdk_pair, monkeypatch):
    """The read-only JSONL truth-store arm projects the same competition."""
    sdk, _events = sdk_pair
    decision_id, option_ids, _ = _decision_with_options(
        sdk, ["a", "b", "c", "d"], evidence_for_first="evidence for a")
    monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
    ranked = sdk._rank_options(decision_id)
    assert ranked["decision_id"] == decision_id
    scores = _option_scores(ranked)
    assert scores[option_ids[0]] > scores[option_ids[1]]
    assert scores[option_ids[1]] < 0.5
    assert ranked["basis"]["factors"] >= 7
    assert _persisted_nand_operators(sdk) == []


def test_postgres_record_overlay_projects_nand_on_one_connection(
        sdk_pair, monkeypatch):
    """The hosted Postgres record overlay gets the synthetic factors too."""
    from tortoise import record_serve, record_writer

    sdk, _events = sdk_pair
    decision_id, option_ids, set_id = _decision_with_options(
        sdk, ["a", "b", "c", "d"], evidence_for_first="evidence for a")
    org_id, graph_id = "org-16506", "graph-16506"
    choice_rows = [
        (1, "ev-set", "SetCreated", {
            "setId": set_id, "source": decision_id,
            "word": "mutuallyExclusive", "charge": "NAND"}),
    ] + [
        (2 + i, f"ev-m{i}", "MemberAdded", {
            "setId": set_id, "member": oid, "operator_ids": []})
        for i, oid in enumerate(option_ids)
    ]
    executed: list[tuple[str, tuple | None]] = []

    class _Cur:
        def __init__(self):
            self._rows = []
            self._one = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))
            norm = " ".join(sql.split())
            if "set_config" in norm or "pg_roles" in norm:
                self._one = (org_id, False)
            elif "FROM public.graph_event" in norm:
                self._rows = list(choice_rows)
                self._one = None
            elif "FROM public.event" in norm:
                self._one = (decision_id, "decision",
                             "2026-12-16T00:00:00Z")
            elif "FROM public.relation" in norm:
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

    class _Conn:
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _Cur()

        def close(self):
            self.closed = True

    opened: list[_Conn] = []

    def _open_pg():
        conn = _Conn()
        opened.append(conn)
        return conn

    def _read_nodes_batch(conn, *, org_id, graph_id, label, keys,
                          cur=None, lifecycle_events=None):
        if label != "Object":
            return {}
        return {
            key: {
                "id": key, "name": key, "status": "draft",
                "objectKind": "WorkItem",
            }
            for key in keys if key in option_ids
        }

    monkeypatch.setattr(sdk, "_record_tenant", (org_id, graph_id))
    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda: "postgresql://fake")
    monkeypatch.setattr(record_serve, "open_record", _open_pg)
    monkeypatch.setattr(record_serve, "read_nodes_batch", _read_nodes_batch)
    from tortoise import event_record
    coverage_calls: list[tuple[str, str] | None] = []

    def _fake_coverage(proj=None, *, tenant=None, graph=None):
        coverage_calls.append(tenant)
        return types.SimpleNamespace(verified=True, verdict="covered")

    monkeypatch.setattr(event_record, "require_record_coverage", _fake_coverage)
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_read")
    ranked = sdk._rank_options(decision_id)
    assert len(opened) == 1, (
        f"_rank_options opened {len(opened)} record connections, expected 1")
    assert all(c.closed for c in opened)
    scores = _option_scores(ranked)
    assert scores[option_ids[0]] > scores[option_ids[1]]
    assert scores[option_ids[1]] < 0.5
    assert ranked["basis"]["factors"] >= 7
    assert _persisted_nand_operators(sdk) == []
    assert coverage_calls == [(org_id, graph_id)], (
        "the record-read path bypassed the record coverage gate")
    assert any("public.graph_event" in sql for sql, _p in executed)


def test_rank_writes_nothing_and_draft_prices_zero_operators(sdk_pair):
    """(c) Draft members persist zero NAND operators; ranking writes nothing."""
    sdk, events_path = sdk_pair
    decision_id, option_ids, _set_id = _decision_with_options(
        sdk, ["draft a", "draft b", "draft c"])
    assert _persisted_nand_operators(sdk) == [], (
        "a draft-only choice set must price ZERO persisted NAND operators")
    records_before = [
        json.loads(line)
        for line in events_path.read_text().splitlines() if line.strip()
    ]
    assert not any(r.get("type") == "OperatorAdded" for r in records_before), (
        "choice_set write emitted an OperatorAdded record for draft members")

    graph_before = _graph_count_snapshot(sdk)
    ranked = sdk._rank_options(decision_id)
    assert {r["option_id"] for r in ranked["options"]} == set(option_ids)
    assert _graph_count_snapshot(sdk) == graph_before, (
        "tortoise_rank_options persisted synthetic NAND nodes/edges")
    assert _persisted_nand_operators(sdk) == []
    records_after = [
        json.loads(line)
        for line in events_path.read_text().splitlines() if line.strip()
    ]
    assert len(records_after) == len(records_before), (
        "tortoise_rank_options appended a record")
    # Repeating the call returns the same numbers and still writes nothing.
    again = sdk._rank_options(decision_id)
    assert _option_scores(again) == pytest.approx(_option_scores(ranked))
    assert _graph_count_snapshot(sdk) == graph_before
