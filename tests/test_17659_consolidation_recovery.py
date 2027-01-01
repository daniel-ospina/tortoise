"""#17659 — verify effects and their receipts across an embedded DB restart."""
from __future__ import annotations

import json
import os
from contextlib import closing

import pytest

from tortoise import memory_consolidation as worker
from tortoise.sdk import TortoiseSDK


def _open(tmp_path, *, journal=True):
    return closing(TortoiseSDK(
        str(tmp_path / "recovery.db"), namespace="worker17659",
        event_log_path=str(tmp_path / "events.jsonl") if journal else None,
    ))


def _claims(sdk, *, duplicate=False, other=False):
    ids = []
    for url, kind, seconds in [
        ("https://github.test/1", "github_issue", 10),
        ("https://meeting.test/2", "meeting_transcript", 30),
    ]:
        sdk.register_source(url, kind)
        text = f"Pine API timeout is {seconds} seconds."
        if duplicate or other:
            text = f"Kestrel queue depth limit is {100 if duplicate else seconds} messages per minute."
        ids.append(sdk.create_entity(
            "point", text, pointKind="statement", confidence=0.5, extractedFrom=url,
            props={"dedup": False},
        )["node"]["id"])
    return ids


def _seed(sdk, kind):
    if kind == "refutes":
        return _claims(sdk)
    product = sdk.create_entity(
        "object", "Acme Billing Cloud",
        objectKind="product-strategy:product" if kind == "addresses" else "product",
    )["node"]["id"]
    if kind == "addresses":
        goal = sdk.create_entity("object", "Acme Billing Delays", objectKind="core:goal")["node"]["id"]
        return product, goal
    if kind == "serves":
        market = sdk.create_entity("object", "Acme Billing Teams")["node"]["id"]
        # Mirror #17699 (test_15903_memory_consolidation.py): seed historical
        # stored kind directly because the create door now rejects 'segment'.
        sdk._get_proj().g.query(
            "MATCH (m:Object {id:$market}) SET m.objectKind = 'segment'",
            params={"market": market},
        )
        return product, market
    claim = sdk.create_entity(
        "point", "Acme Billing Cloud automates billing.", pointKind="statement",
        status="live", confidence=0.82,
    )["node"]["id"]
    return claim, product


def _queue(sdk, kind, a, b, item_id="approval"):
    action, payload = {
        "aboutObject": ("link_claim", {"claim_id": a, "target_id": b}),
        "addresses": ("spine_bridge", {"from_id": a, "to_id": b, "predicate": kind}),
        "serves": ("spine_bridge", {"from_id": a, "to_id": b, "predicate": kind}),
        "refutes": (worker.RECONCILIATION_CLARIFY_KIND, {"claim_a_id": a, "claim_b_id": b}),
    }[kind]
    worker._upsert_clarify_item(
        sdk._get_proj(), item_id=item_id, kind=action, summary="link",
        confidence=0.9, impact=0.9, voi_score=0.1, entity_ids=[a, b], source_ids=[],
        payload=payload, pattern_key=action, now_iso="2026-12-28T00:00:00+00:00",
    )


def _citations(sdk):
    return sorted(row[0] for row in sdk._get_proj().g.ro_query(
        "MATCH (n)-[:references]->(s:Source {url:$url}) RETURN n.id",
        params={"url": worker.CONSOLIDATION_AGENT_SOURCE_URL},
    ).result_set)


def _effect(sdk, kind, a, b):
    g = sdk._get_proj().g
    if kind == "aboutObject":
        rows = g.ro_query(
            "MATCH (p:Point {id:$a})-[:aboutObject]->(o:Object {id:$b}) RETURN p.id",
            params={"a": a, "b": b},
        ).result_set
        assert rows == [[a]]
        return [a]
    if kind == "addresses":
        assert g.ro_query(
            "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) RETURN r.label",
            params={"a": a, "b": b},
        ).result_set == [["addresses"]]
        return [a]
    rel = "NAND" if kind == "refutes" else "IMPL"
    assert g.ro_query("MATCH (op:Point {is_operator:true}) RETURN count(op)").result_set == [[1]]
    rows = g.ro_query(
        f"MATCH (op:Point)-[e:{rel}]->(n) RETURN op.id, n.id, e.idx",
    ).result_set
    assert sorted(row[1] for row in rows) == sorted([a, b])
    assert rows[0][0] == rows[1][0]
    reverse = g.ro_query("MATCH (n)-[r:INPUT]->(op:Point) RETURN op.id, n.id, r.idx").result_set
    assert sorted(reverse) == sorted(rows)
    assert sorted(row[2] for row in rows) == [0, 1]
    if kind == "serves":
        assert sorted((idx, nid) for _, nid, idx in rows) == [(0, a), (1, b)]
    return sorted([a, b, rows[0][0]]) if kind == "refutes" else [a]


@pytest.mark.parametrize("approve", [False, True], ids=["cycle", "approval"])
@pytest.mark.parametrize(("kind", "after"), [
    ("aboutObject", 0), ("serves", 0), ("addresses", 0), ("refutes", 0), ("refutes", 1), ("refutes", 2),
])
def test_citation_retry_after_reopen(tmp_path, monkeypatch, kind, after, approve):
    def run(sdk):
        if approve:
            return worker.batch_accept_clarify_items(sdk, item_ids=["approval"])
        return worker.run_consolidation_cycle(sdk)

    cite = worker._cite_agent_source

    def interrupt(sdk, *args, **kwargs):
        if len(_citations(sdk)) == after:
            raise RuntimeError("citation failed")
        cite(sdk, *args, **kwargs)

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        if approve:
            _queue(sdk, kind, a, b)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", interrupt)
            first = run(sdk)
        expected = _effect(sdk, kind, a, b)
        operators = sdk._get_proj().g.ro_query("MATCH (op:Point {is_operator:true}) RETURN op.id").result_set
        assert len(_citations(sdk)) == after
    with _open(tmp_path) as sdk:
        assert _effect(sdk, kind, a, b) == expected
        worker.run_consolidation_cycle(sdk, dry_run=True)
        assert len(_citations(sdk)) == after
        if approve:
            def deny(item):
                raise PermissionError

            with pytest.raises(PermissionError):
                worker.batch_accept_clarify_items(sdk, authorize=deny)
            assert len(_citations(sdk)) == after
            assert worker.list_clarify_queue(sdk)["count"] == 1
        retry = run(sdk)
        assert _citations(sdk) == expected
        run(sdk)
        assert _effect(sdk, kind, a, b) == expected
        assert _citations(sdk) == expected
        assert sdk._get_proj().g.ro_query(
            "MATCH (op:Point {is_operator:true}) RETURN op.id"
        ).result_set == operators
        assert retry["status"] == "complete"
        assert retry["proposals_written"] == 0
        assert first["status"] == "incomplete"
        assert first["proposals_written"] == 1
        assert first["proposals_cited"] == 0
        receipt = first["receipts"][0]
        assert receipt["committed"] and receipt["citations_completed"] == after
        assert receipt["write_error"]
        if approve:
            assert first["skipped_ids"] == retry["accepted_ids"] == ["approval"]
        elif kind == "refutes":
            assert first["nands_written"] == 1
            assert first["reconciliation"]["assessments"][0]["write_error"]


@pytest.mark.parametrize("failure", ["raise", "empty", "refusal", "structural"])
def test_refusal_spends_budget_but_writes_nothing(tmp_path, monkeypatch, failure):
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        if failure == "raise":
            raise RuntimeError("refused")
        return {} if failure == "empty" else {"created": False}

    with _open(tmp_path) as sdk:
        structural = failure == "structural"
        a, b = _seed(sdk, "aboutObject" if structural else "refutes")
        if not structural:
            _claims(sdk, other=True)
        budget = worker.ConsolidationBudget(max_proposals=1)
        assert worker.run_consolidation_cycle(sdk, dry_run=True, budget=budget)["proposals_written"] == 1
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "link_entities", refuse)
            first = worker.run_consolidation_cycle(sdk, budget=budget)
        assert not _citations(sdk)
        assert len(calls) == 1
        assert first["proposals"] == []
        assert first["proposals_written"] == first["nands_written"] == 0
        assert first["proposal_write_failures"] == 1
        assert first["status"] == "incomplete" and first["receipts"][0]["write_error"]
        if not structural:
            assert first["budget_capped"] and first["reconciliation"]["nand_write_failures"] == 1
            assert not sdk._get_proj().g.ro_query("MATCH (op)-[:NAND]->() RETURN op").result_set
        retry = worker.run_consolidation_cycle(sdk)
        if not structural:
            _, a, b = calls[0]
            rows = sdk._get_proj().g.ro_query(
                "MATCH (op:Point)-[:NAND]->(:Point {id:$a}), (op)-[:NAND]->(:Point {id:$b}) "
                "RETURN op.id", params={"a": a, "b": b},
            ).result_set
            assert len(rows) == 1 and {a, b, rows[0][0]} <= set(_citations(sdk))
            count = sdk._get_proj().g.ro_query(
                "MATCH (op:Point)-[:NAND]->() RETURN count(DISTINCT op)"
            ).result_set[0][0]
            assert retry["nands_written"] == retry["proposals_written"] == count
        else:
            assert retry["proposals_written"] == 1
            assert _citations(sdk) == _effect(sdk, "aboutObject", a, b)


@pytest.mark.parametrize("kind", ["aboutObject", "serves", "addresses", "refutes"])
def test_existing_human_link_is_never_claimed(tmp_path, kind):
    with _open(tmp_path, journal=False) as sdk:
        a, b = _seed(sdk, kind)
        _queue(sdk, kind, a, b)
        sdk.link_entities(kind, a, b)
        expected = _effect(sdk, kind, a, b)
        result = worker.batch_accept_clarify_items(sdk)
        assert not _citations(sdk)
        assert result["proposals_written"] == 0
    with _open(tmp_path, journal=False) as sdk:
        worker.run_consolidation_cycle(sdk)
        assert _effect(sdk, kind, a, b) == expected
        assert not _citations(sdk)


def test_interrupted_fold_reports_evidence_before_marker(tmp_path, monkeypatch):
    def interrupt(*args, **kwargs):
        raise RuntimeError("marker unavailable")

    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_update_point", interrupt)
            first = worker.run_consolidation_cycle(sdk)
        fold, = first["reconciliation"]["folds"]
        assert len(worker._point_source_urls(sdk._get_proj(), fold["survivor_id"])) == 2
    with _open(tmp_path) as sdk:
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["duplicates_folded"] == 1
        assert worker._point_source_urls(sdk._get_proj(), fold["survivor_id"]) == [
            "https://github.test/1", "https://meeting.test/2",
        ]
        assert sdk._get_point(fold["folded_id"])["dedup_target_id"] == fold["survivor_id"]
        assert worker.run_retrospective_reconciliation(sdk)["duplicates_folded"] == 0
        assert first["duplicates_folded"] == 0 and first["proposals_written"] == 1
        assert len(fold["sources_attached"]) == 1
        assert first["status"] == first["reconciliation"]["status"] == "incomplete"


@pytest.mark.parametrize("edges", [-1, 0, 1])
def test_recover_original_operator_mid_write(tmp_path, monkeypatch, edges):
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        write = sdk._graph_write_with_retry
        emit = sdk._emit_event
        ids = []

        def record(event, *args, **kwargs):
            if event == "OperatorAdded":
                ids.append(kwargs["point"]["id"])
            return emit(event, *args, **kwargs)

        def interrupt(fn, *, what, **kwargs):
            if ids and what.startswith("create_operator"):
                rows = sdk._get_proj().g.ro_query(
                    "MATCH (op:Point {id:$id}) OPTIONAL MATCH (op)-[r:NAND]->() RETURN op.id, count(r)",
                    params={"id": ids[0]},
                ).result_set
                if (rows[0][1] if rows else -1) == edges:
                    raise RuntimeError("interrupted operator projection")
            return write(fn, what=what, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_emit_event", record)
            patch.setattr(sdk, "_graph_write_with_retry", interrupt)
            first = worker.run_retrospective_reconciliation(sdk)
        assert len(ids) == 1 and first["assessments"][0]["write_error"]
    with _open(tmp_path) as sdk:
        worker.run_retrospective_reconciliation(sdk)
        assert _effect(sdk, "refutes", a, b) == sorted([a, b, *ids])
        assert _citations(sdk) == sorted([a, b, *ids])
        assert first["status"] == "incomplete" and first["nands_written"] == 1


def test_approval_status_retry_does_not_repeat_nand(tmp_path, monkeypatch):
    query = worker._graph_query

    def interrupt(g, cypher, params=None):
        if "c.status = 'accepted'" in cypher:
            raise RuntimeError("status update failed")
        return query(g, cypher, params)

    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_graph_query", interrupt)
            first = worker.batch_accept_clarify_items(sdk)
        expected = _effect(sdk, "refutes", a, b)
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert _effect(sdk, "refutes", a, b) == _citations(sdk) == expected
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
        assert retry["accepted_ids"] == ["approval"]


@pytest.mark.parametrize("deferred", [False, True])
def test_only_committed_operators_can_resume(tmp_path, monkeypatch, deferred):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope

    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        worker.ensure_consolidation_source(sdk)
        emit = sdk._emit_event
        ids = []

        def record(event, *args, **kwargs):
            if event == "OperatorAdded":
                ids.append(kwargs["point"]["id"])
                if not deferred:
                    return False
            return emit(event, *args, **kwargs)

        with monkeypatch.context() as patch:
            if deferred:
                patch.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial if ids else None)
            patch.setattr(sdk, "_emit_event", record)
            first = worker.run_retrospective_reconciliation(sdk)
            if deferred:
                with cache_fold_denial_scope(denial):
                    worker.run_retrospective_reconciliation(sdk)
        assert len(ids) == 1
        assert not _citations(sdk)
        assert not sdk._get_proj().g.ro_query("MATCH (op:Point {is_operator:true}) RETURN op").result_set
    with _open(tmp_path) as sdk:
        worker.run_retrospective_reconciliation(sdk)
        expected = _effect(sdk, "refutes", a, b)
        assert (ids[0] in expected) == deferred
        assert _citations(sdk) == expected
        assert first["status"] == "incomplete" and first["nands_written"] == int(deferred)


@pytest.mark.parametrize("kind", ["aboutObject", "serves", "addresses", "refutes"])
def test_exception_after_link_commit(tmp_path, monkeypatch, kind):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        write = sdk.link_entities

        def interrupt(*args, **kwargs):
            write(*args, **kwargs)
            raise RuntimeError("lost link response")

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "link_entities", interrupt)
            first = worker.run_consolidation_cycle(sdk)
        assert first["proposals_written"] == 1 and first["status"] == "incomplete"
        expected = _effect(sdk, kind, a, b)
    with _open(tmp_path) as sdk:
        retry = worker.run_consolidation_cycle(sdk)
        assert _effect(sdk, kind, a, b) == _citations(sdk) == expected
        assert retry["proposals_written"] == 0 and retry["proposals_cited"] == 1


def test_merge_approval_lost_response(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        for name in ("Acme Billing Cloud", "Acme Billing Cloud Platform"):
            sdk.create_entity("object", name, objectKind="product")
        item, = worker.run_consolidation_cycle(sdk)["clarify_items"]
        approve = sdk._approve_merge

        def interrupt(*args, **kwargs):
            approve(*args, **kwargs)
            raise RuntimeError("lost merge response")

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_approve_merge", interrupt)
            first = worker.batch_accept_clarify_items(sdk, item_ids=[item["id"]])
        assert first["skipped_ids"] == [item["id"]]
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk, item_ids=[item["id"]])
        assert retry["accepted_ids"] == [item["id"]] and retry["proposals_written"] == 0
        assert retry["results"][0]["result"]["already_reviewed"]


def test_interrupted_fold_after_marker(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        update = sdk._update_point

        def interrupt(*args, **kwargs):
            update(*args, **kwargs)
            raise RuntimeError("lost marker response")

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_update_point", interrupt)
            first = worker.run_consolidation_cycle(sdk)
        assert first["status"] == "incomplete"
        assert first["duplicates_folded"] == first["proposals_written"] == 1
    with _open(tmp_path) as sdk:
        assert worker.run_consolidation_cycle(sdk)["duplicates_folded"] == 0


def test_citation_recovery_independent_of_pair_scan(tmp_path, monkeypatch):
    budget = worker.ConsolidationBudget(max_reconciliation_pairs=0)
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            first = worker.run_consolidation_cycle(sdk, budget=budget)
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
    with _open(tmp_path) as sdk:
        retry = worker.run_consolidation_cycle(sdk, budget=budget)
        assert _effect(sdk, "aboutObject", a, b) == _citations(sdk)
        assert retry["proposals_cited"] == 1 and retry["proposals_written"] == 0


def test_merge_approval_rejects_a_different_survivor(tmp_path):
    with _open(tmp_path) as sdk:
        for name in ("Acme Billing Cloud", "Acme Billing Cloud Platform"):
            sdk.create_entity("object", name, objectKind="product")
        item, = worker.run_consolidation_cycle(sdk)["clarify_items"]
        other = sdk.create_entity("object", "Acme Payments", objectKind="product")["node"]["id"]
        candidate = item["payload"]["candidate_id"]
        assert sdk._approve_merge(candidate, target_id=other)["survived_id"] == other
        result = worker.batch_accept_clarify_items(sdk, item_ids=[item["id"]])
        assert result["accepted_ids"] == [] and result["skipped_ids"] == [item["id"]]
        assert result["status"] == "incomplete" and result["proposals_written"] == 0
        assert not result["receipts"][0]["committed"]


@pytest.mark.parametrize("mode", ["after_event", "deferred", "structural_denial"])
def test_record_first_bridge(tmp_path, monkeypatch, mode):
    from tortoise.allowance_gate import CacheFoldDenial

    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
    kind = "aboutObject" if mode == "structural_denial" else "addresses"

    def events(sdk):
        return [e for raw in sdk._iter_journal_lines()
                if (e := json.loads(raw)).get("type") == "DirectEdgeCreated"
                and e.get("src") == a and e.get("tgt") == b]

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        worker.ensure_consolidation_source(sdk)
        emit = sdk._emit_event

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == "DirectEdgeCreated" and result:
                raise RuntimeError("interrupted after event")
            return result

        with monkeypatch.context() as patch:
            if mode == "after_event":
                patch.setattr(sdk, "_emit_event", interrupt)
            else:
                patch.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial)
            first = worker.run_consolidation_cycle(sdk, budget=worker.ConsolidationBudget(max_proposals=1))
        assert first["status"] == "incomplete" and not _citations(sdk)
        assert first["proposals_written"] == len(events(sdk)) == int(kind == "addresses")
    with _open(tmp_path) as sdk:
        retry = worker.run_consolidation_cycle(sdk)
        assert retry["status"] == "complete"
        assert retry["proposals_written"] == int(kind == "aboutObject")
        assert _effect(sdk, kind, a, b) == _citations(sdk)
        assert len(events(sdk)) == 1


@pytest.mark.parametrize("kind", ["aboutObject", "refutes", "serves", "addresses"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_unprojected_human_link_is_not_a_worker_write(tmp_path, monkeypatch, kind, interrupted):
    from tortoise.allowance_gate import CacheFoldDenial

    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")

    def records(sdk):
        return [e for raw in sdk._iter_journal_lines()
                if (e := json.loads(raw)).get("type") in ("DirectEdgeCreated", "OperatorAdded")]

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        emit = sdk._emit_event

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event in ("DirectEdgeCreated", "OperatorAdded") and result:
                raise RuntimeError("interrupted before skip flag")
            return result

        with monkeypatch.context() as patch:
            patch.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial)
            if interrupted:
                patch.setattr(sdk, "_emit_event", interrupt)
                with pytest.raises(RuntimeError, match="interrupted before skip flag"):
                    sdk.link_entities(kind, a, b)
            else:
                sdk.link_entities(kind, a, b)
        human, = records(sdk)
    with _open(tmp_path) as sdk:
        result = worker.run_consolidation_cycle(sdk)
        assert result["proposals_written"] == 0 and not _citations(sdk)
        assert records(sdk) == [human]


@pytest.mark.parametrize("event_type", ["PointAdded", "PointRevised"])
def test_fold_response_lost_before_projection(tmp_path, monkeypatch, event_type):
    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        emit = sdk._emit_event
        committed = []

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == event_type and result:
                committed.append(event)
                raise RuntimeError("lost fold response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_emit_event", interrupt)
            first = worker.run_retrospective_reconciliation(sdk)
        assert committed == [event_type]
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
        assert len(first["folds"][0]["sources_attached"]) == 1
        assert first["duplicates_folded"] == int(event_type == "PointRevised")
    with _open(tmp_path) as sdk:
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["status"] == "complete"
        assert retry["duplicates_folded"] == retry["proposals_written"] == int(event_type == "PointAdded")
        assert len(_events(sdk, "PointRevised")) == 1
        assert len(_events(sdk, "PointAdded")) == 3
        fold, = first["folds"]
        assert sdk._get_point(fold["folded_id"])["dedup_target_id"] == fold["survivor_id"]
        assert len(worker._point_source_urls(sdk._get_proj(), fold["survivor_id"])) == 2


@pytest.mark.parametrize("event_type", ["PointAdded", "PointRevised"])
def test_fold_recovery_resolves_variant_source_refs(tmp_path, monkeypatch, event_type):
    def seed(sdk):
        for url, variant, kind in [
            ("https://github.test/1", "https://github.test/1?utm_source=x", "github_issue"),
            ("https://meeting.test/2", "https://meeting.test/2?utm_medium=y", "meeting_transcript"),
        ]:
            sdk.register_source(url, kind)
            sdk.create_entity(
                "point", "Kestrel queue depth limit is 100 messages per minute.",
                pointKind="statement", confidence=0.5, extractedFrom=variant,
                props={"dedup": False},
            )

    with _open(tmp_path) as sdk:
        seed(sdk)
        emit = sdk._emit_event
        committed = []

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == event_type and result:
                committed.append(event)
                raise RuntimeError("lost fold response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_emit_event", interrupt)
            first = worker.run_retrospective_reconciliation(sdk)
        assert committed == [event_type]
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
        assert first["duplicates_folded"] == int(event_type == "PointRevised")
    with _open(tmp_path) as sdk:
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["status"] == "complete"
        assert retry["duplicates_folded"] == retry["proposals_written"] == int(
            event_type == "PointAdded")
        assert len(_events(sdk, "PointAdded")) == 3
        assert len(_events(sdk, "PointRevised")) == 1


def test_sibling_targets_are_not_a_bridge(tmp_path):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "serves")
        source = sdk.create_entity("object", "Supplier", objectKind="product")["node"]["id"]
        sdk._create_operator("IMPL", source, [a, b], direction="->")
        assert not worker._operator_object_bridges(sdk._get_proj(), {a, b})
        _queue(sdk, "serves", a, b)
        result = worker.batch_accept_clarify_items(sdk)
        assert result["accepted_ids"] == ["approval"]
        assert len(worker._operator_object_bridges(sdk._get_proj(), {a, b})) == 1
        assert _citations(sdk) == [a]


def test_recover_before_agent_source_is_projected(tmp_path, monkeypatch):
    from tortoise.allowance_gate import CacheFoldDenial

    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        with monkeypatch.context() as patch:
            patch.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial)
            first = worker.run_retrospective_reconciliation(sdk)
        assert first["nands_written"] == 1 and first["status"] == "incomplete"
        assert not _citations(sdk)
    with _open(tmp_path) as sdk:
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["status"] == "complete" and retry["proposals_written"] == 0
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)
        assert sdk._get_proj().g.ro_query(
            "MATCH (s:Source {url:$url}) RETURN s.id", params={"url": worker.CONSOLIDATION_AGENT_SOURCE_URL},
        ).result_set == [[first["agent_source_id"]]]


def _events(sdk, kind):
    return [e for line in sdk._iter_journal_lines() if (e := json.loads(line))["type"] == kind]


def _interrupt_approval(sdk, monkeypatch, kind):
    a, b = _seed(sdk, kind)
    _queue(sdk, kind, a, b)

    def interrupt(*args, **kwargs):
        raise RuntimeError("missing citation")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_cite_agent_source", interrupt)
        assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
    assert not _citations(sdk)
    return a, b


@pytest.mark.parametrize("kind,event", [("refutes", "OperatorAdded"), ("aboutObject", "DirectEdgeCreated")])
def test_journal_refusal(tmp_path, monkeypatch, kind, event):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        if kind == "aboutObject":
            sdk.link_entities(kind, a, b)
            assert sdk._delete_structural_edge(a, b, kind, src_label="Point", tgt_label="Object")
        previous = len(_events(sdk, event))
        _queue(sdk, kind, a, b)
        log = sdk._get_event_log()
        append = log.append
        rejected = []

        def refuse(entry):
            if entry["type"] == event:
                rejected.append(entry)
                raise OSError("journal unavailable")
            return append(entry)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", refuse)
            first = worker.batch_accept_clarify_items(sdk)
        assert rejected and len(_events(sdk, event)) == previous
        assert first["status"] == "incomplete" and not _citations(sdk)
        assert not first["receipts"][0]["committed"] and first["proposals_written"] == 0
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["accepted_ids"] == ["approval"]
        created, = _events(sdk, event)[previous:]
        if kind == "refutes":
            assert created["point"]["id"] != rejected[0]["point"]["id"]
        assert _citations(sdk) == _effect(sdk, kind, a, b)


@pytest.mark.parametrize("kind,replaced", [("refutes", False), ("aboutObject", False), ("aboutObject", True)])
def test_removed_effect(tmp_path, monkeypatch, kind, replaced):
    with _open(tmp_path) as sdk:
        a, b = _interrupt_approval(sdk, monkeypatch, kind)
        if kind == "refutes":
            oid, = set(_effect(sdk, kind, a, b)) - {a, b}
            assert sdk.delete_knowledge(oid)
        else:
            assert sdk._delete_structural_edge(a, b, kind, src_label="Point", tgt_label="Object")
            if replaced:
                sdk.link_entities(kind, a, b)
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["skipped_ids"] == ["approval"] and not _citations(sdk)
        assert not retry["receipts"][0]["committed"]
        assert not worker.batch_accept_clarify_items(sdk)["accepted_ids"]
        if kind == "refutes":
            assert not sdk._get_proj().g.ro_query("MATCH (n:Point {is_operator:true}) RETURN n.id").result_set
        else:
            assert sdk._get_proj().g.ro_query("MATCH ()-[r:aboutObject]->() RETURN count(r)").result_set == [
                [int(replaced)]
            ]


def _denied():
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope

    return cache_fold_denial_scope(CacheFoldDenial("graph_storage", 200, 150, 100, False, "test"))


def test_shared_deferred_source(tmp_path):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        c, d = _claims(sdk)
        _queue(sdk, "aboutObject", a, b)
        _queue(sdk, "refutes", c, d, "nand")
        with _denied():
            first = worker.batch_accept_clarify_items(sdk)
        assert len(first["skipped_ids"]) == 2
        sid, = {r["source_id"] for r in first["receipts"]}
    with _open(tmp_path) as sdk:
        structural = worker.batch_accept_clarify_items(sdk, item_ids=["approval"])
        nand = worker.batch_accept_clarify_items(sdk, item_ids=["nand"])
        assert structural["accepted_ids"] == ["approval"] and nand["accepted_ids"] == ["nand"]
        assert structural["receipts"][0]["source_id"] == nand["receipts"][0]["source_id"] == sid
        assert _citations(sdk) == sorted([a, *_effect(sdk, "refutes", c, d)])


@pytest.mark.parametrize("after", [False, True])
def test_overlapping_reconciliation(tmp_path, monkeypatch, after):
    from tortoise.projection.edges import _LinkCheckpoint

    save = _LinkCheckpoint.save_intent
    nested = []
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)

        def interleave(checkpoint, **payload):
            if after:
                save(checkpoint, **payload)
            with monkeypatch.context() as patch:
                patch.setattr(_LinkCheckpoint, "save_intent", save)
                nested.append(worker.run_retrospective_reconciliation(sdk))
            if not after:
                save(checkpoint, **payload)

        with monkeypatch.context() as patch:
            patch.setattr(_LinkCheckpoint, "save_intent", interleave)
            first = worker.run_retrospective_reconciliation(sdk)
        assert nested and nested[0]["status"] == "incomplete"
        assert first["nands_written"] == 1 and first["status"] == "complete"
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)
    with _open(tmp_path) as sdk:
        assert worker.run_retrospective_reconciliation(sdk)["status"] == "complete"
        assert len(_events(sdk, "OperatorAdded")) == 1
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


@pytest.mark.parametrize("kind", ["refutes", "addresses", "aboutObject"])
def test_denied_citation_recovery(tmp_path, monkeypatch, kind):
    with _open(tmp_path) as sdk:
        a, b = _interrupt_approval(sdk, monkeypatch, kind)
    with _open(tmp_path) as sdk:
        with _denied():
            denied = worker.batch_accept_clarify_items(sdk)
        assert denied["skipped_ids"] == ["approval"] and not _citations(sdk)
        assert denied["status"] == "incomplete" and worker.list_clarify_queue(sdk)["count"] == 1
        assert worker.batch_accept_clarify_items(sdk)["accepted_ids"] == ["approval"]
        assert _citations(sdk) == _effect(sdk, kind, a, b)


@pytest.mark.parametrize("other_actor", [False, True])
def test_lost_approval_ack(tmp_path, monkeypatch, other_actor):
    query = worker._graph_query

    def interrupt(g, cypher, params=None):
        if other_actor and "c.status = 'accepted'" in cypher:
            params = {**params, "actor": "another-reviewer"}
        result = query(g, cypher, params)
        if "c.status = 'accepted'" in cypher:
            raise RuntimeError("ack lost")
        return result

    with _open(tmp_path) as sdk:
        _queue(sdk, "refutes", *_claims(sdk))
        monkeypatch.setattr(worker, "_graph_query", interrupt)
        result = worker.batch_accept_clarify_items(sdk, actor_id="reviewer")
        assert worker.list_clarify_queue(sdk)["count"] == 0
        if other_actor:
            assert result["skipped_ids"] == ["approval"] and not result["accepted_ids"]
            assert result["status"] == "incomplete"
            return
        assert result["accepted_ids"] == ["approval"] and not result["skipped_ids"]
        assert result["status"] == "complete" and result["proposals_written"] == 1


@pytest.mark.parametrize("replaced", [False, True])
def test_structural_cache_only_removal(tmp_path, monkeypatch, replaced):
    with _open(tmp_path, journal=False) as sdk:
        a, b = _interrupt_approval(sdk, monkeypatch, "aboutObject")
        assert sdk._delete_structural_edge(a, b, "aboutObject", src_label="Point", tgt_label="Object")
        if replaced:
            sdk.link_entities("aboutObject", a, b)
    with _open(tmp_path, journal=False) as sdk:
        assert worker.batch_accept_clarify_items(sdk)["skipped_ids"] == ["approval"]
        assert not _citations(sdk)


def test_retry_deferred_evidence_twice(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        emit = sdk._emit_event

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == "PointAdded" and result:
                raise RuntimeError("lost evidence response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_emit_event", interrupt)
            assert worker.run_retrospective_reconciliation(sdk)["proposals_written"] == 1
    with _open(tmp_path) as sdk:
        with _denied():
            deferred = worker.run_retrospective_reconciliation(sdk)
        assert deferred["status"] == "incomplete" and deferred["proposals_written"] == 0
        assert not _events(sdk, "PointRevised")
        assert worker.run_retrospective_reconciliation(sdk)["duplicates_folded"] == 1
        assert len(_events(sdk, "PointAdded")) == 3


def test_expired_writer_cannot_append(tmp_path, monkeypatch):
    from tortoise.projection.edges import _LinkCheckpoint

    save = _LinkCheckpoint.save_intent
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)

        def suspend(checkpoint, **payload):
            save(checkpoint, **payload)
            worker._graph_query(
                checkpoint.projection.g,
                "MATCH (w:ConsolidationWatermark {id:$key}) SET w.expiresAt=timestamp()-1",
                {"key": checkpoint.key},
            )
            with monkeypatch.context() as patch:
                patch.setattr(_LinkCheckpoint, "save_intent", save)
                worker.run_retrospective_reconciliation(sdk)
                worker.run_retrospective_reconciliation(sdk)

        monkeypatch.setattr(_LinkCheckpoint, "save_intent", suspend)
        worker.run_retrospective_reconciliation(sdk)
    with _open(tmp_path) as sdk:
        assert len(_events(sdk, "OperatorAdded")) == 1
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


def test_direct_link_created_during_approval(tmp_path, monkeypatch):
    from tortoise.projection.edges import _link_checkpoint

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        _queue(sdk, "addresses", a, b)
        probe = sdk._probe_direct_edge_exists

        def interleave(*args):
            token = _link_checkpoint.set(None)
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(sdk, "_probe_direct_edge_exists", probe)
                    sdk.link_entities("addresses", a, b)
            finally:
                _link_checkpoint.reset(token)
            return probe(*args)

        monkeypatch.setattr(sdk, "_probe_direct_edge_exists", interleave)
        result = worker.batch_accept_clarify_items(sdk)
        assert result["skipped_ids"] == ["approval"] and not _citations(sdk)
        assert len(_events(sdk, "DirectEdgeCreated")) == 1


def test_suspended_append_cannot_lose_ownership(tmp_path, monkeypatch):
    from tortoise.projection.edges import _link_checkpoint

    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        append = sdk._get_event_log().append

        def suspend(entry):
            if entry["type"] == "OperatorAdded":
                checkpoint = _link_checkpoint.get()
                worker._graph_query(
                    checkpoint.projection.g,
                    "MATCH (w:ConsolidationWatermark {id:$key}) SET w.expiresAt=timestamp()-1",
                    {"key": checkpoint.key},
                )
                with monkeypatch.context() as patch:
                    patch.setattr(sdk._get_event_log(), "append", append)
                    worker.run_retrospective_reconciliation(sdk)
                    worker.run_retrospective_reconciliation(sdk)
            return append(entry)

        monkeypatch.setattr(sdk._get_event_log(), "append", suspend)
        worker.run_retrospective_reconciliation(sdk)
    with _open(tmp_path) as sdk:
        assert len(_events(sdk, "OperatorAdded")) == 1
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


@pytest.mark.parametrize("kind,event_type", [("refutes", "OperatorAdded"), ("addresses", "DirectEdgeCreated")])
def test_abandoned_approval_intent(tmp_path, monkeypatch, kind, event_type):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        _queue(sdk, kind, a, b)
        emit = sdk._emit_event

        def crash(event, *args, **kwargs):
            if event == event_type:
                raise SystemExit
            return emit(event, *args, **kwargs)

        monkeypatch.setattr(sdk, "_emit_event", crash)
        with pytest.raises(SystemExit):
            worker.batch_accept_clarify_items(sdk)
        assert not _events(sdk, event_type)
    with _open(tmp_path) as sdk:
        assert worker.batch_accept_clarify_items(sdk)["accepted_ids"] == ["approval"]
        assert len(_events(sdk, event_type)) == 1
        assert _citations(sdk) == _effect(sdk, kind, a, b)


@pytest.mark.parametrize("stage", ["CREATE(:Point)", "operator edges"])
def test_graph_takeover_during_operator_projection(tmp_path, monkeypatch, stage):
    from tortoise.projection.edges import _link_checkpoint

    with _open(tmp_path, journal=False) as sdk:
        a, b = _claims(sdk)
        write = sdk._graph_write_with_retry
        paused = []

        def suspend(fn, *, what, **kwargs):
            if what == f"create_operator {stage}" and not paused:
                paused.append(what)
                checkpoint = _link_checkpoint.get()
                worker._graph_query(
                    checkpoint.projection.g,
                    "MATCH (w:ConsolidationWatermark {id:$key}) SET w.expiresAt=timestamp()-1",
                    {"key": checkpoint.key},
                )
                worker.run_retrospective_reconciliation(sdk)
                worker.run_retrospective_reconciliation(sdk)
            return write(fn, what=what, **kwargs)

        monkeypatch.setattr(sdk, "_graph_write_with_retry", suspend)
        worker.run_retrospective_reconciliation(sdk)
        assert paused
    with _open(tmp_path, journal=False) as sdk:
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


def test_deletion_after_lost_operator_response(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        link = sdk.link_entities

        def crash(*args, **kwargs):
            link(*args, **kwargs)
            raise SystemExit

        monkeypatch.setattr(sdk, "link_entities", crash)
        with pytest.raises(SystemExit):
            worker.batch_accept_clarify_items(sdk)
        oid, = set(_effect(sdk, "refutes", a, b)) - {a, b}
        assert sdk.delete_knowledge(oid)
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["skipped_ids"] == ["approval"] and not _citations(sdk)
        assert len(_events(sdk, "OperatorAdded")) == 1


def _replay_pg(sdk, tenant, *, allocate=False):
    from tests.test_12894_record_cursor_live import _seed_and_arm
    from tests.test_16228_direct_edge_endpoint_types import _app_conn
    from tortoise import record_projection

    events = [json.loads(line) for line in sdk._iter_journal_lines()]
    with closing(_app_conn()) as conn:
        record_projection.replay(events, conn, org_id=tenant[0], graph_id=tenant[1])
        conn.commit()
        if allocate:
            _seed_and_arm(conn, *tenant, len(events))


def _enable_pg(sdk, monkeypatch, *, allocate=False):
    import os
    from uuid import uuid4

    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _record_db,
        _seed_tenant,
    )

    tenant = str(uuid4()), str(uuid4())
    with closing(_record_db()) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.journal_event')")
            if cur.fetchone()[0] is None:
                _ensure_record_schema(conn)
        _seed_tenant(conn, tenant)
    _replay_pg(sdk, tenant, allocate=allocate)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
    monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", str(int(allocate)))
    sdk._bind_record_tenant(*tenant)
    return tenant


@pytest.mark.parametrize("kind,event", [("refutes", "OperatorAdded"), ("addresses", "DirectEdgeCreated")])
def test_dual_append_takeover(tmp_path, monkeypatch, kind, event):
    from tortoise.projection.edges import _link_checkpoint

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        _queue(sdk, kind, a, b)
        tenant = _enable_pg(sdk, monkeypatch)
        log = sdk._get_event_log()
        append = log.append
        nested = []

        def pause(entry):
            if entry["type"] == event:
                checkpoint = _link_checkpoint.get()
                worker._graph_query(checkpoint.projection.g,
                                    "MATCH (w:ConsolidationWatermark {id:$key}) SET w.expiresAt=0",
                                    {"key": checkpoint.key})
                with monkeypatch.context() as patch:
                    patch.setattr(log, "append", append)
                    nested.append(worker.batch_accept_clarify_items(sdk))
            return append(entry)

        monkeypatch.setattr(log, "append", pause)
        first = worker.batch_accept_clarify_items(sdk)
        assert nested and len(_events(sdk, event)) == 1
        assert not nested[0]["accepted_ids"] and first["accepted_ids"] == ["approval"]
        _replay_pg(sdk, tenant)
        assert _citations(sdk) == _effect(sdk, kind, a, b)


@pytest.mark.parametrize("allocate", [False, True])
def test_pg_deleted_structural_record(tmp_path, monkeypatch, allocate):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        _queue(sdk, "aboutObject", a, b)
        tenant = _enable_pg(sdk, monkeypatch, allocate=allocate)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
        assert sdk._has_edge_in_record(a, b, "aboutObject", force=True)
        emit = sdk._emit_event

        def pause(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == "DirectEdgeDeleted" and result:
                raise SystemExit
            return result

        monkeypatch.setattr(sdk, "_emit_event", pause)
        with pytest.raises(SystemExit):
            sdk._delete_structural_edge(a, b, "aboutObject", src_label="Point", tgt_label="Object")
        assert not sdk._has_edge_in_record(a, b, "aboutObject", force=True)
        assert len(_events(sdk, "DirectEdgeDeleted")) == int(not allocate)
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert not sdk._has_edge_in_record(a, b, "aboutObject", force=True)
        assert not _citations(sdk) and retry["skipped_ids"] == ["approval"]


def test_pg_operator_convergence(tmp_path, monkeypatch):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        tenant = _enable_pg(sdk, monkeypatch)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == "OperatorAdded" for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            first = worker.batch_accept_clarify_items(sdk)
        op, = _events(sdk, "OperatorAdded")
        assert not sdk._lookup_nodes_in_record([op["point"]["id"]], labels=("Point",))
        assert first["status"] == "incomplete" and not _citations(sdk)
        _replay_pg(sdk, tenant)
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["accepted_ids"] == ["approval"] and retry["proposals_written"] == 0
        assert first["proposals_written"] == 1
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


@pytest.mark.parametrize("kind", ["aboutObject", "addresses"])
def test_pg_structural_convergence(tmp_path, monkeypatch, kind):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        run = worker.run_consolidation_cycle
        if kind == "addresses":
            _queue(sdk, kind, a, b)
            run = worker.batch_accept_clarify_items
        tenant = _enable_pg(sdk, monkeypatch)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == "DirectEdgeCreated" for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            first = run(sdk)
        assert first["status"] == "incomplete" and not _citations(sdk)
        assert first["proposals_written"] == 1
        assert run(sdk)["status"] == "incomplete"
        assert len(_events(sdk, "DirectEdgeCreated")) == 1
        _replay_pg(sdk, tenant)
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = run(sdk)
        assert retry["status"] == "complete" and retry["proposals_written"] == 0
        assert _citations(sdk) == _effect(sdk, kind, a, b)


def test_deleted_replayed_operator(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        emit = sdk._emit_event

        def pause(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == "OperatorAdded":
                raise SystemExit
            return result

        monkeypatch.setattr(sdk, "_emit_event", pause)
        with pytest.raises(SystemExit):
            worker.batch_accept_clarify_items(sdk)
    with _open(tmp_path) as sdk:
        creation, = _events(sdk, "OperatorAdded")
        from tortoise.projection import _replay_write_scope

        with _replay_write_scope():
            sdk._get_proj().apply(creation)
        assert sdk.delete_knowledge(creation["point"]["id"])
        retry = worker.batch_accept_clarify_items(sdk)
        assert len(_events(sdk, "OperatorAdded")) == 1
        assert retry["skipped_ids"] == ["approval"] and not _citations(sdk)


@pytest.mark.parametrize("stage", ["citation", "acceptance"])
@pytest.mark.parametrize("kind", ["aboutObject", "serves", "refutes", "addresses"])
def test_replacement_during_citation(tmp_path, monkeypatch, stage, kind):
    with _open(tmp_path) as sdk:
        a, b = _interrupt_approval(sdk, monkeypatch, kind)
        query = worker._graph_query
        replaced = []

        def replace(g, cypher, params=None):
            match = "consolidatedBy" if stage == "citation" else "c.status = 'accepted'"
            if match in cypher and not replaced:
                replaced.append(True)
                if kind == "aboutObject":
                    sdk._delete_structural_edge(a, b, kind, src_label="Point", tgt_label="Object")
                elif kind == "addresses":
                    from tortoise.projection import _replay_write_scope

                    with _replay_write_scope():
                        query(g, "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) DELETE r",
                              {"a": a, "b": b})
                else:
                    oid = g.ro_query("MATCH (op:Point {is_operator:true}) RETURN op.id").result_set[0][0]
                    assert sdk.delete_knowledge(oid)
                sdk.link_entities(kind, a, b)
            return query(g, cypher, params)

        monkeypatch.setattr(worker, "_graph_query", replace)
        retry = worker.batch_accept_clarify_items(sdk)
        assert replaced and retry["skipped_ids"] == ["approval"]
        if stage == "citation":
            assert not _citations(sdk)


def test_repeated_structural_merge_preserves_progress(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            assert worker.run_consolidation_cycle(sdk)["status"] == "incomplete"
        sdk.link_entities("aboutObject", a, b)
        c, d = _claims(sdk)
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["nands_written"] == 1
        assert _citations(sdk) == sorted([a, *_effect(sdk, "refutes", c, d)])
        assert retry["status"] == "complete"


@pytest.mark.parametrize("stage", ["PointAdded", "PointRevised"])
def test_overlapping_fold_append(tmp_path, monkeypatch, stage):
    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        if stage == "PointRevised":
            emit = sdk._emit_event

            def interrupt(event, *args, **kwargs):
                result = emit(event, *args, **kwargs)
                if event == "PointAdded":
                    raise RuntimeError("lost evidence response")
                return result

            with monkeypatch.context() as patch:
                patch.setattr(sdk, "_emit_event", interrupt)
                assert worker.run_retrospective_reconciliation(sdk)["status"] == "incomplete"
    with _open(tmp_path) as sdk:
        log = sdk._get_event_log()
        append = log.append
        nested = []

        def pause(entry):
            if entry["type"] == stage:
                with monkeypatch.context() as patch:
                    patch.setattr(log, "append", append)
                    nested.append(worker.run_retrospective_reconciliation(sdk))
            return append(entry)

        monkeypatch.setattr(log, "append", pause)
        outer = worker.run_retrospective_reconciliation(sdk)
        assert nested and len(_events(sdk, "PointAdded")) == 3
        assert len(_events(sdk, "PointRevised")) == 1
        assert outer["duplicates_folded"] == 1 and not nested[0]["proposals_written"]


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("stage", ["release", "read"])
def test_checkpoint_ack_loss(tmp_path, monkeypatch, stage, approve):
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        if approve:
            _queue(sdk, "refutes", a, b)
        g = sdk._get_proj().g
        call = worker._graph_query if stage == "release" else type(g).ro_query
        lost = []

        def interrupt(*args, **kwargs):
            result = call(*args, **kwargs)
            if not lost and ("owner:$owner}) RETURN w.progressJson" if stage == "read"
                             else "owner:$owner}) DELETE w" if not approve else "REMOVE w.owner") in str(args):
                lost.append(True)
                raise RuntimeError("checkpoint response lost")
            return result

        if stage == "release":
            monkeypatch.setattr(worker, "_graph_query", interrupt)
        else:
            monkeypatch.setattr(type(g), "ro_query", interrupt)
        run = worker.batch_accept_clarify_items if approve else worker.run_retrospective_reconciliation
        first = run(sdk)
        assert lost and first["proposals_written"] == 1
        assert first["status"] == "incomplete" and first["receipts"][0]["committed"]
        retry = run(sdk)
        assert retry["status"] == "complete" and not retry["proposals_written"]
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


def test_pending_citation_allows_unrelated_work(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a, _ = _seed(sdk, "aboutObject")
        cite = worker._cite_agent_source

        def partial(sdk, nid, sid, **kwargs):
            if nid != a:
                cite(sdk, nid, sid, **kwargs)

        monkeypatch.setattr(worker, "_cite_agent_source", partial)
        assert worker.run_consolidation_cycle(sdk)["status"] == "incomplete"
        c, d = _claims(sdk)
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["status"] == "incomplete" and retry["nands_written"] == 1
        assert _citations(sdk) == _effect(sdk, "refutes", c, d)


def test_fold_release_ack_loss(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        query = worker._graph_query
        lost = []

        def pause(g, cypher, params=None):
            result = query(g, cypher, params)
            if "DELETE w" in cypher and (params or {}).get("key", "").startswith("fold:"):
                lost.append(True)
                raise RuntimeError("lost release response")
            return result

        monkeypatch.setattr(worker, "_graph_query", pause)
        first = worker.run_retrospective_reconciliation(sdk)
        assert lost and first["status"] == "incomplete"
        assert first["duplicates_folded"] == first["proposals_written"] == 1
        assert worker.run_retrospective_reconciliation(sdk)["proposals_written"] == 0


def test_pending_nand_consumes_one_attempt(tmp_path):
    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        with _denied():
            first = worker.run_retrospective_reconciliation(sdk)
            retry = worker.run_retrospective_reconciliation(sdk)
        assert first["nands_written"] == 1 and retry["status"] == "incomplete"
        assert retry["nands_written"] == retry["proposals_written"] == 0
        assert retry["proposal_attempts"] == len(retry["receipts"]) == 1
        assert worker.run_retrospective_reconciliation(sdk)["status"] == "complete"
        assert len(_events(sdk, "OperatorAdded")) == 1
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


@pytest.mark.parametrize("cache_denied", [False, True], ids=["projected", "record-only"])
def test_repeated_addresses_link_preserves_pending_citation(
    tmp_path, monkeypatch, cache_denied,
):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        _queue(sdk, "addresses", a, b)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            if cache_denied:
                with _denied():
                    assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
            else:
                assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
        assert _events(sdk, "DirectEdgeCreated")
        sdk.link_entities("addresses", a, b)
        appended = len(_events(sdk, "DirectEdgeCreated"))
        repeat_batch = _events(sdk, "DirectEdgeCreated")[-1].get("batch_id")
        assert repeat_batch == _events(sdk, "DirectEdgeCreated")[0].get("batch_id")
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["status"] == "complete" and retry["proposals_written"] == 0
        assert len(_events(sdk, "DirectEdgeCreated")) == appended
        assert _citations(sdk) == _effect(sdk, "addresses", a, b)


def test_pg_deleted_structural_record_projection_lags(tmp_path, monkeypatch):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        _queue(sdk, "aboutObject", a, b)
        tenant = _enable_pg(sdk, monkeypatch)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
        assert sdk._has_edge_in_record(a, b, "aboutObject", force=True)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == "DirectEdgeDeleted" for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        emit = sdk._emit_event

        def crash(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == "DirectEdgeDeleted":
                raise SystemExit
            return result

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            patch.setattr(sdk, "_emit_event", crash)
            with pytest.raises(SystemExit):
                sdk._delete_structural_edge(
                    a, b, "aboutObject", src_label="Point", tgt_label="Object")
        assert _events(sdk, "DirectEdgeDeleted")
        assert sdk._has_edge_in_record(a, b, "aboutObject", force=True)
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["skipped_ids"] == ["approval"]
        assert not _citations(sdk)


def test_pg_deleted_operator_projection_lags(tmp_path, monkeypatch):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        tenant = _enable_pg(sdk, monkeypatch)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
        oid = _events(sdk, "OperatorAdded")[0]["point"]["id"]
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == "EntityMutated" and e.get("op") == "delete" for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            sdk.delete_knowledge(oid)
        assert oid in sdk._lookup_nodes_in_record([oid], labels=("Point",))
        assert not sdk._get_proj().g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.id", params={"id": oid}).result_set
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["skipped_ids"] == ["approval"] and not _citations(sdk)
        assert not sdk._get_proj().g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.id", params={"id": oid}).result_set


@pytest.mark.parametrize("kind", ["aboutObject", "addresses"])
def test_dismissed_approval_releases_intent(tmp_path, monkeypatch, kind):
    with _open(tmp_path) as sdk:
        a, b = _interrupt_approval(sdk, monkeypatch, kind)
        assert worker.dismiss_clarify_item(sdk, "approval")["status"] == "dismissed"
    with _open(tmp_path) as sdk:
        # A dismissed approval can never complete; the pair must not stay wedged
        # as "awaiting separate approval" on every later cycle.
        assert worker.batch_accept_clarify_items(sdk)["accepted_ids"] == []
        cycle = worker.run_consolidation_cycle(sdk)
        assert cycle["status"] == "complete"
        assert _citations(sdk) == _effect(sdk, kind, a, b)


def test_torn_journal_tail_does_not_wedge_recovery(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        with (tmp_path / "events.jsonl").open("ab") as handle:
            handle.write(b'{"type": "DirectEdgeCreated", "src": "' + a.encode())
        assert worker._direct_journal_found(sdk, a, b, "IMPL", "attempt") is None
        assert worker._creation_store(sdk, batch="attempt") is None
        cycle = worker.run_consolidation_cycle(sdk)
        assert cycle["status"] == "complete"
        assert _citations(sdk) == _effect(sdk, "addresses", a, b)


@pytest.mark.parametrize("kind", ["aboutObject", "addresses", "serves", "refutes"])
def test_pg_lag_keeps_journaled_human_link_unclaimed(tmp_path, monkeypatch, kind):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        tenant = _enable_pg(sdk, monkeypatch)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] in ("DirectEdgeCreated", "OperatorAdded") for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            with _denied():
                sdk.link_entities(kind, a, b)
        human = _events(sdk, "DirectEdgeCreated") + _events(sdk, "OperatorAdded")
        assert len(human) == 1
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        cycle = worker.run_consolidation_cycle(sdk)
        recon = worker.run_retrospective_reconciliation(sdk)
        assert cycle["proposals_written"] == recon["proposals_written"] == 0
        assert not _citations(sdk)
        assert _events(sdk, "DirectEdgeCreated") + _events(sdk, "OperatorAdded") == human


@pytest.mark.parametrize("event_type", ["PointAdded", "PointRevised"])
def test_pg_lag_fold_recovery_does_not_duplicate_events(tmp_path, monkeypatch, event_type):
    from tortoise import record_projection

    with _open(tmp_path) as sdk:
        _claims(sdk, duplicate=True)
        tenant = _enable_pg(sdk, monkeypatch)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == event_type for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        emit = sdk._emit_event

        def interrupt(event, *args, **kwargs):
            result = emit(event, *args, **kwargs)
            if event == event_type and result:
                raise RuntimeError("lost fold response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            patch.setattr(sdk, "_emit_event", interrupt)
            first = worker.run_retrospective_reconciliation(sdk)
        assert first["status"] == "incomplete" and first["proposals_written"] == 1
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.run_retrospective_reconciliation(sdk)
        assert retry["status"] == "complete"
        assert retry["duplicates_folded"] == retry["proposals_written"] == int(
            event_type == "PointAdded")
        assert len(_events(sdk, "PointAdded")) == 3
        assert len(_events(sdk, "PointRevised")) == 1


def test_record_only_addresses_repeat_recovers_batch_from_record(tmp_path, monkeypatch):
    def interrupt(*args, **kwargs):
        raise RuntimeError("missing citation")

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        _queue(sdk, "addresses", a, b)
        tenant = _enable_pg(sdk, monkeypatch, allocate=True)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", interrupt)
            with _denied():
                assert worker.batch_accept_clarify_items(sdk)["status"] == "incomplete"
        sdk.link_entities("addresses", a, b)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) RETURN r.batch_id",
            params={"a": a, "b": b},
        ).result_set
        assert rows and rows[0][0]
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["accepted_ids"] == ["approval"] and retry["proposals_cited"] == 1
        assert _citations(sdk) == _effect(sdk, "addresses", a, b)
        again = worker.batch_accept_clarify_items(sdk)
        assert again["accepted_ids"] == []
        assert _citations(sdk) == _effect(sdk, "addresses", a, b)


@pytest.mark.parametrize(("kind", "read"), [
    ("refutes", "OPTIONAL MATCH (op)-[r:IMPL|NAND]->(n)"),
    ("addresses", "-[r:IMPL]->(b:Object {id:$dst}) RETURN r.batch_id"),
    ("aboutObject", "MATCH (origin {id:$src})-[created]->(target {id:$dst})"),
])
def test_lost_effect_read_still_reports_committed_write(tmp_path, monkeypatch, kind, read):
    from tortoise.projection import _GuardedGraph

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        _queue(sdk, kind, a, b)
        real = _GuardedGraph.ro_query

        def flaky(self, cypher, *args, **kwargs):
            if read in cypher:
                raise RuntimeError("lost effect-read response")
            return real(self, cypher, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(_GuardedGraph, "ro_query", flaky)
            first = worker.batch_accept_clarify_items(sdk)
        assert first["status"] == "incomplete"
        assert first["proposals_written"] == 1 and first["proposals_cited"] == 0
        assert first["receipts"][0]["committed"]
    with _open(tmp_path) as sdk:
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["status"] == "complete" and retry["proposals_written"] == 0
        assert _citations(sdk) == _effect(sdk, kind, a, b)


def test_lost_effect_read_with_lagging_pg_keeps_committed_write(tmp_path, monkeypatch):
    from tortoise import record_projection
    from tortoise.projection import _GuardedGraph

    with _open(tmp_path) as sdk:
        a, b = _claims(sdk)
        _queue(sdk, "refutes", a, b)
        tenant = _enable_pg(sdk, monkeypatch)
        replay = record_projection.replay

        def fail(events, *args, **kwargs):
            if any(e["type"] == "OperatorAdded" for e in events):
                raise RuntimeError("projection interrupted")
            return replay(events, *args, **kwargs)

        real = _GuardedGraph.ro_query

        def flaky(self, cypher, *args, **kwargs):
            if "OPTIONAL MATCH (op)-[r:IMPL|NAND]->(n)" in cypher:
                raise RuntimeError("lost effect-read response")
            return real(self, cypher, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(record_projection, "replay", fail)
            patch.setattr(_GuardedGraph, "ro_query", flaky)
            first = worker.batch_accept_clarify_items(sdk)
        assert first["status"] == "incomplete"
        assert first["proposals_written"] == 1 and first["proposals_cited"] == 0
        assert first["receipts"][0]["committed"]
        _replay_pg(sdk, tenant)
    with _open(tmp_path) as sdk:
        sdk._bind_record_tenant(*tenant)
        retry = worker.batch_accept_clarify_items(sdk)
        assert retry["status"] == "complete"
        assert _citations(sdk) == _effect(sdk, "refutes", a, b)


def test_cut_over_ignores_frozen_journal_for_direct_batch(tmp_path, monkeypatch):
    from tortoise.projection import _replay_write_scope

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        sdk.link_entities("addresses", a, b, batch_id="pre-cutover-batch")
        tenant = _enable_pg(sdk, monkeypatch, allocate=True)
        with sdk._scoped_pg_record(tenant[0]) as (conn, cur):
            cur.execute(
                "UPDATE public.relation SET batch_id=NULL "
                "WHERE rel_type='IMPL' AND src_key=%s AND tgt_key=%s", (a, b))
            conn.commit()
        with _replay_write_scope():
            sdk._get_proj().g.query(
                "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) SET r.batch_id = NULL",
                params={"a": a, "b": b},
            )
        assert sdk._journal_is_live_record() is False
        sdk.link_entities("addresses", a, b)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) RETURN r.batch_id",
            params={"a": a, "b": b},
        ).result_set
        assert rows and rows[0][0] is None


@pytest.mark.parametrize("mode", ["unarmed_flag", "unreachable"])
def test_cut_over_reader_ignores_frozen_journal(tmp_path, monkeypatch, mode):
    from tortoise import record_writer
    from tortoise.projection import _replay_write_scope

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        sdk.link_entities("addresses", a, b, batch_id="pre-cutover-batch")
        tenant = _enable_pg(sdk, monkeypatch, allocate=True)
        with sdk._scoped_pg_record(tenant[0]) as (conn, cur):
            cur.execute(
                "UPDATE public.relation SET batch_id=NULL "
                "WHERE rel_type='IMPL' AND src_key=%s AND tgt_key=%s", (a, b))
            conn.commit()
        with _replay_write_scope():
            sdk._get_proj().g.query(
                "MATCH (:Object {id:$a})-[r:IMPL]->(:Object {id:$b}) SET r.batch_id = NULL",
                params={"a": a, "b": b},
            )
        if mode == "unarmed_flag":
            monkeypatch.delenv("TORTOISE_RECORD_ALLOCATE", raising=False)
        else:
            def unreachable(_dsn):
                raise RuntimeError("record database unreachable")

            monkeypatch.setattr(record_writer, "_default_connect", unreachable)
        assert sdk._journal_is_live_record() is False
        if mode == "unarmed_flag":
            # The active cursor decides, not this process's write-side flag.
            assert sdk._direct_edge_creation_batch(
                sdk._get_proj(), "Object", "Object", "IMPL", a, b) is None


@pytest.mark.parametrize("dsn", ["invalid", "postgresql://stub/test"])
def test_journal_stays_live_without_a_record_scope(tmp_path, monkeypatch, dsn):
    monkeypatch.setenv("TORTOISE_RECORD_DSN", dsn)
    with _open(tmp_path) as sdk:
        assert sdk._journal_is_live_record() is True


def test_unmeasured_cut_over_read_keeps_link_pending(tmp_path, monkeypatch):
    import os
    from uuid import uuid4

    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _record_db,
        _seed_tenant,
    )
    from tortoise import record_writer

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        sdk.link_entities("addresses", a, b, batch_id="attempt-unmeasured")
        tenant = str(uuid4()), str(uuid4())
        with closing(_record_db()) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.journal_event')")
                if cur.fetchone()[0] is None:
                    _ensure_record_schema(conn)
            _seed_tenant(conn, tenant)
        monkeypatch.setenv(
            "TORTOISE_RECORD_DSN",
            _app_role_dsn(os.environ["TEST_RECORD_DB_URI"]))
        monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "0")
        sdk._bind_record_tenant(*tenant)
        monkeypatch.setattr(record_writer, "record_cut_over_state", lambda **_kw: None)
        data = {
            "relation": "addresses", "from_id": a, "to_id": b, "label": "Object",
            "attempt": "attempt-unmeasured", "edge_type": "IMPL",
            "direct": {"batch_id": "attempt-unmeasured"},
        }
        receipt = {"committed": False, "cited": False, "citations_completed": 0,
                   "recovered": False}
        assert sdk._journal_is_live_record() is False
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._direct_record_committed(sdk, data, receipt)
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._direct_ready(sdk, data, receipt)
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._intent_absent(sdk, data)
        assert receipt["committed"] is False and not receipt.get("discard")


def test_unmeasured_cut_over_rejects_matching_pg_rows_with_lagging_deletion(tmp_path, monkeypatch):
    from contextlib import nullcontext

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "addresses")
        op_id = "op-lag"
        # Append matching creation + later deletion tombstones directly to the journal
        # so the test strictly exercises lagging PG rows vs newer durable deletions.
        with open(sdk._event_log_path, "a", encoding="utf-8") as log:
            for ev in (
                {"type": "DirectEdgeCreated", "src": a, "tgt": b, "edge_type": "IMPL",
                 "src_label": "Object", "tgt_label": "Object", "batch_id": "batch-lag"},
                {"type": "DirectEdgeDeleted", "src": a, "tgt": b, "edge_type": "IMPL",
                 "src_label": "Object", "tgt_label": "Object"},
                {"type": "EntityMutated", "id": op_id, "op": "delete", "label": "Point"},
            ):
                log.write(json.dumps(ev) + "\n")
        assert worker._direct_journal_found(sdk, a, b, "IMPL", "batch-lag") is False
        assert worker._journal_point_removed(sdk, op_id) is True

        class _Cursor:
            def execute(self, sql, params=None):
                self.sql = sql

            def fetchone(self):
                return ("batch-lag",) if "public.relation" in self.sql else None

        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
        monkeypatch.setattr(sdk, "_scoped_pg_record", lambda org: nullcontext((None, _Cursor())))
        monkeypatch.setattr(
            sdk, "_lookup_nodes_in_record",
            lambda ids, labels=(): {
                op_id: ("Point", {"id": op_id, "is_operator": True, "status": "live"}),
            },
        )
        monkeypatch.setattr(
            sdk, "_committed_operator_inputs_batch",
            lambda *args, **kwargs: {op_id: [a, b]},
        )

        data = {
            "relation": "addresses", "from_id": a, "to_id": b, "label": "Object",
            "attempt": "batch-lag", "edge_type": "IMPL",
            "direct": {"batch_id": "batch-lag"},
        }
        monkeypatch.setattr(sdk, "_journal_live_state", lambda: None)
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._direct_record_committed(sdk, data)
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._operator_record_matches(sdk, op_id, "IMPL", [a, b])
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._operator_journal_pending(sdk, op_id)
        with pytest.raises(RuntimeError, match="unmeasured"):
            worker._record_point_props(sdk, [op_id])

        monkeypatch.setattr(sdk, "_journal_live_state", lambda: True)
        assert worker._direct_record_committed(sdk, data) is False
        assert worker._operator_record_matches(sdk, op_id, "IMPL", [a, b]) is False


@pytest.mark.parametrize(("kind", "recovered"), [
    ("serves", False),
    ("serves", True),
    ("refutes", True),
])
def test_operator_approvals_preserve_undo_receipt_fresh_and_recovered(
    tmp_path, monkeypatch, kind, recovered,
):
    from tortoise.reconciliation_feedback import _clarify_label, _link_receipt

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, kind)
        _queue(sdk, kind, a, b, item_id="op-approval")
        if recovered:
            with monkeypatch.context() as patch:
                patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
                first = worker.batch_accept_clarify_items(sdk, item_ids=["op-approval"])
            assert first["status"] == "incomplete" and first["accepted_ids"] == []
        accepted = worker.batch_accept_clarify_items(sdk, item_ids=["op-approval"])
        assert accepted["accepted_ids"] == ["op-approval"]
        action = accepted["results"][0]
        assert action.get("result", {}).get("is_operator") is True
        oid = action["result"]["id"]
        clarify_kind = worker.RECONCILIATION_CLARIFY_KIND if kind == "refutes" else "spine_bridge"
        payload = (
            {"claim_a_id": a, "claim_b_id": b}
            if kind == "refutes"
            else {"from_id": a, "to_id": b, "predicate": kind}
        )
        item = _clarify_label({
            "id": "op-approval", "kind": clarify_kind, "payload": payload, "entity_ids": [a, b],
        })
        undo = _link_receipt(sdk, item, action)
        assert undo is not None and undo["operator_id"] == oid


def test_unmeasured_cut_over_blocks_duplicate_fresh_link(tmp_path, monkeypatch):
    from contextlib import nullcontext

    with _open(tmp_path) as sdk:
        a, b = _seed(sdk, "aboutObject")
        c, d = _claims(sdk)

        class _EmptyCursor:
            def execute(self, sql, params=None):
                self.sql = sql

            def fetchone(self):
                return None

            def fetchall(self):
                return []

        monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
        monkeypatch.setattr(sdk, "_scoped_pg_record", lambda org: nullcontext((None, _EmptyCursor())))
        monkeypatch.setattr(sdk, "_mechanism_population_pg", lambda scope, ids: ({}, []))
        monkeypatch.setattr(sdk, "_journal_live_state", lambda: None)

        assert sdk._has_edge_in_record(a, b, "aboutObject") is False
        assert sdk._mechanism_population_in_record({c, d}) == ({}, [])
        with pytest.raises(RuntimeError, match="unmeasured"):
            sdk._has_edge_in_record(a, b, "aboutObject", force=True)
        with pytest.raises(RuntimeError, match="unmeasured"):
            sdk._mechanism_population_in_record({c, d}, force=True)

        class _PositiveCursor:
            def execute(self, sql, params=None):
                self.sql = sql

            def fetchone(self):
                return (1,)

            def fetchall(self):
                return []

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "_scoped_pg_record", lambda org: nullcontext((None, _PositiveCursor())))
            assert sdk._has_edge_in_record(a, b, "aboutObject") is True
            with pytest.raises(RuntimeError, match="unmeasured"):
                sdk._has_edge_in_record(a, b, "aboutObject", force=True)

        with open(sdk._event_log_path, "a", encoding="utf-8") as log:
            log.write(json.dumps({
                "type": "DirectEdgeCreated", "src": c, "tgt": d,
                "edge_type": "aboutObject", "src_label": "Point", "tgt_label": "Point",
            }) + "\n")
        assert sdk._has_edge_in_record(c, d, "aboutObject") is False

        allocated = []
        link_entities = sdk.link_entities

        def guard_link(*args, **kwargs):
            allocated.append(args)
            return link_entities(*args, **kwargs)

        monkeypatch.setattr(sdk, "link_entities", guard_link)
        monkeypatch.setattr(worker, "_reserve_link_record", lambda *args, **kwargs: True)
        receipt = worker._write_link(sdk, "refutes", c, d, "Point", None)
        assert receipt["committed"] is False
        assert "unmeasured" in receipt.get("write_error", "")
        assert allocated == []


def test_persistent_citation_failure_rotates_to_second_pending_citation(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a1, b1 = _seed(sdk, "aboutObject")
        b2 = sdk.create_entity("object", "Kestrel Metrics Engine", objectKind="product")["node"]["id"]
        a2 = sdk.create_entity(
            "point", "Kestrel Metrics Engine tracks latency.", pointKind="statement",
            status="live", confidence=0.82, props={"dedup": False},
        )["node"]["id"]
        source_id = worker.ensure_consolidation_source(sdk)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            r1 = worker._write_link(sdk, "aboutObject", a1, b1, "Point", source_id)
            r2 = worker._write_link(sdk, "aboutObject", a2, b2, "Point", source_id)
        assert r1["committed"] and not r1["cited"]
        assert r2["committed"] and not r2["cited"]

        proj = sdk._get_proj()
        rows = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) WHERE w.id STARTS WITH 'citation:' "
            "AND w.progressJson IS NOT NULL RETURN w.progressJson "
            "ORDER BY coalesce(w.recoveryAttempts, 0) ASC, coalesce(w.lastAttemptAt, 0) ASC, w.id ASC"
        ).result_set
        assert len(rows) == 2
        first_src = json.loads(rows[0][0])["from_id"]
        second_src = json.loads(rows[1][0])["from_id"]

        cite = worker._cite_agent_source
        attempted = []

        def flaky_cite(client, nid, sid, **kwargs):
            attempted.append(nid)
            if nid == first_src:
                raise RuntimeError("persistent citation failure")
            return cite(client, nid, sid, **kwargs)

        budget = worker.ConsolidationBudget(max_proposals=1)
        monkeypatch.setattr(worker, "_cite_agent_source", flaky_cite)
        pass1 = worker.run_retrospective_reconciliation(sdk, budget=budget)
        assert pass1["status"] == "incomplete"
        assert pass1["proposal_attempts"] == 1
        assert attempted == [first_src]

        pass2 = worker.run_retrospective_reconciliation(sdk, budget=budget)
        assert pass2["status"] == "complete"
        assert pass2["proposal_attempts"] == 1
        assert pass2["proposals_cited"] == 1
        assert attempted == [first_src, second_src]

        pass3 = worker.run_retrospective_reconciliation(sdk, budget=budget)
        assert pass3["status"] == "incomplete"
        assert pass3["proposal_attempts"] == 1
        assert attempted == [first_src, second_src, first_src]


def test_expired_citation_owner_rotates_on_pre_lease_reservation_failure(tmp_path, monkeypatch):
    with _open(tmp_path) as sdk:
        a1, b1 = _seed(sdk, "aboutObject")
        b2 = sdk.create_entity("object", "Kestrel Rotation Engine", objectKind="product")["node"]["id"]
        a2 = sdk.create_entity(
            "point", "Kestrel Rotation Engine rotates retries.", pointKind="statement",
            status="live", confidence=0.82, props={"dedup": False},
        )["node"]["id"]
        source_id = worker.ensure_consolidation_source(sdk)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_cite_agent_source", lambda *args, **kwargs: None)
            r1 = worker._write_link(sdk, "aboutObject", a1, b1, "Point", source_id)
            r2 = worker._write_link(sdk, "aboutObject", a2, b2, "Point", source_id)
        assert r1["committed"] and not r1["cited"]
        assert r2["committed"] and not r2["cited"]

        proj = sdk._get_proj()
        rows = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark) WHERE w.id STARTS WITH 'citation:' "
            "AND w.progressJson IS NOT NULL RETURN w.id, w.progressJson ORDER BY w.id ASC"
        ).result_set
        assert len(rows) == 2
        key_a, raw_a = str(rows[0][0]), json.loads(rows[0][1])
        key_b, raw_b = str(rows[1][0]), json.loads(rows[1][1])
        worker._graph_query(
            proj.g,
            "MATCH (w:ConsolidationWatermark {id:$key}) "
            "SET w.owner='stale-owner', w.expiresAt=1, w.recoveryAttempts=0, w.lastAttemptAt=0",
            {"key": key_a},
        )
        worker._graph_query(
            proj.g,
            "MATCH (w:ConsolidationWatermark {id:$key}) "
            "REMOVE w.owner, w.expiresAt SET w.recoveryAttempts=1, w.lastAttemptAt=1",
            {"key": key_b},
        )

        claim = worker._claim_transfer
        claims = []

        def flaky_claim(client, lease, locks):
            claims.append(lease["key"])
            if lease["key"] == key_a:
                raise RuntimeError("pre-lease lock failed")
            return claim(client, lease, locks)

        budget = worker.ConsolidationBudget(max_proposals=1)
        monkeypatch.setattr(worker, "_claim_transfer", flaky_claim)
        pass1 = worker.run_retrospective_reconciliation(sdk, budget=budget)
        assert pass1["status"] == "incomplete"
        assert pass1["proposal_attempts"] == 1
        assert claims == [key_a]
        attempts_a = proj.g.ro_query(
            "MATCH (w:ConsolidationWatermark {id:$key}) RETURN w.recoveryAttempts",
            params={"key": key_a},
        ).result_set[0][0]
        assert attempts_a == 1

        pass2 = worker.run_retrospective_reconciliation(sdk, budget=budget)
        assert pass2["status"] == "complete"
        assert pass2["proposal_attempts"] == 1
        assert pass2["proposals_cited"] == 1
        assert claims == [key_a, key_b]
        assert raw_a["from_id"] != raw_b["from_id"]


def _read_journal_new_names(journal_path: str, start_offset: int) -> tuple[list[str], int]:
    from tests._embedded import _GRAPH_NAME_RE

    try:
        size = os.path.getsize(journal_path)
    except OSError:
        return [], start_offset
    if size <= start_offset:
        return [], start_offset
    try:
        with open(journal_path, "rb") as fh:
            fh.seek(start_offset)
            chunk = fh.read(size - start_offset)
    except OSError:
        return [], start_offset
    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return [], start_offset
    complete = chunk[: last_nl + 1]
    names: list[str] = []
    for raw_line in complete.decode("utf-8", errors="replace").split("\n")[:-1]:
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if line and len(line) <= 256 and _GRAPH_NAME_RE.fullmatch(line):
            names.append(line)
    return names, start_offset + len(complete)


def _reclaim_journaled_server_graphs(state: dict) -> list[str]:
    from tests._embedded import (
        _drop_one_graph,
        _journal_instance,
        _owned_names,
        _uri_instance_key,
    )

    jpath = state["journal_path"]
    bound = _journal_instance(jpath)
    target = _uri_instance_key(state["uri"])
    if bound is not None and bound != target:
        return []
    pending = state.setdefault("pending", set())
    try:
        after_size = os.path.getsize(jpath)
    except OSError:
        return []
    start_offset = state.get("offset", 0)
    seen = state["seen"]
    reclaimed = state.setdefault("reclaimed", set())
    fresh: list[str] = []
    if after_size > start_offset:
        raw_names, new_offset = _read_journal_new_names(jpath, start_offset)
        state["offset"] = new_offset
        for name in raw_names:
            reclaimed.discard(name)
        fresh = [name for name in raw_names if name not in seen]
    elif after_size < start_offset:
        raw_names, new_offset = _read_journal_new_names(jpath, 0)
        state["offset"] = new_offset
        fresh = [name for name in raw_names if name not in seen and name not in reclaimed]
    elif not pending:
        return []
    owned = sorted(_owned_names(fresh + list(pending), state["default_graph"]))
    dropped: list[str] = []
    for name in owned:
        if _drop_one_graph(state["proj"], name, drop=True):
            reclaimed.add(name)
            pending.discard(name)
            dropped.append(name)
        else:
            pending.add(name)
    return dropped


def _iter_server_graph_reclaim_state(uri: str):
    if not uri:
        yield None
        return
    from tortoise.config import is_db_uri, is_loopback_uri

    if not is_db_uri(uri) or not is_loopback_uri(uri):
        yield None
        return
    from tests._embedded import (
        _journal_file,
        _journal_instance,
        _projection_host,
        _sweep_proj,
        _uri_default_graph_name,
        _uri_instance_key,
    )
    from tortoise.projection import _is_loopback_host

    jpath = _journal_file()
    if not jpath:
        yield None
        return
    bound = _journal_instance(jpath)
    target = _uri_instance_key(uri)
    if bound is not None and bound != target:
        yield None
        return
    with _sweep_proj(uri) as proj:
        if not _is_loopback_host(_projection_host(proj)):
            yield None
            return
        init_names, init_offset = _read_journal_new_names(jpath, 0)
        yield {
            "uri": uri,
            "journal_path": jpath,
            "proj": proj,
            "default_graph": _uri_default_graph_name(),
            "seen": frozenset(init_names),
            "reclaimed": set(),
            "pending": set(),
            "offset": init_offset,
        }


@pytest.fixture(scope="module")
def _server_graph_reclaim_state():
    yield from _iter_server_graph_reclaim_state(os.environ.get("TORTOISE_DB_URI", ""))


@pytest.fixture(autouse=True)
def _reclaim_per_test_server_graphs(_server_graph_reclaim_state):
    if _server_graph_reclaim_state is None:
        yield
        return
    try:
        yield
    finally:
        _reclaim_journaled_server_graphs(_server_graph_reclaim_state)
