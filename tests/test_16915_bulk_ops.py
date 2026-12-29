"""#16915 — internal bulk delete and bulk retract/invalidate.

Covers the contract of ``tortoise/bulk_ops.py`` at the behaviour boundary:

* ``dry_run`` is an exact impact preview that shares the write-path selection
  and guards and changes nothing (node/edge counts identical before and after).
* bulk delete is chunked (100 by default), reports per-item results, and runs
  ONE deferred maintenance pass after the whole batch.
* bulk retract/invalidate returns per-ID status (an unknown, terminal or
  operator id never aborts the valid ones), dedupes ids, preserves the point
  as history (tombstone / outdated, never hard delete), and runs ONE deferred
  maintenance pass at completion.
* input validation is fail-closed (empty selector, empty ids, >1,000 ids).

Run (embedded carve-out):
  TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_16915_bulk_ops.py -q
"""
from __future__ import annotations

import pytest

from tortoise import bulk_ops as B
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    s = TortoiseSDK(str(tmp_path / "bulk.db"))
    yield s
    s.close()


def _node_counts(sdk) -> tuple[int, int]:
    g = sdk._get_proj().g
    nodes = B._ro(g, "MATCH (n) RETURN count(n)")[0][0]
    edges = B._ro(g, "MATCH ()-[r]->() RETURN count(r)")[0][0]
    return int(nodes), int(edges)


def _point(sdk, content: str, **kw) -> str:
    return sdk._create_point("statement", content, **kw)["id"]


def _seed_document_set(sdk) -> dict:
    """One source + extracted point + linked object, plus a second source."""
    source_a = sdk.register_source(
        "https://example.com/docs/a", "web", tags=["topic-bulk"]
    )
    sdk.register_source("https://example.com/docs/b", "web")
    tagged = _point(
        sdk,
        "alpha bulk claim",
        extractedFrom="https://example.com/docs/a",
        tags=["topic-bulk"],
    )
    batched = _point(sdk, "beta bulk claim", extractedFrom="https://example.com/docs/b")
    sdk._stamp_batch_id(batched, "bulk-batch-1")
    plain = _point(sdk, "gamma bulk claim")
    operator = sdk._create_operator("IMPL", tagged, [batched])["id"]
    obj = sdk.create_entity("object", "Bulk Widget")["node"]["id"]
    sdk.link_entities("aboutObject", tagged, obj)
    return {
        "url_a": "https://example.com/docs/a",
        "url_b": "https://example.com/docs/b",
        "source_a": source_a["id"],
        "tagged": tagged,
        "batched": batched,
        "plain": plain,
        "operator": operator,
        "object": obj,
    }


def _status_in_graph(sdk, point_id: str) -> dict:
    rows = B._ro(
        sdk._get_proj().g,
        "MATCH (n:Point {id:$i}) RETURN n.status, coalesce(n.outdated, false)",
        params={"i": point_id},
    )
    assert rows, f"point {point_id!r} is missing — history was destroyed"
    return {"status": rows[0][0], "outdated": bool(rows[0][1])}


# ── bulk delete ───────────────────────────────────────────────────────────


def test_bulk_delete_dry_run_is_exact_and_changes_nothing(sdk):
    seeded = _seed_document_set(sdk)
    before = _node_counts(sdk)

    # Tag selector spans both kinds the tag edges reach and reports the
    # surviving Object attached to a selected Point as affected.
    preview = B.bulk_delete(
        sdk, B.BulkDeleteSelector(tag="topic-bulk"), dry_run=True
    )
    assert preview["dry_run"] is True
    assert preview["counts"]["sources"] == 1
    assert preview["counts"]["points"] == 1
    assert preview["counts"]["operator_points"] == 0
    assert preview["counts"]["affected_objects"] == 1
    by_kind = {t["kind"]: t["id"] for t in preview["targets"]}
    assert by_kind == {
        "point": seeded["tagged"],
        "source": seeded["source_a"],
    }
    assert preview["maintenance"] == {"called": False, "calls": 0}

    # Distinct-ID preview: a repeated id counts once.
    ids_preview = B.bulk_delete(
        sdk,
        {"ids": [seeded["batched"], seeded["batched"], seeded["plain"]]},
        dry_run=True,
    )
    assert ids_preview["requested_ids"] == 3
    assert ids_preview["distinct_ids"] == 2
    assert ids_preview["duplicate_ids_ignored"] == 1
    assert ids_preview["counts"]["total"] == 2
    assert len({t["id"] for t in ids_preview["targets"]}) == 2

    # Operator points are counted separately from statement points.
    op_preview = B.bulk_delete(
        sdk, {"ids": [seeded["operator"]]}, dry_run=True
    )
    assert op_preview["counts"]["points"] == 1
    assert op_preview["counts"]["operator_points"] == 1
    assert op_preview["targets"][0]["kind"] == "operator_point"

    # source_url / url_prefix / batch_id selectors each select their own set.
    by_url = B.bulk_delete(sdk, {"source_url": seeded["url_b"]}, dry_run=True)
    assert by_url["counts"]["sources"] == 1
    assert by_url["counts"]["points"] == 0
    by_prefix = B.bulk_delete(
        sdk, {"url_prefix": "https://example.com/docs/"}, dry_run=True
    )
    assert by_prefix["counts"]["sources"] == 2
    by_batch = B.bulk_delete(
        sdk, B.BulkDeleteSelector(batch_id="bulk-batch-1"), dry_run=True
    )
    assert [t["id"] for t in by_batch["targets"]] == [seeded["batched"]]

    # Nothing was written by any preview.
    assert _node_counts(sdk) == before
    assert _status_in_graph(sdk, seeded["tagged"])["status"] == "live"


def test_bulk_delete_write_matches_preview_and_chunks_with_one_deferred_maintenance(
    sdk, monkeypatch
):
    seeded = _seed_document_set(sdk)
    batch_preview = B.bulk_delete(sdk, {"batch_id": "bulk-batch-1"}, dry_run=True)

    calls: list[str] = []

    def maintenance():
        # Deferred to batch completion: the selected node is already gone here.
        calls.append("maintenance")
        remaining = B._ro(
            sdk._get_proj().g,
            "MATCH (n:Point {id:$i}) RETURN count(n)",
            params={"i": seeded["batched"]},
        )[0][0]
        assert remaining == 0
        return {"ok": True}

    report = B.bulk_delete(
        sdk,
        {"batch_id": "bulk-batch-1"},
        dry_run=False,
        maintenance=maintenance,
    )
    assert report["deleted"] == batch_preview["counts"]["total"] == 1
    assert report["results"][0]["status"] == "deleted"
    assert report["maintenance"] == {
        "called": True,
        "calls": 1,
        "ok": True,
        "result": {"ok": True},
    }
    assert calls == ["maintenance"]

    # Chunking: 5 targets at chunk_size=2 => 3 chunks, one maintenance pass.
    ids = [_point(sdk, f"chunked claim {i}") for i in range(5)]
    calls.clear()
    chunked = B.bulk_delete(
        sdk,
        {"ids": ids},
        dry_run=False,
        chunk_size=2,
        maintenance=lambda: calls.append("maintenance"),
    )
    assert B.BULK_DELETE_CHUNK_SIZE == 100
    assert chunked["chunks"] == 3
    assert chunked["chunk_size"] == 2
    assert chunked["deleted"] == 5
    assert [r["chunk"] for r in chunked["results"]] == [0, 0, 1, 1, 2]
    assert calls == ["maintenance"]

    # Maintenance failure is reported, never allowed to hide the writes.
    survivor = _point(sdk, "survives a failing maintenance")

    def failing_maintenance():
        raise RuntimeError("ep uncalibrated")

    failed = B.bulk_delete(
        sdk,
        {"ids": [survivor]},
        dry_run=False,
        maintenance=failing_maintenance,
    )
    assert failed["deleted"] == 1
    assert failed["maintenance"]["called"] is True
    assert failed["maintenance"]["ok"] is False
    assert "ep uncalibrated" in failed["maintenance"]["error"]

    # The default maintenance pass is the SDK's changed-scope confidence
    # recompute and runs exactly once with no arguments.
    default_id = _point(sdk, "default maintenance claim")
    default_calls: list[tuple] = []

    def spy(*args, **kwargs):
        default_calls.append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(sdk, "_compute_confidence", spy)
    default_report = B.bulk_delete(sdk, {"ids": [default_id]}, dry_run=False)
    assert default_report["deleted"] == 1
    assert default_report["maintenance"]["ok"] is True
    assert default_calls == [((), {})]


def test_bulk_delete_reports_a_per_item_error_without_aborting_the_chunk(
    sdk, monkeypatch
):
    ids = [_point(sdk, f"error-isolation claim {i}") for i in range(3)]
    original = sdk.delete_knowledge
    failing = ids[1]

    def flaky(target_id: str) -> bool:
        if target_id == failing:
            raise RuntimeError("simulated write failure")
        return original(target_id)

    monkeypatch.setattr(sdk, "delete_knowledge", flaky)
    calls: list[int] = []
    report = B.bulk_delete(
        sdk,
        {"ids": ids},
        dry_run=False,
        maintenance=lambda: calls.append(1),
    )
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id[failing]["status"] == "error"
    assert "simulated write failure" in by_id[failing]["error"]
    assert report["errors"] == 1
    assert report["deleted"] == 2
    assert by_id[ids[0]]["status"] == "deleted"
    assert by_id[ids[2]]["status"] == "deleted"
    assert calls == [1], "one deferred maintenance pass even on partial failure"


def test_bulk_delete_rejects_an_empty_or_malformed_selector(sdk):
    with pytest.raises(ValueError, match="at least one selector"):
        B.BulkDeleteSelector()
    with pytest.raises(ValueError, match="not a single string"):
        B.BulkDeleteSelector(ids="one-id-string")
    with pytest.raises(ValueError, match="at least one selector"):
        B.bulk_delete(sdk, {}, dry_run=True)
    with pytest.raises(ValueError, match="unknown bulk delete selector"):
        B.bulk_delete(sdk, {"everything": True}, dry_run=True)
    with pytest.raises(ValueError, match="dry_run must be a bool"):
        B.bulk_delete(sdk, {"ids": ["x"]}, dry_run="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="chunk_size"):
        B.bulk_delete(sdk, {"ids": ["x"]}, dry_run=True, chunk_size=0)


# ── bulk retract / invalidate ─────────────────────────────────────────────


def test_bulk_retract_returns_per_id_status_and_preserves_history(sdk):
    seeded = _seed_document_set(sdk)
    already = _point(sdk, "already retracted claim")
    sdk._retract_point(already)

    calls: list[str] = []

    def maintenance():
        # Deferred: every acted point is already retracted when this runs.
        calls.append("maintenance")
        for pid in (seeded["tagged"], seeded["plain"]):
            assert _status_in_graph(sdk, pid)["status"] == "retracted"
        return {"ok": True}

    report = B.bulk_retract(
        sdk,
        [
            seeded["tagged"],
            seeded["tagged"],  # duplicate
            already,
            seeded["operator"],
            "no-such-point",
            seeded["plain"],
        ],
        reason="bulk cleanup",
        maintenance=maintenance,
    )
    assert report["mode"] == "retract"
    assert report["reason"] == "bulk cleanup"
    assert report["reason_recorded"] is False
    assert report["requested_ids"] == 6
    assert report["distinct_ids"] == 5
    assert report["duplicate_ids_ignored"] == 1
    assert report["acted"] == 2
    assert [(r["id"], r["status"]) for r in report["results"]] == [
        (seeded["tagged"], "retracted"),
        (already, "already_terminal"),
        (seeded["operator"], "operator"),
        ("no-such-point", "not_found"),
        (seeded["plain"], "retracted"),
    ]
    assert report["maintenance"] == {
        "called": True,
        "calls": 1,
        "ok": True,
        "result": {"ok": True},
    }
    assert calls == ["maintenance"]

    # Retraction is a tombstone, not a hard delete: the point stays in the graph.
    assert _status_in_graph(sdk, seeded["tagged"])["status"] == "retracted"
    assert _status_in_graph(sdk, seeded["plain"])["status"] == "retracted"

    # A second call over only terminal / unknown ids acts on nothing and calls
    # no maintenance pass.
    calls.clear()
    again = B.bulk_retract(
        sdk,
        [seeded["tagged"], "no-such-point"],
        maintenance=lambda: calls.append("maintenance"),
    )
    assert again["acted"] == 0
    assert again["status_counts"] == {"already_terminal": 1, "not_found": 1}
    assert again["maintenance"] == {"called": False, "calls": 0}
    assert calls == []


def test_bulk_retract_dry_run_matches_write_and_changes_nothing(sdk):
    seeded = _seed_document_set(sdk)
    already = _point(sdk, "dry-run already retracted")
    sdk._retract_point(already)
    before = _node_counts(sdk)

    dry = B.bulk_retract(
        sdk,
        [seeded["tagged"], already, seeded["operator"], "missing"],
        dry_run=True,
        maintenance=lambda: pytest.fail("dry_run must not call maintenance"),
    )
    assert [(r["id"], r["status"]) for r in dry["results"]] == [
        (seeded["tagged"], "would_retract"),
        (already, "already_terminal"),
        (seeded["operator"], "operator"),
        ("missing", "not_found"),
    ]
    assert dry["would_act"] == 1
    assert dry["acted"] == 0
    assert dry["maintenance"] == {"called": False, "calls": 0}
    assert _node_counts(sdk) == before
    assert _status_in_graph(sdk, seeded["tagged"])["status"] == "live"

    written = B.bulk_retract(sdk, [seeded["tagged"], already], maintenance=lambda: None)
    assert written["status_counts"] == {"retracted": 1, "already_terminal": 1}


def test_bulk_invalidate_shares_the_write_guards_and_writes_corrects(sdk):
    seeded = _seed_document_set(sdk)
    corrector = seeded["plain"]
    uncovered = seeded["batched"]

    before = _node_counts(sdk)
    dry = B.bulk_retract(
        sdk,
        [seeded["tagged"], corrector, "missing"],
        corrected_by=seeded["tagged"],  # self-corrector is refused for that id
        dry_run=True,
    )
    statuses = {r["id"]: r["status"] for r in dry["results"]}
    assert statuses == {
        seeded["tagged"]: "refused",
        corrector: "would_invalidate",  # tagged is a live corrector for plain
        "missing": "not_found",
    }
    assert dry["would_act"] == 1
    assert _node_counts(sdk) == before
    assert _status_in_graph(sdk, corrector)["outdated"] is False

    # Per-id corrector mapping: the covered id is invalidated, the uncovered
    # one is reported refused, valid ids are never aborted by it.
    calls: list[str] = []

    def maintenance():
        calls.append("maintenance")
        assert _status_in_graph(sdk, corrector)["outdated"] is True
        return {"ok": True}

    written = B.bulk_retract(
        sdk,
        [corrector, uncovered],
        corrected_by={corrector: seeded["tagged"]},
        valid_to="2026-06-01T00:00:00+00:00",
        maintenance=maintenance,
    )
    by_id = {r["id"]: r for r in written["results"]}
    assert by_id[corrector]["status"] == "invalidated"
    assert by_id[uncovered]["status"] == "refused"
    assert "no corrected_by" in by_id[uncovered]["error"]
    assert written["acted"] == 1
    assert calls == ["maintenance"]

    state = _status_in_graph(sdk, corrector)
    assert state == {"status": "live", "outdated": True}
    edge = B._ro(
        sdk._get_proj().g,
        "MATCH (a:Point {id:$new})-[:CORRECTS]->(b:Point {id:$old}) "
        "RETURN count(*)",
        params={"new": seeded["tagged"], "old": corrector},
    )[0][0]
    assert edge == 1


def test_bulk_retract_input_validation_is_fail_closed(sdk):
    with pytest.raises(ValueError, match="must not be empty"):
        B.bulk_retract(sdk, [])
    with pytest.raises(ValueError, match="not a single string"):
        B.bulk_retract(sdk, "point-id")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="entries must be strings"):
        B.bulk_retract(sdk, [123])  # type: ignore[list-item]
    too_many = [f"id-{i}" for i in range(B.BULK_RETRACT_MAX_IDS + 1)]
    assert B.BULK_RETRACT_MAX_IDS == 1000
    with pytest.raises(ValueError, match="at most 1000"):
        B.bulk_retract(sdk, too_many)
    with pytest.raises(ValueError, match="invalidate-only"):
        B.bulk_retract(sdk, ["id"], valid_to_precision="unknown")
    with pytest.raises(ValueError, match="not a validity precision"):
        B.bulk_retract(sdk, ["id"], corrected_by="other", valid_to_precision="century")
    with pytest.raises(ValueError, match="dry_run must be a bool"):
        B.bulk_retract(sdk, ["id"], dry_run="yes")  # type: ignore[arg-type]


# ── #16949 regressions ────────────────────────────────────────────────────


def test_bulk_delete_refuses_target_the_door_resolves_to_a_different_label(sdk):
    point_id = _point(sdk, "shared id point")
    g = sdk._get_proj().g
    sdk._create_entity(
        "Event",
        point_id,
        {"eventKind": "decision", "name": "shared event", "batch_id": "shadow-event"},
        "EventRecorded",
    )
    sdk._create_entity(
        "Object",
        point_id,
        {"name": "shared object", "batch_id": "shadow-object"},
        "ObjectRegistered",
    )

    for batch_id in ("shadow-event", "shadow-object"):
        preview = B.bulk_delete(sdk, {"batch_id": batch_id}, dry_run=True)
        assert preview["counts"]["total"] == 1
        report = B.bulk_delete(
            sdk,
            {"batch_id": batch_id},
            dry_run=False,
            maintenance=lambda: pytest.fail("refused delete must not run maintenance"),
        )
        assert report["results"][0]["status"] == "refused"
        assert report["deleted"] == 0
        assert report["maintenance"] == {"called": False, "calls": 0}

    assert B._ro(
        g, "MATCH (n:Point {id:$id}) RETURN count(n)", {"id": point_id}
    )[0][0] == 1
    assert B._ro(
        g, "MATCH (n:Event {id:$id}) RETURN count(n)", {"id": point_id}
    )[0][0] == 1
    assert B._ro(
        g, "MATCH (n:Object {id:$id}) RETURN count(n)", {"id": point_id}
    )[0][0] == 1


def test_bulk_delete_duplicate_same_id_points_match_preview_and_apply(sdk):
    point_id = _point(sdk, "duplicate point one")
    g = sdk._get_proj().g
    sdk._create_point("statement", "duplicate point two", id=point_id, dedup=False)

    preview = B.bulk_delete(sdk, {"ids": [point_id]}, dry_run=True)
    assert preview["counts"]["points"] == 2
    report = B.bulk_delete(
        sdk, {"ids": [point_id]}, dry_run=False, maintenance=lambda: None
    )
    assert report["deleted"] == preview["counts"]["total"] == 2
    assert [r["status"] for r in report["results"]] == ["deleted", "deleted"]
    assert B._ro(
        g, "MATCH (n:Point {id:$id}) RETURN count(n)", {"id": point_id}
    )[0][0] == 0


def test_bulk_delete_rejects_a_duplicate_that_would_delete_an_unselected_node(sdk):
    point_id = _point(sdk, "selected duplicate")
    g = sdk._get_proj().g
    sdk._create_point(
        "statement", "unselected duplicate", id=point_id, dedup=False, batch_id="only-one"
    )
    preview = B.bulk_delete(sdk, {"batch_id": "only-one"}, dry_run=True)
    assert preview["counts"]["points"] == 1
    report = B.bulk_delete(sdk, {"batch_id": "only-one"}, dry_run=False)
    assert report["results"][0]["status"] == "refused"
    assert B._ro(
        g, "MATCH (n:Point {id:$id}) RETURN count(n)", {"id": point_id}
    )[0][0] == 2


def test_bulk_invalidate_dry_run_predicts_interleaved_corrector_terminalization(sdk):
    a = _point(sdk, "interleaved point A")
    b = _point(sdk, "interleaved point B")
    c = _point(sdk, "interleaved point C")
    mapping = {a: c, b: a}

    dry = B.bulk_retract(sdk, [a, b], corrected_by=mapping, dry_run=True)
    assert [(r["id"], r["status"]) for r in dry["results"]] == [
        (a, "would_invalidate"),
        (b, "refused"),
    ]
    assert dry["would_act"] == 1

    written = B.bulk_retract(sdk, [a, b], corrected_by=mapping, maintenance=lambda: None)
    assert [(r["id"], r["status"]) for r in written["results"]] == [
        (a, "invalidated"),
        (b, "refused"),
    ]
    assert written["acted"] == 1
    assert _status_in_graph(sdk, a)["outdated"] is True
    assert _status_in_graph(sdk, b)["outdated"] is False


def test_bulk_delete_rejects_an_empty_ids_selector(sdk):
    with pytest.raises(ValueError, match="ids must not be empty"):
        B.BulkDeleteSelector(ids=[])
    with pytest.raises(ValueError, match="ids must not be empty"):
        B.BulkDeleteSelector(ids=())
    with pytest.raises(ValueError, match="ids must not be empty"):
        B.bulk_delete(sdk, {"ids": []}, dry_run=True)


def test_bulk_invalidate_honours_a_false_door_result(sdk, monkeypatch):
    point = _point(sdk, "race miss point")
    corrector = _point(sdk, "race miss corrector")

    monkeypatch.setattr(
        sdk,
        "_invalidate_point",
        lambda point_id, corrector_id, **kw: {
            "invalidated": False,
            "id": point_id,
            "corrected_by": corrector_id,
        },
    )
    report = B.bulk_retract(
        sdk,
        [point],
        corrected_by=corrector,
        maintenance=lambda: pytest.fail("no maintenance when nothing acted"),
    )
    assert report["acted"] == 0
    assert report["status_counts"] == {"not_found": 1}
    assert report["results"][0]["status"] == "not_found"
    assert report["maintenance"] == {"called": False, "calls": 0}


def test_bulk_delete_refuses_an_entity_the_door_deletes_across_labels(sdk):
    """The entity arm of the delete door accumulates across canonical labels."""
    shared_id = "shared-object-event-id"
    sdk._create_entity(
        "Object",
        shared_id,
        {"name": "only object", "batch_id": "only-object"},
        "ObjectRegistered",
    )
    sdk._create_entity(
        "Event",
        shared_id,
        {"eventKind": "decision", "name": "only event", "batch_id": "only-event"},
        "EventRecorded",
    )
    g = sdk._get_proj().g

    report = B.bulk_delete(sdk, {"batch_id": "only-object"}, dry_run=False)
    assert report["results"][0]["status"] == "refused"
    assert report["deleted"] == 0
    assert B._ro(
        g, "MATCH (n:Object {id:$id}) RETURN count(n)", {"id": shared_id}
    )[0][0] == 1
    assert B._ro(
        g, "MATCH (n:Event {id:$id}) RETURN count(n)", {"id": shared_id}
    )[0][0] == 1

    preview = B.bulk_delete(sdk, {"ids": [shared_id]}, dry_run=True)
    both = B.bulk_delete(sdk, {"ids": [shared_id]}, dry_run=False, maintenance=lambda: None)
    assert both["deleted"] == preview["counts"]["total"] == 2


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion")
def test_sdk_bulk_wrappers_delegate_and_stay_off_mcp(sdk):
    """Public SDK doors expose bulk delete/retract; MCP stays untouched (#16915)."""
    from tortoise.tool_registry import TOOL_REGISTRY

    tool_names = {t.name for t in TOOL_REGISTRY}
    assert "tortoise_delete_knowledge" in tool_names
    for forbidden in (
        "tortoise_bulk_delete",
        "tortoise_bulk_retract",
        "tortoise_bulk_delete_knowledge",
        "tortoise_bulk_retract_knowledge",
        "bulk_delete_knowledge",
        "bulk_retract_knowledge",
    ):
        assert forbidden not in tool_names

    p1 = sdk._create_point(content="bulk sdk wrapper claim 1", kind="statement")["id"]
    p2 = sdk._create_point(content="bulk sdk wrapper claim 2", kind="statement")["id"]
    p3 = sdk._create_point(content="bulk sdk wrapper claim 3", kind="statement")["id"]

    with pytest.raises(ValueError, match="not both"):
        sdk.bulk_delete_knowledge({"ids": [p1]}, ids=[p1], dry_run=True)

    with pytest.raises(TypeError):
        sdk.bulk_delete_knowledge(ids=[p1])  # type: ignore[call-arg]

    retract_dry = sdk.bulk_retract_knowledge([p1], reason="dry check", dry_run=True)
    assert retract_dry["would_act"] == 1
    assert retract_dry["acted"] == 0

    retract_done = sdk.bulk_retract_knowledge(
        [p1], reason="cleanup", dry_run=False, maintenance=lambda: None
    )
    assert retract_done["acted"] == 1
    assert retract_done["results"][0]["status"] == "retracted"

    inv_done = sdk.bulk_retract_knowledge(
        [p2], corrected_by=p3, dry_run=False, maintenance=lambda: None
    )
    assert inv_done["acted"] == 1
    assert inv_done["results"][0]["status"] == "invalidated"

    del_dry = sdk.bulk_delete_knowledge(ids=[p1], dry_run=True)
    assert del_dry["counts"]["total"] == 1
    assert del_dry["dry_run"] is True

    del_done = sdk.bulk_delete_knowledge(
        {"ids": [p1]}, dry_run=False, maintenance=lambda: None
    )
    assert del_done["deleted"] == 1
    assert sdk.get_entity(p1) == {}
