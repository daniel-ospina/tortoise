"""#16229 — expected record-only raw turns vs. real epistemic-state failures.

A record-only raw turn has no graph Point (#10017), so a successful graph state
lookup legitimately returns no row for it. That must not share a failure shape
with a graph exception or a missing statement's state (#8487). Each assertion
uses the real search path on an embedded graph with the record seam stubbed.
"""
from __future__ import annotations

import pytest

import tortoise.record_lexical as record_lexical
import tortoise.sdk as sdk_mod
from tortoise.sdk import TortoiseSDK

TENANT = ("org-16229", "graph-16229")


class _Result:
    def __init__(self, rows):
        self.result_set = rows


def _make_sdk(tmp_path, name: str, tenant=TENANT) -> TortoiseSDK:
    sdk = TortoiseSDK(db_path=str(tmp_path / f"{name}.db"),
                      namespace=f"ns_16229_{name}")
    if tenant is not None:
        sdk._bind_record_tenant(*tenant)
    return sdk


def _raw(content: str) -> dict:
    return {"content": content, "pointKind": "event", "status": "live",
            "_cache_tier": "record_only"}


def _install_record(sdk, monkeypatch, rows, props, *, allowed_tenant=TENANT):
    """Serve ``rows`` from the record and their metadata only for its tenant."""
    def searcher(entity_type, query, limit, excluded_statuses=None, *,
                 keep_numeric=False, expansion_terms=None):
        return list(rows)

    searcher.residency_reason = "residency-miss"
    searcher.residency_source = "arming:TORTOISE_RECORD_TEXT_LEG"
    searcher.residency_declaration_read = "unassessed"

    monkeypatch.setattr(sdk_mod, "_record_lexical_searcher",
                        lambda *a, **k: searcher)

    def read_hit_props(entity_type, ids, *, carried=None, timeout_ms=None):
        if carried != allowed_tenant:
            return {}
        return {pid: props[pid] for pid in ids if pid in props}

    monkeypatch.setattr(record_lexical, "_read_hit_props", read_hit_props)


def _force_state_query(monkeypatch, graph, *, result_rows=None):
    """Make the epistemic-state read raise, or return a successful empty set."""
    original = type(graph).ro_query

    def ro_query(self, cypher, *args, **kwargs):
        if "n.validFromPrecision" in cypher:
            if result_rows is None:
                raise RuntimeError("forced epistemic-state read failure")
            return _Result(result_rows)
        return original(self, cypher, *args, **kwargs)

    monkeypatch.setattr(type(graph), "ro_query", ro_query)


def _state_failure_entries(trace):
    return [e for e in trace
            if e.get("leg") == "epistemic_state"
            and e.get("reason") == "state_read_failed"
            and e.get("degraded") is True]


def test_raw_only_turns_succeed_with_order_content_truncation_and_empty_control(
        tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = _make_sdk(tmp_path, "raw_only")
    try:
        props = {"raw_a": _raw("skiff dinghy alpha"),
                 "raw_b": _raw("skiff dinghy beta")}
        _install_record(sdk, monkeypatch,
                        [("raw_b", 1.0), ("raw_a", 0.8)], props)
        status, trace, marker = {}, [], {}
        rows = sdk._tortoise_fts_query(
            "skiff dinghy", limit=10, _lexical_only=True,
            read_status_out=status, leg_trace=trace, _truncation_out=marker)
        assert [(r["id"], r["content"], r.get("residency")) for r in rows] == [
            ("raw_b", "skiff dinghy beta", "faulted-in"),
            ("raw_a", "skiff dinghy alpha", "faulted-in"),
        ]
        assert status["status"] == "available", (status, trace)
        assert not _state_failure_entries(trace)
        assert not marker["truncated"]

        cut, cut_marker = {}, {}
        first = sdk._tortoise_fts_query(
            "skiff dinghy", limit=1, _lexical_only=True,
            read_status_out=cut, _truncation_out=cut_marker)
        assert [r["id"] for r in first] == ["raw_b"]
        assert cut["status"] == "available"
        assert cut_marker["truncated"] and cut_marker.get("total_available") == 2

        # Empty store control still reports cleanly (no invented failure).
        _install_record(sdk, monkeypatch, [], {})
        empty_status, empty_trace = {}, []
        assert sdk._tortoise_fts_query(
            "nothing matches", limit=5, _lexical_only=True,
            read_status_out=empty_status, leg_trace=empty_trace) == []
        assert empty_status["status"] == "empty", (empty_status, empty_trace)
        assert not _state_failure_entries(empty_trace)
    finally:
        sdk.close()


def test_mixed_page_keeps_statement_state_and_record_only_turns(
        tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = _make_sdk(tmp_path, "mixed")
    try:
        old = sdk._create_point("statement", "skiff mixed old claim")
        new = sdk._create_point("statement", "skiff mixed replacement claim")
        sdk._supersede_point(old["id"], new["id"])
        _install_record(
            sdk, monkeypatch,
            [("raw_turn", 1.0), (old["id"], 0.8)],
            {"raw_turn": _raw("skiff mixed original turn")})
        status, trace, marker = {}, [], {}
        rows = sdk._tortoise_fts_query(
            "skiff mixed", limit=10, include_terminal=True, _lexical_only=True,
            read_status_out=status, leg_trace=trace, _truncation_out=marker)
        by_id = {r["id"]: r for r in rows}
        assert [r["id"] for r in rows] == ["raw_turn", old["id"]]
        assert by_id["raw_turn"]["content"] == "skiff mixed original turn"
        assert by_id["raw_turn"].get("residency") == "faulted-in"
        assert by_id[old["id"]]["status"] == "superseded"
        assert by_id[old["id"]]["superseded_by"]["id"] == new["id"]
        assert status["status"] == "available", (status, trace)
        assert not _state_failure_entries(trace)
        assert not marker["truncated"]
    finally:
        sdk.close()


@pytest.mark.parametrize("page_kind", ["raw", "mixed", "statement"])
def test_forced_state_lookup_exception_is_reported_on_every_page_kind(
        tmp_path, monkeypatch, page_kind):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = _make_sdk(tmp_path, f"failure_{page_kind}")
    try:
        statement = sdk._create_point("statement", "skiff forced state claim")
        props = {"raw_turn": _raw("skiff forced original turn")}
        if page_kind == "raw":
            rows = [("raw_turn", 1.0)]
        elif page_kind == "statement":
            rows = [(statement["id"], 1.0)]
        else:
            rows = [("raw_turn", 1.0), (statement["id"], 0.8)]
        _install_record(sdk, monkeypatch, rows, props)
        _force_state_query(monkeypatch, sdk._get_proj().g)

        status, trace = {}, []
        result = sdk._tortoise_fts_query(
            "skiff", limit=10, _lexical_only=True,
            read_status_out=status, leg_trace=trace)
        assert result, "a failed state lookup must not drop the hits"
        assert status["status"] == "degraded", (status, trace)
        assert _state_failure_entries(trace), trace
    finally:
        sdk.close()


def test_missing_or_inaccessible_statement_state_is_not_healthy(
        tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = _make_sdk(tmp_path, "missing_statement")
    try:
        statement = sdk._create_point("statement", "skiff must have state")
        _install_record(sdk, monkeypatch,
                        [(statement["id"], 1.0)], {})
        # Successful graph state lookup that returns no required statement row.
        _force_state_query(monkeypatch, sdk._get_proj().g, result_rows=())

        status, trace = {}, []
        rows = sdk._tortoise_fts_query(
            "skiff must have state", limit=10, _lexical_only=True,
            read_status_out=status, leg_trace=trace)
        assert [r["id"] for r in rows] == [statement["id"]]
        assert status["status"] == "degraded", (status, trace)
        assert _state_failure_entries(trace), trace
    finally:
        sdk.close()

    # An inaccessible record and absent graph cannot turn a missing statement
    # into a healthy read either.
    sdk = _make_sdk(tmp_path, "inaccessible_statement")
    try:
        _install_record(sdk, monkeypatch,
                        [("cold_statement", 1.0)], {})
        monkeypatch.setattr(
            record_lexical, "_read_hit_props",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("record down")))
        status, trace = {}, []
        rows = sdk._tortoise_fts_query(
            "skiff cold statement", limit=10, _lexical_only=True,
            read_status_out=status, leg_trace=trace)
        assert rows == []
        assert status["status"] != "available", (status, trace)
    finally:
        sdk.close()


def test_partial_state_map_does_not_hide_a_missing_statement(
        tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    from tortoise import search_engine

    sdk = _make_sdk(tmp_path, "partial_state")
    try:
        present = sdk._create_point("statement", "skiff present statement")
        missing = sdk._create_point("statement", "skiff missing statement")
        _install_record(sdk, monkeypatch,
                        [(present["id"], 1.0), (missing["id"], 0.9)], {})
        real = search_engine.fetch_point_epistemic_state

        def partial(graph, ids, **kwargs):
            outcome = kwargs.pop("outcome", None)
            state = real(graph, [present["id"]], **kwargs)
            if outcome is not None:
                outcome["executed"] = True
                outcome["failed"] = False
            return state

        monkeypatch.setattr(search_engine, "fetch_point_epistemic_state", partial)
        status, trace = {}, []
        rows = sdk._tortoise_fts_query(
            "skiff present missing", limit=10, _lexical_only=True,
            read_status_out=status, leg_trace=trace)
        assert {r["id"] for r in rows} == {present["id"], missing["id"]}
        assert status["status"] == "degraded", (status, trace)
        assert _state_failure_entries(trace), trace
    finally:
        sdk.close()


def test_record_only_turns_keep_tenant_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    props = {"raw_turn": _raw("skiff tenant secret")}
    owner = _make_sdk(tmp_path, "owner", tenant=TENANT)
    foreign = _make_sdk(tmp_path, "foreign", tenant=("org-other", "graph-other"))
    try:
        # Both searchers name the same ID; the record read is tenant-scoped, so
        # only the owning tenant's fault-in may supply its content.
        _install_record(owner, monkeypatch,
                        [("raw_turn", 1.0)], props, allowed_tenant=TENANT)
        owned_status, owned_rows = {}, None
        owned_rows = owner._tortoise_fts_query(
            "skiff tenant", limit=5, _lexical_only=True,
            read_status_out=owned_status)
        assert [(r["id"], r["content"]) for r in owned_rows] == [
            ("raw_turn", "skiff tenant secret")]
        assert owned_status["status"] == "available"

        def foreign_searcher(entity_type, query, limit, excluded_statuses=None, *,
                             keep_numeric=False, expansion_terms=None):
            return [("raw_turn", 1.0)]

        foreign_searcher.residency_reason = "residency-miss"
        foreign_searcher.residency_source = "arming:TORTOISE_RECORD_TEXT_LEG"
        foreign_searcher.residency_declaration_read = "unassessed"
        monkeypatch.setattr(sdk_mod, "_record_lexical_searcher",
                            lambda *a, **k: foreign_searcher)
        monkeypatch.setattr(
            record_lexical, "_read_hit_props",
            lambda entity_type, ids, *, carried=None, timeout_ms=None:
                {pid: props[pid] for pid in ids if pid in props}
                if carried == TENANT else {})
        foreign_status, foreign_rows = {}, None
        foreign_rows = foreign._tortoise_fts_query(
            "skiff tenant", limit=5, _lexical_only=True,
            read_status_out=foreign_status)
        assert foreign_rows == []
        assert foreign_status["status"] != "available", foreign_status
    finally:
        owner.close()
        foreign.close()


def test_state_outcome_reports_empty_success_separately_from_exception():
    from tortoise.search_engine import fetch_point_epistemic_state

    class EmptyGraph:
        def ro_query(self, *args, **kwargs):
            return _Result([])

    class BrokenGraph:
        def ro_query(self, *args, **kwargs):
            raise RuntimeError("graph state read failed")

    ok: dict = {}
    assert fetch_point_epistemic_state(EmptyGraph(), ["p"], outcome=ok) == {}
    assert ok == {"executed": True, "failed": False}

    failed: dict = {}
    assert fetch_point_epistemic_state(BrokenGraph(), ["p"], outcome=failed) == {}
    assert failed == {"executed": False, "failed": True}
