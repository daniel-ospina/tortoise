"""#17645 — compare scheduler work to effects of an actual worker cycle."""
from __future__ import annotations

import pytest

from tortoise import consolidation_scheduler as scheduler
from tortoise import memory_consolidation as worker
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def company(tmp_path):
    sdk = TortoiseSDK(str(tmp_path / "work.db"), namespace="work17645")
    try:
        for url, kind, seconds in [
            ("https://github.test/1", "github_issue", 10),
            ("https://meeting.test/2", "meeting_transcript", 30),
        ]:
            sdk.register_source(url, kind)
            sdk.create_entity(
                "point", f"Pine API timeout is {seconds} seconds.",
                pointKind="statement", confidence=0.5, extractedFrom=url,
                props={"dedup": False},
            )
        yield sdk
    finally:
        sdk.close()


def _nands(sdk):
    return sdk._get_proj().g.ro_query(
        "MATCH (op:Point)-[:NAND]->(:Point) RETURN count(DISTINCT op)"
    ).result_set[0][0]


@pytest.mark.parametrize("failure", ["exception", "refusal", "empty"])
def test_failed_link_is_retryable_and_does_not_count_as_applied(company, monkeypatch, failure):
    def refuse(relation, *_args, **_kwargs):
        assert relation == "refutes"
        if failure == "exception":
            raise RuntimeError("write failed")
        return {"created": False} if failure == "refusal" else {}

    with monkeypatch.context() as patch:
        patch.setattr(company, "link_entities", refuse)
        result = worker.run_consolidation_cycle(company)
    assert _nands(company) == 0
    assert result["proposals_written"] == result["nands_written"] == 0
    assert result["proposals"] == result["reconciliation"]["proposals"] == []
    assert scheduler.worker_work_count(result) == 0
    assert any(a["action"] == "nand_write_failed" and a["write_error"]
               for a in result["reconciliation"]["assessments"])

    retry = worker.run_consolidation_cycle(company)
    assert _nands(company) == 1
    assert retry["nands_written"] == retry["proposals_written"] == 1
    assert scheduler.worker_work_count(retry) == 1


def test_citation_failure_does_not_erase_a_committed_operator(company, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("citation failed")

    monkeypatch.setattr(worker, "_cite_agent_source", fail)
    result = worker.run_consolidation_cycle(company)
    assert _nands(company) == 1
    assert result["nands_written"] == result["proposals_written"] == 1
    assert scheduler.worker_work_count(result) == 1
    assert any("citation failed" in a.get("write_error", "")
               for a in result["reconciliation"]["assessments"])


def test_dry_run_keeps_plans_without_writing(company):
    result = worker.run_consolidation_cycle(company, dry_run=True)
    assert result["nands_written"] == result["proposals_written"] == 1
    assert _nands(company) == 0
    assert scheduler.worker_work_count(result) == 0


def test_failed_attempt_uses_the_shared_budget(company, monkeypatch):
    for url, limit in [("https://github.test/1", 100), ("https://meeting.test/2", 250)]:
        company.create_entity(
            "point", f"Kestrel queue depth limit is {limit} messages per minute.",
            pointKind="statement", confidence=0.5, extractedFrom=url,
            props={"dedup": False},
        )
    calls = []

    def refuse(*args):
        calls.append(args)
        raise RuntimeError("refused")

    monkeypatch.setattr(company, "link_entities", refuse)
    result = worker.run_consolidation_cycle(
        company, budget=worker.ConsolidationBudget(max_proposals=1),
    )
    assert result["contradictions_found"] >= 2
    assert len(calls) == result["reconciliation"]["nand_write_failures"] == 1
    assert result["budget_capped"] is True
    assert result["proposals_written"] == scheduler.worker_work_count(result) == 0


def test_refused_structural_edge_is_not_a_proposal_write(tmp_path, monkeypatch):
    sdk = TortoiseSDK(str(tmp_path / "claim.db"), namespace="claim17645")
    try:
        sdk.create_entity("object", "Acme Billing Cloud", objectKind="product")
        sdk.create_entity(
            "point", "Acme Billing Cloud automates billing.",
            pointKind="statement", status="live", confidence=0.82,
        )
        calls = []

        def refuse(relation, *_args):
            calls.append(relation)
            return {"created": False}

        with monkeypatch.context() as patch:
            patch.setattr(sdk, "link_entities", refuse)
            result = worker.run_consolidation_cycle(sdk)
        assert calls == ["aboutObject"]
        assert result["proposals_written"] == scheduler.worker_work_count(result) == 0
        assert result["proposal_write_failures"] == 1
        retry = worker.run_consolidation_cycle(sdk)
        assert retry["proposals_written"] == scheduler.worker_work_count(retry) == 1
    finally:
        sdk.close()
