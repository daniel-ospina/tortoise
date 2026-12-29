"""Smoke tests for the LongMemEval-S external comparability runner (#1144,
axis 2). Runs offline against the committed MINI fixture with mocked reader +
judge — no dataset download, no API keys, embedded FalkorDBLite.

Two resource contracts hold the "offline" claim:
  * the READER/JUDGE are mocked (``--mock``) — no provider keys, no network;
  * the DENSE (vector) leg is waived (``--skip-preflight``) on every harness
    invocation whose subject is not the dense leg itself, so the module stays
    green on an env without sentence-transformers or the cached model
    (#4718, R3 #1542 D6). Tests that ASSERT dense-leg behavior opt in via
    ``_require_embedder()`` and skip visibly when it is unavailable.

--mock is NOT a dense-leg waiver (#4718): a run without the embedder fails
closed unless ``--skip-preflight`` says so explicitly.

The full 500-question run is @pytest.mark.slow and gated on the dataset +
provider keys (never exercised in CI).
"""
from __future__ import annotations

import io
import itertools
import json
import sys
import tokenize
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.sdk import TortoiseSDK  # noqa: E402, I001, RUF100
from tortoise.models import OpenAICompatModel  # noqa: E402, RUF100
from tortoise.search_engine import reset_circuit_breakers

from tortoise import extractor_v2 as v2  # noqa: E402, I001, RUF100

from tools.longmem_eval.ingest import (  # noqa: E402, RUF100
    _session_chunks, _session_transcript, ingest_haystack,
)
from tools.longmem_eval.judge import (  # noqa: E402, RUF100
    NEAR_MISS_GRADING, AnswerGrade, LLMJudge, MockJudge, OfficialJudgeModel,
    _normalize_answer_text, _parse_judge_response, build_judge,
    classify_answer, get_anscheck_prompt, grade_label, is_abstention,
)
from tools.longmem_eval.reader import MockReader, build_reader  # noqa: E402, RUF100
from tools.longmem_eval import spend_guard  # noqa: E402, RUF100
from tools.longmem_eval import usage as lme_usage  # noqa: E402, RUF100
from tools.longmem_eval.evidence import mark_for_question  # noqa: E402, RUF100
from tools.longmem_eval.retrieve import (  # noqa: E402, RUF100
    _annotate_hits, _apply_evidence_boost, _assemble_context, _dedup_pool,
    _estimate_tokens, _is_raw_chunk, _recall_metrics, hybrid_search,
    render_context, retrieve_for_question,
)
from tools.longmem_eval.run import (
    CheckpointStaleError, _assert_python_version, _breaker_dropped_outcome,
    _print_summary, outcomes_to_report, run_evaluation, run_main,
)
from tools.longmem_eval.report import (
    _outcome_grade, compare_reports, mcnemar_exact, wilson_ci,
)

MINI = Path(__file__).parent / "fixtures" / "longmemeval_mini.json"


def _mini() -> list[dict]:
    return json.loads(MINI.read_text(encoding="utf-8"))


def _trusted_audit() -> dict:
    """A minimal TRUSTED dataset-semantics audit for programmatic
    outcomes_to_report/build_report callers (M7 #1527, E2E-3 Precondition 2
    publication gate — build_report raises without it)."""
    from tools.longmem_eval.dataset_audit import audit_dataset
    return audit_dataset([{
        "question_id": "q-audit",
        "haystack_session_ids": ["s0"],
        "answer_session_ids": ["s0"],
        "haystack_sessions": [[
            {"role": "user", "content": "x", "has_answer": True}]],
    }])


def _fresh_sdk(tmp_path) -> TortoiseSDK:
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    return TortoiseSDK(str(tmp_path / "lme.db"))


@pytest.fixture(autouse=True)
def _reset_embedding_singleton():
    """R3 (#1542, Task 5): clear the EmbeddingModel singleton before and
    after EVERY test in this module — a real model load or a failed load's
    60s negative cache cannot leak across tests (the module stays
    order-independent in the vector-enabled eval env, where
    sentence-transformers is installed)."""
    from tortoise.embeddings import EmbeddingModel
    EmbeddingModel._reset()
    yield
    EmbeddingModel._reset()


def _require_embedder():
    """Skip when the embedder is unavailable — the R3 tests that ASSERT
    dense-leg behavior (write-time coverage == 1.0, vector-leg hits) need
    sentence-transformers + the cached bge-small model. The
    embedder-present variants run where CI guarantees them; skip-if-no-
    embedder keeps the module green on any env.

    ⛔ NO `load_timeout=` OVERRIDE. This probe used to pass a literal 120 s
    bound, which DEFEATED the test lane's own bound: `tests/conftest.py` pins
    `EmbeddingModel._LOAD_TIMEOUT_S = 270.0` for exactly this reason (a cold
    model load on a loaded runner takes minutes, not seconds), and an explicit
    per-call argument overrides it. Measured on a saturated carve-out host: the
    load began, exceeded 120 s and `get()` returned `None`, so the test SKIPPED —
    and `tools/skip-guard.py` refuses an embedder-unavailable skip
    (#2573), so a required check went red on a run whose pytest had zero
    failures. Inheriting the lane's bound is what the pin is for.
    """
    from tortoise.embeddings import EmbeddingModel
    m = EmbeddingModel.get()
    if m is None:
        pytest.skip("sentence-transformers / all-MiniLM-L6-v2 cache "
                    "not available — dense-leg assertion skipped")
    return m


def _no_embedder(monkeypatch) -> None:
    """Pin the sparse-leg path: EmbeddingModel.get → None (Task 5). Uses
    monkeypatch so the classmethod is restored after the test (the autouse
    fixture only clears singleton state, not the class attribute)."""
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))


# ── Pipeline end-to-end (mocked reader + judge, embedded DB) ───────────────

def test_mini_pipeline_end_to_end_mock(tmp_path, monkeypatch):
    """Env-hermeticity (R6 #1545 + C2 #1745): a leaked TORTOISE_LME_RERANK
    must never flip this baseline regression into a rerank-on run (the R6
    gate default is fail-safe OFF, but the guard pins it); the same for
    TORTOISE_LME_EVIDENCE_BOOST (#1745)."""
    monkeypatch.delenv("TORTOISE_LME_RERANK", raising=False)
    monkeypatch.delenv("TORTOISE_LME_EVIDENCE_BOOST", raising=False)
    # #1626: the mock pipeline still runs write-time embeddings (dense leg) —
    # without the embedder, retrieval degrades and IE accuracy drops to 0.
    # Skip gracefully where the embedder is unavailable (CI without the HF
    # cache) instead of failing the accuracy assertions.
    _require_embedder()
    instances = _mini()
    assert len(instances) == 5
    # #8486: a judge on a NAMED endpoint must leave that endpoint in the report
    # (the receipt must not be able to disagree with the judge that graded).
    judge = MockJudge()
    judge.provider = "deepseek"
    outcomes, report = run_evaluation(
        instances, reader=MockReader(), judge=judge,
        ks=(5, 10, 20), top_k=20, split="s", work_dir=str(tmp_path),
    )
    assert len(outcomes) == 5
    assert report["n_questions"] == 5
    assert report["split"] == "s"

    acc = report["accuracy"]
    # IE + MSR + KU evidence is retrievable + answer-bearing → all three pass
    # (TR is date-derived and AB is evidence-less; both honestly score 0 in
    # the mock mode).
    assert acc["overall"] >= 0.4
    assert acc["per_category"]["Information Extraction"]["accuracy"] == 1.0
    assert acc["per_category"]["Multi-Session Reasoning"]["accuracy"] == 1.0
    assert acc["per_category"]["Knowledge Updates"]["accuracy"] == 1.0
    assert acc["per_category"]["Abstention"]["n"] == 1
    assert acc["abstention"] == 0.0  # mock reader cannot abstain — honest

    # Retrieval actually delivered the evidence sessions.
    ret = report["retrieval"]
    assert ret["session_recall@k"]["5"] >= 0.6
    assert ret["session_recall@k"]["10"] >= 0.6
    assert ret["context_tokens_mean"] > 0
    assert ret["context_point_count_mean"] > 0
    # C4 (#1745): the reader-surface evidence metric is reported and the
    # pool->context drop is small on the mini fixture (evidence in pool
    # also reaches the reader context).
    assert "reader_evidence@k" in ret

    # Task 0 (#1745): ranked ids + evidence-turn matches populated for
    # every outcome (the pilot's context composition was 0/50
    # reconstructable); the evidence-boost block rides the outcome (OFF by
    # default — hermeticity: the boost env is delenv'd so a leaked
    # TORTOISE_LME_EVIDENCE_BOOST cannot flip this baseline).
    all_outcomes = report["outcomes"]
    assert all_outcomes
    for o in all_outcomes:
        assert o.get("ranked_ids")
        assert isinstance(o.get("evidence_turn_matches"), list)
        assert (o.get("evidence_boost") or {}).get("applied") is not True
        assert "reader_evidence@k" in o

    # Full methodology provenance (design-locked axis 2).
    m = report["methodology"]
    assert m["reader_model"] == "mock-reader"
    assert m["judge_model"] == "mock-judge"
    # #8486: the resolved judge endpoint rides the methodology (additive, like
    # reader_provider) — the id alone cannot show WHICH endpoint graded.
    assert m["judge_provider"] == "deepseek"
    assert m["extraction_approach"]
    assert m["git_sha"]
    assert m["run_at_utc"]
    assert m["k_values"] == [5, 10, 20]

    # M4 (#1524, D5): the integrity block — deterministic mode → valid,
    # zero invalid_rate, empty census (the E2E-2 offline analog).
    integ = report["integrity"]
    assert integ["valid"] is True
    assert integ["invalid_rate"] == 0.0
    assert integ["n_valid"] == 5
    assert integ["n_invalid"] == 0
    assert integ["n_failed"] == 0
    assert integ["error_census"] == {}


def test_outcomes_to_report_golden_shape():
    """Golden report-shape pin (M1/S22, issue #1522 + M7 #1527 contract
    extension): outcomes_to_report returns a dict with the full published key
    set. Regression guard — commit 4acb47d4 absorbed the build_report(...)
    return into reader_prompt_source as dead code, making outcomes_to_report
    (...) implicitly return None; the restore (2f7c3df8) is pinned here so the
    report contract (E2E-2: report is a real dict) cannot silently regress.

    M7 #1527 (Gate 4 — intentional contract change): the pinned key set now
    includes the self-explanatory-report keys (integrity / leg_mix /
    pool_size / evidence / latency_ms.ingest) and the Layer-1 outcome
    projection gains valid / error_classes / leg_mix / leg_mix@k / pool_size /
    evidence_written / evidence_retrieved@k / ingest_latency_ms."""
    outcomes = [{
        "question_id": "q-golden-1",
        "question_type": "single-session-user",
        "question_date": "2024-01-15",
        "label": True,
        "hypothesis": "golden hypothesis",
        "session_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "turn_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "evidence_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "n_ingest_errors": 0,
        "ingest_error_text": None,
        # #1746 (D7): llm telemetry + recovery ride the outcome (the
        # truncated_valid readout's source).
        "llm_calls": 3,
        "llm_retries": 1,
        "llm_truncated": 0,
        "recovery": {"sanitize": 0, "repair": 0},
        "context_tokens": 120,
        "context_point_count": 3,
        "retrieval_latency_ms": 11.0,
        "reader_latency_ms": 22.0,
        "judge_latency_ms": 33.0,
        "total_ms": 66.0,
        # M7 outcome instrumentation (persisted in the Layer-1 projection).
        "valid": True,
        "error_classes": {},
        "leg_mix": {"tfidf": 3},
        "leg_mix@k": {"5": {"tfidf": 3}, "10": {"tfidf": 3},
                       "20": {"tfidf": 3}},
        "pool_size": 10,
        "evidence_written": 2,
        "evidence_retrieved@k": {"5": 1, "10": 2, "20": 2},
        "ingest_latency_ms": 12.5,
    }]
    report = outcomes_to_report(
        outcomes,
        reader_model="golden-reader",
        judge_model="golden-judge",
        # #8486: the judge endpoint is a methodology field (additive) — pinned
        # here so the forward from run.py cannot be dropped silently.
        judge_provider="deepseek",
        ks=(5, 10, 20),
        top_k=20,
        split="s",
        r1_knobs={"chunk_turns": 2, "context_token_cap": 8000,
                  "max_chunks_per_session": 2},
        # M7 publication gate + run-hygiene provenance.
        dataset_semantics_audit=_trusted_audit(),
        integrity_threshold=0.0,
        python_version="3.12.0",
        workers=1,
        dataset_fingerprint="deadbeefcafe1234",
    )
    # The regression made this None — a real dict is the whole point (E2E-2).
    assert isinstance(report, dict)
    # Top-level key set is the published report contract (M7 adds the
    # self-explanatory-report keys; #1747 adds n_excluded so the shape-
    # filter denominator shrink is observable at top level).
    assert set(report) == {
        "benchmark", "dataset", "split", "n_questions", "n_excluded",
        "accuracy", "retrieval", "latency_ms", "methodology", "failures",
        "n_failed", "outcomes", "integrity", "extraction_health",
        "leg_mix", "pool_size",
        "evidence",
    }
    assert report["benchmark"] == "LongMemEval"
    assert report["dataset"] == "xiaowu0162/longmemeval-cleaned"
    assert report["split"] == "s"
    assert report["n_questions"] == 1

    acc = report["accuracy"]
    assert acc["overall"] == 1.0
    # M8 (#1528, D3): the additive 95% Wilson CI rides beside every published
    # accuracy (overall / abstention / per_category). n=1,k=1 -> (0.207, 1.0)
    # — the standard Wilson interval, no continuity correction (the plan's
    # draft claimed [1.0, 1.0]; the pinned formula yields 0.207 lower bound).
    assert acc["ci95"] == [0.207, 1.0]
    assert acc["task_averaged"] == 1.0
    assert acc["abstention_ci95"] == [0.0, 0.0]  # no _abs outcomes -> (0,0)
    assert acc["per_category"]["Information Extraction"] == {
        "accuracy": 1.0, "n": 1, "ci95": [0.207, 1.0]}
    assert isinstance(acc["per_category"]["Information Extraction"]["ci95"],
                      list)
    assert len(acc["per_category"]["Information Extraction"]["ci95"]) == 2
    assert acc["per_type"]["single-session-user"] == {"accuracy": 1.0, "n": 1}

    ret = report["retrieval"]
    assert ret["session_recall@k"] == {"5": 1.0, "10": 1.0, "20": 1.0}
    assert ret["turn_recall@k"] == {"5": 0.5, "10": 0.5, "20": 0.5}
    assert ret["evidence_recall@k"] == {"5": 1.0, "10": 1.0, "20": 1.0}
    assert ret["chunk_evidence_recall@k"] == {"5": 0.5, "10": 0.5, "20": 0.5}
    assert ret["chunk_evidence_recall_n@k"] == {"5": 1, "10": 1, "20": 1}
    # M7 paper-aligned aggregates (non-_abs — the golden outcome is non-_abs).
    assert ret["session_recall_paper@k"] == {"5": 1.0, "10": 1.0, "20": 1.0}
    assert ret["turn_recall_paper@k"] == {"5": 0.5, "10": 0.5, "20": 0.5}
    assert ret["context_tokens_mean"] == 120.0
    assert ret["context_point_count_mean"] == 3.0

    lat = report["latency_ms"]
    assert lat["retrieval"]["mean_ms"] == 11.0
    assert lat["reader"]["mean_ms"] == 22.0
    assert lat["judge"]["mean_ms"] == 33.0
    assert lat["ingest"]["mean_ms"] == 12.5  # M7 D5: isolated write-path cost
    assert lat["total_per_question"]["mean_ms"] == 66.0

    # M7 D1: integrity block — one completed, zero invalid → valid.
    integ = report["integrity"]
    assert integ["valid"] is True
    assert integ["threshold"] == 0.0
    assert integ["n_attempted"] == 1
    assert integ["n_valid"] == 1
    assert integ["n_invalid"] == 0
    assert integ["invalid_rate"] == 0.0
    assert integ["error_census"] == {}
    assert len(integ["checks"]) == 5
    # #2134 (Task 5): the escalation readout rides integrity.escalation —
    # the golden outcome carries no escalation fields → all-zero projection.
    esc = integ["escalation"]
    assert esc["n_escalated_questions"] == 0
    assert esc["n_escalations"] == 0
    assert esc["n_escalations_recovered"] == 0
    assert esc["n_escalations_residual"] == 0
    assert esc["n_escalations_abort"] == 0
    assert esc["n_escalations_partial"] == 0
    assert esc["escalation_output_tokens_max"] == 0
    assert esc["escalation_prompt_tokens_max"] == 0
    assert esc["escalation_base_output_tokens_max"] == 0
    assert esc["escalation_base_prompt_tokens_max"] == 0
    assert esc["escalated_valid_qids"] == []
    assert esc["escalated_residual_qids"] == []

    # M7 D2/D3/D4 aggregates.
    assert report["leg_mix"]["total_counts"] == {"tfidf": 3}
    assert report["leg_mix"]["mean_share"] == {"tfidf": 1.0}
    assert report["leg_mix"]["unknown_count"] == 0
    assert report["leg_mix"]["n_questions"] == 1
    assert report["pool_size"] == {"mean": 10.0, "p50": 10.0, "p95": 10.0}
    assert report["evidence"]["written_mean"] == 2.0
    assert report["evidence"]["retrieved_mean@k"]["20"] == 2.0
    assert report["evidence"]["evidence_bearing_n"] == 1
    assert report["evidence"]["evidence_absent_n"] == 0
    assert report["evidence"]["vacuity_rate"] == 0.0

    m = report["methodology"]
    assert m["reader_model"] == "golden-reader"
    assert m["judge_model"] == "golden-judge"
    assert m["judge_provider"] == "deepseek"
    assert m["k_values"] == [5, 10, 20]
    assert m["top_k_context"] == 20
    # R1 (#1540) D7: knob provenance in the methodology
    assert m["chunk_turns"] == 2
    assert m["context_token_cap"] == 8000
    assert m["max_chunks_per_session"] == 2
    # #1414 parity hashes — produced by reader_prompt_source/JUDGE_RUBRIC_ID.
    assert m["reader_prompt_hash"]
    assert m["judge_rubric_id_hash"]
    # M7 env/audit provenance.
    assert m["python_version"] == "3.12.0"
    assert m["workers"] == 1
    assert m["dataset_fingerprint"] == "deadbeefcafe1234"
    assert m["integrity_threshold"] == 0.0
    assert m["dataset_semantics_audit"]["verdict"] == \
        "trusted-as-documented-variant"

    # Layer-1 payload projection (surface 22) is carried under extra.
    assert len(report["outcomes"]) == 1
    assert report["outcomes"][0] == {
        "question_id": "q-golden-1",
        "question_type": "single-session-user",
        "question_date": "2024-01-15",
        "label": True,
        "hypothesis": "golden hypothesis",
        "session_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        # #2516 (C1): the gold-cutoff variant's per-question fraction rides
        # the Layer-1 projection UNCONDITIONALLY (like ``breaker_open`` /
        # ``evidence_recall@k``), so a pre-feature outcome projects None —
        # absent from the RAW outcome, present (null) in the published one.
        # Pin the null: a projection that DROPS the key is the defect this
        # entry exists to prevent (w7_publish then reads n=0, n_excluded=all
        # on every real receipt while the aggregate looks right).
        "session_recall@n_gold": None,
        "turn_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "evidence_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "n_ingest_errors": 0,
        "ingest_error_text": None,
        "llm_calls": 3,
        "llm_retries": 1,
        "llm_truncated": 0,
        "recovery": {"sanitize": 0, "repair": 0},
        "context_tokens": 120,
        # M8 (#1528, D6): the projection now carries the live graph point
        # count (was present per-outcome but stripped) — the compare
        # flip-list zero-point flag consumes it.
        "context_point_count": 3,
        "retrieval_latency_ms": 11.0,
        "reader_latency_ms": 22.0,
        "judge_latency_ms": 33.0,
        "total_ms": 66.0,
        "valid": True,
        "error_classes": {},
        "leg_mix": {"tfidf": 3},
        "leg_mix@k": {"5": {"tfidf": 3}, "10": {"tfidf": 3},
                       "20": {"tfidf": 3}},
        "pool_size": 10,
        "evidence_written": 2,
        "evidence_retrieved@k": {"5": 1, "10": 2, "20": 2},
        "ingest_latency_ms": 12.5,
        # R3 (#1542) D3/D4: the projected outcome carries the dense-leg
        # keys with defaults (None / []) — pre-R3 checkpoints render
        # (flagged as lacking data) instead of KeyError.
        "points_total": None,
        "points_embedded": None,
        "embedding_coverage": None,
        "legs": [],
        # R5 (#1544): the TR-constraint surface with defaults (None/False)
        # — pre-R5 checkpoints render instead of KeyError.
        "tr_constraint": None,
        "tr_window_fallback": False,
        # #1349 vector arm: the gate's per-question metrics ride the Layer-1
        # projection (None on non-vector runs — extract_report in
        # gate_1349.py reads them from the report's outcomes).
        "ndcg@10": None,
        "p@10": None,
        "p@5": None,
        "ranked_ids": None,
        "evidence_turn_matches": None,
        # C4 (#1745): the reader-surface evidence metric + the C2 pre/post
        # ablation + the boost block ride the projection (None on golden
        # outcomes — read via o.get so pre-#1745 checkpoints render,
        # never KeyError).
        "reader_evidence@k": None,
        "ranked_ids_pre_boost": None,
        "evidence_boost": None,
        # C2 (#2518, #2513): the entity/fact-augmented key expansion arm
        # marker — o.get-based projection, None on golden outcomes (absent
        # until the outcome carries it; pre-feature checkpoints render).
        "entity_key_expansion": None,
        # C6 (#2520, #2513): the time-aware query expansion arm marker +
        # the reorder stamps — o.get-based projection, None on golden
        # outcomes (absent until the outcome carries them; pre-feature
        # checkpoints render; the golden outcome ran OFF).
        "time_aware_qe": None,
        "time_aware_stats": None,
        # C3-1 (#2519, #2567): the coverage-completeness loop arm + the §8
        # per-outcome markers — o.get-based projection, None on golden
        # outcomes (absent until the outcome carries them; pre-feature
        # checkpoints render; the golden outcome ran with the arm OFF).
        "coverage_loop": None,
        "coverage_loop_stats": None,
        # C4 (#2517/#2568, #2513): the source-session re-injection arm
        # marker + per-outcome census — o.get-based projection, None on
        # golden outcomes (absent until the outcome carries them;
        # pre-feature checkpoints render; the golden outcome ran OFF).
        "session_reinjection": None,
        "session_reinjection_stats": None,
        # C3-4 (#2570, #2519 P3): the window-reconciliation arm marker +
        # per-outcome labeled-variant census — o.get-based projection, None
        # on golden outcomes (absent from the RAW outcome until the arm runs;
        # the golden outcome ran OFF). Pinned here for the same reason as its
        # siblings: the projection is UNCONDITIONAL, so a projection that
        # DROPS these keys is the defect this entry prevents.
        "window_reconciliation": None,
        "window_reconciliation_stats": None,
        # C5 (#2521, #2513): the aggregative-check arm marker + verdict —
        # o.get-based projection, None on golden outcomes (absent until the
        # outcome carries them under the arm; pre-feature checkpoints
        # render).
        "aggregative_flag": None,
        "aggregative_verdict": None,
        # #2886: the deterministic temporal-aggregation arm marker + verdict
        # — o.get-based projection, None on golden outcomes (absent until
        # the outcome carries them under the arm; pre-feature checkpoints
        # render).
        "temporal_aggregate": None,
        "temporal_aggregate_verdict": None,
        # #1948: the reader-surface metric (points+chunks in the FULL
        # reader context) rides the projection parallel to
        # reader_evidence@k — o.get-based, None on golden outcomes.
        "reader_surface@k": None,
        # #2516 (C1, amended): the fact-grain answer-evidence leg rides the
        # projection parallel to reader_evidence@k — o.get-based, None on
        # golden outcomes (absent until an outcome carries it; pre-#2516
        # checkpoints render).
        "answer_evidence@k": None,
        "breaker_open": None,
        "dropped_reason": None,
        # #1786: o.get-based projection — the golden input outcome lacks
        # the recovery counters, so they project as None.
        "ingest_retries": None,
        "whole_question_retries": None,
        # #1785: graph-integrity gate reasons (phase-keyed) — o.get-based
        # projection, absent on golden outcomes → None (pre-change
        # checkpoints render; never a KeyError).
        "gate_reasons": None,
        "post_retrieval_reasons": None,
        # #2134 (Task 5): the escalation fields — o.get-based projection,
        # absent on golden outcomes → None (pre-#2134 checkpoints render).
        "llm_escalations": None,
        "llm_escalations_recovered": None,
        "llm_escalations_residual": None,
        "llm_escalations_abort": None,
        "llm_escalations_partial": None,
        "escalation_tokens_output_max": None,
        "escalation_tokens_prompt_max": None,
        "escalation_tokens_base_output_max": None,
        "escalation_tokens_base_prompt_max": None,
        # #2408 (Task 2): healthy-path out tokens + s4_merge ride the
        # Layer-1 projection — absent on a legacy outcome → None.
        "s2_out_tokens": None,
        "s4_out_tokens": None,
        "s4_merge": None,
    }
    assert report["failures"] == []
    assert report["n_failed"] == 0


def test_gold_cutoff_variant_survives_the_layer1_projection():
    """#2516 (C1) WIRING: the variant's per-question fraction must survive
    ``outcomes_to_report``'s Layer-1 projection and reach the publication
    layer that seals it.

    Every unit test in the diff exercises ``build_report`` DIRECTLY (which
    aggregates from its positional raw ``outcomes``) or hand-builds outcomes
    for ``w7_publish``, so all of them are blind to this seam: the projected
    list is what ``build_report`` publishes under ``extra["outcomes"]``
    (spread OVER the raw list), and ``w7_publish --report`` reads exactly
    that. With ``session_recall@n_gold`` missing from the projection
    allowlist, ``GOLD_CUTOFF_ROW`` reads ``value: None, n: 0,
    n_excluded: <all non-_abs>`` on every real run — the sealed variant can
    never register a number on the artifact it was sealed for, and nothing
    goes red. This is the assertion the per-unit tests structurally cannot
    make.

    RED mutation: drop the key from the allowlist → n collapses to 0.
    """
    from tools.longmem_eval.w7_publish import (
        GOLD_CUTOFF_ROW,
        category_variant_rows,
        variant_rows,
    )

    report = outcomes_to_report(
        [{
            "question_id": "q-spread",
            "question_type": "multi-session",
            "label": True,
            # 6 gold sessions, all retrieved: 5/6 in top-5 → the OFFICIAL
            # recall_all@5 is 0.0; 6/6 at the question's own cutoff → 1.0.
            "session_recall@k": {"5": 5 / 6, "10": 1.0, "20": 1.0},
            "session_recall@n_gold": 1.0,
            "turn_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        }],
        reader_model="r", judge_model="j", ks=(5, 10, 20), top_k=20,
        split="s", dataset_semantics_audit=_trusted_audit())
    projected = report["outcomes"][0]
    assert projected["session_recall@n_gold"] == 1.0

    rows = variant_rows(report["outcomes"])
    assert rows[GOLD_CUTOFF_ROW]["n"] == 1
    assert rows[GOLD_CUTOFF_ROW]["value"] == 1.0
    # the official row is untouched — same population, its own blinded number
    assert rows["official_recall_all@5"]["value"] == 0.0
    assert rows["official_recall_all@5"]["n"] == 1

    cat = category_variant_rows(report["outcomes"])["rows"]["multi-session"]
    assert cat["n_gold"] == 1
    assert cat["n_excluded_gold"] == 0
    assert cat[GOLD_CUTOFF_ROW] == 1.0


def test_breaker_dropped_outcome_keeps_the_variant_ineligible():
    """#2516 (C1) / #1349: a breaker-DROPPED outcome follows the SAME
    empty-gold convention as the in-band metrics it mirrors.

    The official ``session_recall@k`` is 0.0 for a gold-less question (so a
    drop is 0.0 there), but the gold-cutoff VARIANT is ``None`` in band —
    an empty denominator is not eligible, never a fabricated score. A
    hard-coded 0.0 on the drop counted a gold-less question as a MISS when
    the breaker fired and as UNMEASURED when it graded, so the variant's
    denominator tracked whether a breaker opened instead of the data.

    RED mutation: hard-code 0.0 for the variant again → the gold-less
    assertions below read n=1 / value 0.0.
    """
    from tools.longmem_eval.w7_publish import GOLD_CUTOFF_ROW, variant_rows

    gold = _breaker_dropped_outcome(
        {"question_type": "multi-session",
         "answer_session_ids": ["s1", "s2"]}, "q-gold", (5, 10))
    assert gold["breaker_open"] is True
    assert gold["session_recall@k"] == {"5": 0.0, "10": 0.0}
    # nothing was retrieved, but there WAS gold to miss → a 0.0 miss
    assert gold["session_recall@n_gold"] == 0.0
    assert variant_rows([gold])[GOLD_CUTOFF_ROW]["n"] == 1

    gold_less = _breaker_dropped_outcome(
        {"question_type": "single-session-preference"}, "q-abs", (5, 10))
    # the official convention is unchanged (0.0), the variant stays ineligible
    assert gold_less["session_recall@k"] == {"5": 0.0, "10": 0.0}
    assert gold_less["session_recall@n_gold"] is None
    rows = variant_rows([gold_less])
    assert rows[GOLD_CUTOFF_ROW]["n"] == 0
    assert rows[GOLD_CUTOFF_ROW]["n_excluded"] == 1
    assert rows[GOLD_CUTOFF_ROW]["value"] is None


def test_report_truncation_readout_warning_only():
    """#1746 (D7): a truncated-but-clean question is LISTED in
    ``integrity.truncated_valid_qids`` (warning-only — ``valid`` stays true,
    never an ``error_census`` entry); a truncated question WITH an error
    class is NOT listed (it is already recorded via the census)."""
    ok = {
        "question_id": "q-trunc-valid", "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 0,
        "ingest_error_text": None,
        "llm_calls": 3, "llm_retries": 0, "llm_truncated": 1,
        "recovery": {},
        "context_tokens": 100, "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": True, "error_classes": {},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
    }
    invalid = dict(ok)
    invalid["question_id"] = "q-trunc-invalid"
    invalid["n_ingest_errors"] = 1
    invalid["valid"] = False
    invalid["error_classes"] = {"truncated_parse_error": 1}
    report = outcomes_to_report(
        [ok, invalid], reader_model="r", judge_model="j", ks=(5,),
        top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    integ = report["integrity"]
    # the truncated-CLEAN question is listed warning-only; the truncated-
    # INVALID one is recorded via its census class, not the list.
    assert integ["truncated_valid_qids"] == ["q-trunc-valid"]
    assert integ["n_truncated_valid"] == 1
    # the invalid question's truncation IS in the census (recorded, not
    # silently lost) — the readout only lists the CLEAN truncated ones.
    assert integ["error_census"].get("truncated_parse_error") == 1
    assert integ["valid"] is True  # recoverable, within threshold 1.0
    assert integ["n_valid"] == 1
    # the truncated-valid outcome's llm fields ride the Layer-1 projection.
    pub = next(o for o in report["outcomes"]
               if o.get("question_id") == "q-trunc-valid")
    assert pub["llm_truncated"] == 1
    assert pub["valid"] is True
    # a clean question WITHOUT truncation is never listed.
    report2 = outcomes_to_report(
        [ok], reader_model="r", judge_model="j", ks=(5,), top_k=5,
        split="s", dataset_semantics_audit=_trusted_audit(),
        integrity_threshold=0.0)
    assert report2["integrity"]["truncated_valid_qids"] == ["q-trunc-valid"]
    report3 = outcomes_to_report(
        [dict(ok, llm_truncated=0)], reader_model="r", judge_model="j",
        ks=(5,), top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=0.0)
    assert report3["integrity"]["truncated_valid_qids"] == []


def test_report_escalation_readout_2134():
    """#2134 (Task 5): ``integrity.escalation`` — the ONE-SHOT escalation
    readout. An escalated-RECOVERED question (clean + truncation recovered)
    appears in BOTH truncated_valid_qids AND escalated_valid_qids (criterion
    3: never an unrecorded truncation, never a silent recovery); a residual
    question carries its fail-loud census class and grades invalid (the
    buckets name the mechanism, error_classes name the outcome). Legacy
    outcomes without the fields project an all-zero readout."""
    base = {
        "question_id": "q", "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 0,
        "ingest_error_text": None,
        "llm_calls": 4, "llm_retries": 0, "llm_truncated": 1,
        "recovery": {},
        "context_tokens": 100, "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": True, "error_classes": {},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
        # #2134 outcome fields (what run.py now emits per question).
        "llm_escalations": 1,
        "llm_escalations_recovered": 1,
        "llm_escalations_residual": 0,
        "llm_escalations_abort": 0,
        "llm_escalations_partial": 0,
        "escalation_tokens_output_max": 31800,
        "escalation_tokens_base_output_max": 16000,
    }
    rec = dict(base)
    residual = dict(base)
    residual["question_id"] = "q-residual"
    residual["llm_escalations_recovered"] = 0
    residual["llm_escalations_residual"] = 1
    residual["n_ingest_errors"] = 1
    residual["valid"] = False
    residual["error_classes"] = {"truncated_parse_error": 1}
    legacy = dict(base)
    legacy["question_id"] = "q-legacy"
    legacy["llm_truncated"] = 0  # a pre-#2134 clean outcome (no escalation)
    for k in ("llm_escalations", "llm_escalations_recovered",
              "llm_escalations_residual", "llm_escalations_abort",
              "llm_escalations_partial", "escalation_tokens_output_max",
              "escalation_tokens_base_output_max"):
        legacy.pop(k)
    report = outcomes_to_report(
        [rec, residual, legacy], reader_model="r", judge_model="j",
        ks=(5,), top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    esc = report["integrity"]["escalation"]
    assert esc["n_escalated_questions"] == 2  # legacy excluded (or 0)
    # event-level invariant: n_escalations == the 4-bucket sum (literal per
    # outcome; question-level sums here: rec 1 event + residual 1 event)
    assert esc["n_escalations"] == 2
    assert esc["n_escalations"] == (esc["n_escalations_recovered"]
                                    + esc["n_escalations_residual"]
                                    + esc["n_escalations_abort"]
                                    + esc["n_escalations_partial"])
    assert esc["n_escalations_recovered"] == 1
    assert esc["n_escalations_residual"] == 1
    assert esc["n_escalations_abort"] == 0
    assert esc["n_escalations_partial"] == 0
    # D6 marginal-cost numerator maxes (output AND prompt terms)
    assert esc["escalation_output_tokens_max"] == 31800
    assert esc["escalation_base_output_tokens_max"] == 16000
    assert esc["escalation_prompt_tokens_max"] == 0  # fixture sets output only
    assert esc["escalation_base_prompt_tokens_max"] == 0
    assert esc["escalated_valid_qids"] == ["q"]
    assert esc["escalated_residual_qids"] == ["q-residual"]
    # criterion-3 cross-read: the recovered question is ALSO in the
    # truncation warning-only list (truncated recorded, valid clean)
    assert report["integrity"]["truncated_valid_qids"] == ["q"]
    # the residual question grades invalid via its census class
    assert "truncated_parse_error" in report["integrity"]["error_census"]
    # the published outcome projection carries the new fields (o.get-based)
    pub = next(o for o in report["outcomes"]
               if o.get("question_id") == "q")
    assert pub["llm_escalations"] == 1
    leg = next(o for o in report["outcomes"]
               if o.get("question_id") == "q-legacy")
    assert leg.get("llm_escalations") is None  # legacy renders, no KeyError


def _s4_clean_outcome(qid, *, s2_tok, s4_tok, verbatim, corrected, s2_items,
                      s4_items, escalations=0):
    """Task-2 fixture: an extraction-CLEAN outcome carrying the #2408
    healthy-path fields (what run.py now emits after ingest)."""
    return {
        "question_id": qid, "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 0, "ingest_error_text": None,
        "llm_calls": 4, "llm_retries": 0, "llm_truncated": 0,
        "recovery": {},
        "context_tokens": 100, "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": True, "error_classes": {},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
        "s2_out_tokens": s2_tok, "s4_out_tokens": s4_tok,
        "s4_merge": {"s2_items": s2_items, "s4_items": s4_items,
                     "corrected_by_s4": corrected,
                     "verbatim_reemissions": verbatim},
        "llm_escalations": escalations,
    }


def test_report_s4_reemit_readout():
    """#2408 (Task 2): ``integrity.s4_reemit`` — the re-emit-tax census
    readout. Computed over extraction-CLEAN outcomes only; R_b + shares are
    div-by-zero-guarded (None); redundant tokens = the labeled token-weighted
    proxy; legacy outcomes project zero/empty; DIAGNOSTIC — a high R_b never
    flips integrity.valid."""
    # physical invariant (review B): verbatim <= corrected <= s2_items;
    # gaps = s4_items - corrected (corrected counts only S2 collisions)
    clean = _s4_clean_outcome(
        "q-clean", s2_tok=1000, s4_tok=2500,
        verbatim=8, corrected=10, s2_items=10, s4_items=14)  # 2 corr, 4 gaps
    partial = _s4_clean_outcome(
        "q-partial", s2_tok=1000, s4_tok=900,
        verbatim=3, corrected=5, s2_items=8, s4_items=10)
    partial["valid"] = False
    partial["error_classes"] = {"partial_parse": 1}
    partial["n_ingest_errors"] = 1
    escal = _s4_clean_outcome(
        "q-escal", s2_tok=31000, s4_tok=60000,
        verbatim=9, corrected=10, s2_items=10, s4_items=12, escalations=1)
    # S2-empty-but-clean: S4 added all 5 (no S2 base); r_b is degenerate
    # (s2_tok=0) but the question is a real gap-only emission
    zero_s2 = _s4_clean_outcome(
        "q-zero", s2_tok=0, s4_tok=500,
        verbatim=0, corrected=0, s2_items=0, s4_items=5)
    report = outcomes_to_report(
        [clean, partial, escal, zero_s2], reader_model="r", judge_model="j",
        ks=(5,), top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    sr = report["integrity"]["s4_reemit"]
    # the partial question is EXCLUDED (grades recoverable — a partial list
    # must never pollute the healthy measurement): only 3 clean outcomes.
    assert sr["n_clean_questions"] == 3
    # totals over the 3 clean (q-clean 1000/2500 + q-escal 31000/60000 +
    # q-zero 0/500)
    assert sr["s2_out_tokens_total"] == 32000
    assert sr["s4_out_tokens_total"] == 63000
    # r_b overall = 63000/32000 = 1.96875
    assert sr["r_b"] == round(63000 / 32000, 4)
    # r_b excluding escalation-recovered (q-clean + q-zero): 3000/1000 = 3.0
    assert sr["r_b_excl_escalated"] == 3.0
    # unchanged-share over the 3 clean: verbatim (8+9+0)=17 / s2_items
    # (10+10+0)=20 → 0.85
    assert sr["unchanged_share"] == round(17 / 20, 4)
    # composition totals + shares (value-pinned per review B):
    # corrected total 10+10+0=20; s4_items 14+12+5=31; verbatim 17
    assert sr["corrected_by_s4_total"] == 20
    assert sr["s4_items_total"] == 31
    assert sr["verbatim_reemissions_total"] == 17
    # corrections_share = (corrected - verbatim)/s4_items = 3/31 (verbatim
    # is NOT double-counted as a correction — the review-B fix)
    assert sr["corrections_share"] == round(3 / 31, 4)
    # gaps_share = (s4_items - corrected)/s4_items = 11/31
    assert sr["gaps_share"] == round(11 / 31, 4)
    # decomposition: unchanged + corrections + gaps == 1 over s4_items
    assert round(sr["corrections_share"] + sr["gaps_share"]
                 + round(17 / 31, 4), 4) == 1.0
    # redundant proxy = 2500*(8/14) + 60000*(9/12) + 500*(0/5) (clamped)
    assert sr["redundant_s4_tokens_total"] == round(
        2500 * (8 / 14) + 60000 * (9 / 12), 2)
    # proxy sanity bound: total <= s4_out_tokens_total
    assert sr["redundant_s4_tokens_total"] <= sr["s4_out_tokens_total"]
    # legacy outcomes without the fields → the block still renders (the
    # report above has none, so the s2_total of 32000 proves no KeyError)
    # DIAGNOSTIC: a high-r_b clean run still grades valid
    assert report["integrity"]["valid"] is True
    # per-question rows carry the readout source
    rows = {r["question_id"]: r for r in sr["per_question"]}
    assert rows["q-clean"]["r_b"] == 2.5
    assert rows["q-clean"]["unchanged_share"] == 0.8
    assert rows["q-clean"]["redundant_s4_tokens"] == round(2500 * 8 / 14, 2)
    # row-level zero-s2 denominator: r_b None, unchanged_share None
    assert rows["q-zero"]["r_b"] is None
    assert rows["q-zero"]["unchanged_share"] is None
    assert "q-partial" not in rows  # partial excluded from the census


def test_report_s4_reemit_s4_empty_degradation_excluded():
    """#2408 (plan-review D3 fix): an S4-empty graceful-degradation session
    (S4 emitted nothing → warning only, never an error string; s4_merge={})
    grades clean but is EXCLUDED from the census — its near-empty S4
    emission must not dilute r_b."""
    empty = _s4_clean_outcome(
        "q-s4empty", s2_tok=1000, s4_tok=60,
        verbatim=0, corrected=0, s2_items=0, s4_items=0)
    empty["s4_merge"] = {}  # the graceful-degradation shape
    normal = _s4_clean_outcome(
        "q-normal", s2_tok=1000, s4_tok=2500,
        verbatim=8, corrected=10, s2_items=10, s4_items=14)
    report = outcomes_to_report(
        [empty, normal], reader_model="r", judge_model="j",
        ks=(5,), top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    sr = report["integrity"]["s4_reemit"]
    # the S4-empty session is excluded; only q-normal enters
    assert sr["n_clean_questions"] == 1
    assert sr["s2_out_tokens_total"] == 1000
    assert sr["s4_out_tokens_total"] == 2500
    rows = {r["question_id"] for r in sr["per_question"]}
    assert rows == {"q-normal"}


def test_report_s4_reemit_legacy_renders():
    """#2408 (Task 2): a pre-#2408 outcome (no s2/s4 out-tokens, no
    s4_merge) renders an empty-but-present readout — never a KeyError."""
    base = _s4_clean_outcome("q-legacy", s2_tok=1, s4_tok=1,
                             verbatim=1, corrected=0, s2_items=1, s4_items=1)
    for k in ("s2_out_tokens", "s4_out_tokens", "s4_merge"):
        base.pop(k)
    report = outcomes_to_report(
        [base], reader_model="r", judge_model="j", ks=(5,), top_k=5,
        split="s", dataset_semantics_audit=_trusted_audit(),
        integrity_threshold=1.0)
    sr = report["integrity"]["s4_reemit"]
    assert sr["s2_out_tokens_total"] == 0
    assert sr["r_b"] is None  # 0-denominator, no div-by-zero
    # a legacy outcome (no s4_merge, no out-tokens) is EXCLUDED — nothing
    # was measured (plan-review D3 fix: only outcomes whose S4 merge ran
    # enter the census); the block still renders, never a KeyError
    assert sr["n_clean_questions"] == 0
    assert sr["per_question"] == []
    assert report["integrity"]["valid"] is True


def test_census_s1_chunk_summary_recoverable_grade():
    """#1780 (F1): the ``s1_chunk_summary`` census class co-occurs with the
    per-chunk exception-class bumps (``transient_*`` → recoverable;
    ``fatal_*`` → still hard) — a question whose S1 chunk failed
    TRANSIENTLY must grade recoverable (rate-limited), never hard.
    ``s1_chunk_summary`` is pinned in RECOVERABLE_CENSUS_CLASSES."""
    base = {
        "question_id": "q-s1-transient",
        "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 1,
        "ingest_error_text": "S1: transient chunk failure",
        "llm_calls": 3, "llm_retries": 0, "llm_truncated": 0,
        "recovery": {},
        "context_tokens": 100, "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": False,
        "error_classes": {"transient_unknown": 1, "s1_chunk_summary": 1},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
    }
    # the raw outcome grades recoverable — s1_chunk_summary must NOT flip
    # a transient chunk failure to hard.
    assert _outcome_grade(base) == "recoverable"
    # rate-limited at threshold 1.0: the run stays valid (not vetoed) ...
    report = outcomes_to_report(
        [base], reader_model="r", judge_model="j", ks=(5,), top_k=5,
        split="s", dataset_semantics_audit=_trusted_audit(),
        integrity_threshold=1.0)
    assert report["integrity"]["valid"] is True
    # ... and vetoed at the strict 0.0 threshold (the question IS invalid).
    report2 = outcomes_to_report(
        [base], reader_model="r", judge_model="j", ks=(5,), top_k=5,
        split="s", dataset_semantics_audit=_trusted_audit(),
        integrity_threshold=0.0)
    assert report2["integrity"]["valid"] is False


def test_census_equality_integration_mixed_outcomes():
    """#1746 (D9, criterion 2): on a synthetic mixed-error outcome set —
    per-question ``n_ingest_errors == sum(error_classes.values())`` and the
    report-level ``integrity.error_census`` is the exact Σ of the per-
    question error classes; ``valid`` is false exactly on questions with
    error classes."""
    base = {
        "question_id": "q", "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 0,
        "context_tokens": 100, "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": True, "error_classes": {},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
    }
    q1 = dict(base, question_id="q1")
    q2 = dict(base, question_id="q2", n_ingest_errors=2, valid=False,
              error_classes={"parse_error": 1, "s1_chunk_summary": 1},
              ingest_error_text="S2 failed: _ParseError: x")
    q3 = dict(base, question_id="q3", n_ingest_errors=1, valid=False,
              error_classes={"truncated_parse_error": 1},
              ingest_error_text="S4 failed: _ParseError: y")
    report = outcomes_to_report(
        [q1, q2, q3], reader_model="r", judge_model="j", ks=(5,),
        top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=0.0)
    for o in report["outcomes"]:
        ec = o.get("error_classes") or {}
        assert o.get("n_ingest_errors") == sum(ec.values())
        assert o.get("valid") == (sum(ec.values()) == 0)
    assert report["integrity"]["error_census"] == {
        "parse_error": 1, "s1_chunk_summary": 1,
        "truncated_parse_error": 1}
    assert report["integrity"]["n_valid"] == 1
    assert report["integrity"]["n_invalid"] == 2


def test_breaker_drop_published_outcomes_grade_clean():
    """#1747 (round-17 code review P2): the runner's published Layer-1
    projection must match what the integrity grader consumed for
    breaker_open outcomes. The raw dropped outcome (run.py breaker
    construction) carries NO valid/error_classes keys — build_report
    grades it clean (n_excluded_hard == 0, valid True) — but the
    projection's key selector materialized them as null, and a PRESENT-null
    error_classes re-grades HARD (round-10 fail-closed shape): every
    persisted vector-arm report with a breaker drop self-contradicted its
    own verdict. The projection now emits the honest clean shape
    (valid: True, error_classes: {}) for breaker_open outcomes without an
    error_classes key; a TAMPERED breaker outcome that DOES carry a hard
    census is NOT laundered — it stays in the published record and still
    vetoes via n_excluded_hard."""
    dropped = {
        "question_id": "q-drop", "question_type": "single-session-user",
        "breaker_open": True, "dropped_reason": "breaker_open",
        "label": None, "hypothesis": None,
        "session_recall@k": {"5": 0.0}, "turn_recall@k": {"5": 0.0},
        "ndcg@10": None, "p@10": None, "p@5": None,
    }
    ok = {
        "question_id": "q-ok", "question_type": "single-session-user",
        "question_date": "2024-01-15", "label": True, "hypothesis": "h",
        "session_recall@k": {"5": 1.0}, "turn_recall@k": {"5": 1.0},
        "evidence_recall@k": {"5": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5},
        "n_ingest_errors": 0, "context_tokens": 100,
        "context_point_count": 2,
        "retrieval_latency_ms": 1.0, "reader_latency_ms": 2.0,
        "judge_latency_ms": 3.0, "total_ms": 6.0,
        "valid": True, "error_classes": {},
        "leg_mix": {"tfidf": 2}, "leg_mix@k": {"5": {"tfidf": 2}},
        "pool_size": 5, "evidence_written": 1,
        "evidence_retrieved@k": {"5": 1}, "ingest_latency_ms": 1.0,
    }
    report = outcomes_to_report(
        [dropped, ok], reader_model="golden-reader", judge_model="golden-judge",
        ks=(5,), top_k=5, split="s", retriever="vector", retrieval_only=True,
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    integ = report["integrity"]
    assert integ["valid"] is True
    assert integ["n_excluded_hard"] == 0
    # the PUBLISHED outcomes re-grade clean — consistent with the verdict.
    for o in report["outcomes"]:
        assert _outcome_grade(o) == "clean"
    dropped_pub = next(o for o in report["outcomes"]
                       if o.get("breaker_open"))
    assert dropped_pub["valid"] is True
    assert dropped_pub["error_classes"] == {}
    # a TAMPERED breaker outcome carrying a hard census is NOT laundered:
    # it stays in the published record and still vetoes (n_excluded_hard).
    tampered = dict(ok)
    tampered["question_id"] = "q-tamper"
    tampered["breaker_open"] = True
    tampered["dropped_reason"] = "breaker_open"
    tampered["error_classes"] = {"fatal_402_billing": 1}
    report2 = outcomes_to_report(
        [tampered, ok], reader_model="golden-reader",
        judge_model="golden-judge", ks=(5,), top_k=5, split="s",
        retriever="vector", retrieval_only=True,
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    assert report2["integrity"]["valid"] is False
    assert report2["integrity"]["n_excluded_hard"] == 1
    tampered_pub = next(o for o in report2["outcomes"]
                        if o.get("breaker_open"))
    assert tampered_pub["error_classes"] == {"fatal_402_billing": 1}
    assert _outcome_grade(tampered_pub) == "hard"
    # round-17 review-fix: a tampered breaker outcome carrying a PRESENT
    # valid flag (valid: False, no error_classes — an empty-census hard
    # grade) is NOT laundered to valid: True either — the clean-shape
    # override requires NEITHER key present on the raw outcome.
    tampered_v = dict(ok)
    tampered_v["question_id"] = "q-tamper-v"
    del tampered_v["error_classes"]
    tampered_v["valid"] = False
    tampered_v["breaker_open"] = True
    tampered_v["dropped_reason"] = "breaker_open"
    report3 = outcomes_to_report(
        [tampered_v, ok], reader_model="golden-reader",
        judge_model="golden-judge", ks=(5,), top_k=5, split="s",
        retriever="vector", retrieval_only=True,
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    assert report3["integrity"]["valid"] is False
    assert report3["integrity"]["n_excluded_hard"] == 1
    tampered_v_pub = next(o for o in report3["outcomes"]
                          if o.get("breaker_open"))
    assert tampered_v_pub["valid"] is False
    assert _outcome_grade(tampered_v_pub) == "hard"  # published == graded
    # round-17 review-fix (P3 hybrids): one-key-present breaker shapes whose
    # RAW grade is clean are published clean too — the override keys off the
    # raw grade (published == graded, exactly), never a stale key-presence
    # rule. (valid present, error_classes absent; and error_classes
    # present, valid absent.)
    hybrid_a = dict(ok)
    hybrid_a["question_id"] = "q-hybrid-a"
    del hybrid_a["error_classes"]
    hybrid_a["valid"] = True
    hybrid_a["breaker_open"] = True
    hybrid_a["dropped_reason"] = "breaker_open"
    hybrid_b = dict(ok)
    hybrid_b["question_id"] = "q-hybrid-b"
    del hybrid_b["valid"]
    hybrid_b["breaker_open"] = True
    hybrid_b["dropped_reason"] = "breaker_open"
    report4 = outcomes_to_report(
        [hybrid_a, hybrid_b, ok], reader_model="golden-reader",
        judge_model="golden-judge", ks=(5,), top_k=5, split="s",
        retriever="vector", retrieval_only=True,
        dataset_semantics_audit=_trusted_audit(), integrity_threshold=1.0)
    assert report4["integrity"]["valid"] is True
    assert report4["integrity"]["n_excluded_hard"] == 0
    for o in report4["outcomes"]:
        if o.get("breaker_open"):
            assert o["valid"] is True
            assert o["error_classes"] == {}
            assert _outcome_grade(o) == "clean"


def test_cli_smoke(tmp_path):
    """CLI entry (python -m tools.longmem_eval.run) with mini + mock."""
    out = tmp_path / "report.json"
    report = run_main([
        "--data", str(MINI), "--limit", "5", "--split", "s",
        "--mock", "--skip-preflight", "--output", str(out),
    ])
    assert out.is_file()
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["n_questions"] == 5
    assert saved["accuracy"]["overall"] == report["accuracy"]["overall"]


# ── Ingestion structure ────────────────────────────────────────────────────

def test_ingestion_creates_session_turn_raw_structure(tmp_path):
    """R1 (#1540): the whole-session :raw blob is replaced by turn-granular
    raw chunks — ``lme:{qid}:s{si}:c{ci}`` windows of ``chunk_turns`` turns
    (union of chunks == the full session)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _mini()[0]  # mini_ie_user_001: 2 sessions × 3 turns
        stats = ingest_haystack(sdk, q, chunk_turns=2)
        assert stats["sessions"] == 2
        assert stats["turns"] == 6
        assert stats["evidence_turns"] == 1
        # 2 sessions × windows [t0,t1]+[t2] at chunk_turns=2
        assert stats["chunks"] == 4
        # evidence_points counts marked extracted (non-chunk) points only
        # (D5): the deterministic leg's chunks stay UNMARKED (D3).
        assert stats["evidence_points"] == 1  # the single evidence turn

        proj = sdk._get_proj()
        rows = proj.g.query("MATCH (s:Session) RETURN count(s)").result_set
        assert rows[0][0] == 2
        rows = proj.g.query(
            "MATCH (p:Point {pointKind:'event'}) RETURN count(p)").result_set
        assert rows[0][0] == 6
        rows = proj.g.query(
            "MATCH (p:Point {pointKind:'session-transcript'}) RETURN count(p)"
        ).result_set
        assert rows[0][0] == 4
        # the :raw id is retired — no point id ends with :raw
        rows = proj.g.query(
            "MATCH (p:Point) WHERE p.id CONTAINS ':raw' RETURN count(p)"
        ).result_set
        assert rows[0][0] == 0
        # evidence turn carries has_answer=true (turn-level recall source);
        # deterministic chunks stay UNMARKED (D3) — 1 marked point total
        rows = proj.g.query(
            "MATCH (p:Point {has_answer:true}) RETURN count(p)").result_set
        assert rows[0][0] == 1
        # deterministic ids, session linkage: 3 turns + 2 chunks
        rows = proj.g.query(
            "MATCH (s:Session {id:'lme:mini_ie_user_001:s1'})-[:CONTAINS]->"
            "(t:Point) RETURN count(t)").result_set
        assert rows[0][0] == 5
        # chunk props: lme_chunk_index ∈ {0,1}, lme_chunk_turns = the ACTUAL
        # window lengths ([2, 1] — the remainder window carries 1)
        props = {}
        for ci in (0, 1):
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) RETURN p.lme_chunk_index, "
                "p.lme_chunk_turns, coalesce(p.has_answer, false)",
                params={"id": f"lme:mini_ie_user_001:s1:c{ci}"}).result_set
            assert rows, f"chunk c{ci} missing"
            idx, turns, marked = rows[0]
            assert idx == ci
            props[idx] = turns
            assert marked is False  # D3: deterministic chunks unmarked
        assert props == {0: 2, 1: 1}
        # the evidence turn (s1 t2) is contained in a chunk (c1)
        rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.content",
            params={"id": "lme:mini_ie_user_001:s1:c1"}).result_set
        assert "My favorite board game is Catan" in rows[0][0]
    finally:
        sdk.close()


def test_ingestion_idempotent(tmp_path):
    """Re-ingest over the same fresh graph is a no-op: no double-write, and
    ``stats["chunks"]`` reports chunks WRITTEN this run (post-guard, V1
    #1540) — 0 on re-ingest, matching the graph's 0 new chunks (a fresh
    single ingest reports the full graph state)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _mini()[1]  # multi-session question: 2 sessions × 3 turns
        stats1 = ingest_haystack(sdk, q, chunk_turns=2)
        assert stats1["chunks"] == 4  # fresh ingest == graph state
        stats2 = ingest_haystack(sdk, q, chunk_turns=2)
        assert stats2["chunks"] == 0  # nothing written on re-ingest
        proj = sdk._get_proj()
        rows = proj.g.query("MATCH (p:Point) RETURN count(p)").result_set
        # 2 sessions × (3 turns + 2 chunks)
        assert rows[0][0] == 10
    finally:
        sdk.close()


def test_ingestion_chunk_window_boundaries(tmp_path):
    """BVA on window boundaries (R1 #1540): 1-turn, exact-multiple,
    remainder-window and empty sessions."""
    sdk = _fresh_sdk(tmp_path)
    try:
        # 1-turn session at chunk_turns=2 → 1 chunk
        q1 = {"question_id": "bva1", "haystack_sessions": [
            [{"role": "user", "content": "a", "has_answer": True}]]}
        assert ingest_haystack(sdk, q1, chunk_turns=2)["chunks"] == 1
        # 2-turn session at chunk_turns=2 → 1 chunk (exact multiple)
        q2 = {"question_id": "bva2", "haystack_sessions": [
            [{"role": "user", "content": "a"},
             {"role": "user", "content": "b"}]]}
        assert ingest_haystack(sdk, q2, chunk_turns=2)["chunks"] == 1
        # 5-turn session → 3 chunks: [0,1], [2,3], [4]
        q3 = {"question_id": "bva3", "haystack_sessions": [
            [{"role": "user", "content": f"t{i}"} for i in range(5)]]}
        assert ingest_haystack(sdk, q3, chunk_turns=2)["chunks"] == 3
        # empty session → 0 chunks, no exception
        q4 = {"question_id": "bva4", "haystack_sessions": [[]]}
        assert ingest_haystack(sdk, q4, chunk_turns=2)["chunks"] == 0
    finally:
        sdk.close()


# ── R5 (#1544): session dates on points + dated timeline Events ────────────

def test_ingest_writes_dated_session_events(tmp_path):
    """R5 D3: one dated ``lmeHaystackSession`` :Event per dated haystack
    session — ``startedAt == haystack_dates[si]``, ``sessionId == dataset
    sid`` (session_recall@k keys on h["session_id"]), ``lme_session_index``
    for the date annotation, and an ``aboutSession`` edge to the Session
    node. mini_ie_user_001 has 2 dated sessions (2025-06-10 / 2025-06-14)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        ingest_haystack(sdk, q)
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (e:Event {eventKind:'lmeHaystackSession'}) "
            "RETURN e.eventId, e.startedAt, e.sessionId, e.lme_session_index "
            "ORDER BY e.lme_session_index").result_set
        assert [(r[1], r[2], r[3]) for r in rows] == [
            ("2025-06-10", "mini-s0", 0), ("2025-06-14", "mini-s1", 1)]
        # aboutSession edges exist (event → Session)
        n = proj.g.query(
            "MATCH (e:Event {eventKind:'lmeHaystackSession'})"
            "-[:aboutSession]->(s:Session) "
            "RETURN count(*)").result_set[0][0]
        assert n == 2
        # endedAt mirrors startedAt (the dated timeline surface)
        rows = proj.g.query(
            "MATCH (e:Event {eventKind:'lmeHaystackSession'}) "
            "RETURN e.startedAt, e.endedAt").result_set
        assert all(s == e for s, e in rows)
    finally:
        sdk.close()


def test_ingest_undated_session_gets_no_timeline_event(tmp_path):
    """R5 D3 negative: an undated session (empty haystack_dates entry)
    produces NO timeline event — honest absence (a dated event with a fake
    date would be a false date-answer vector). Points still get the explicit
    sentinel createdAt (deterministic-oldest → recency 0.0, never the
    server default now)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = {"question_id": "undated", "haystack_dates": [""],
             "haystack_session_ids": ["s-ud"],
             "haystack_sessions": [[{"role": "user", "content": "hi"}]]}
        ingest_haystack(sdk, q)
        proj = sdk._get_proj()
        n = proj.g.query(
            "MATCH (e:Event {eventKind:'lmeHaystackSession'}) RETURN count(*)"
        ).result_set[0][0]
        assert n == 0
        rows = proj.g.query(
            "MATCH (p:Point) RETURN p.createdAt").result_set
        assert all(r[0] == "1970-01-01T00:00:00Z" for r in rows)
    finally:
        sdk.close()


def test_ingest_points_carry_session_date_as_created_at(tmp_path):
    """R5 D3: turn + raw-chunk points carry the session date as their
    creation-time prop (``createdAt`` — the stored key the engine's
    recency re-rank queries). mini_tr_003 has one dated session
    (2025-06-10)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point) WHERE p.lme_question_id = 'mini_tr_003' "
            "RETURN p.createdAt, p.lme_session_index").result_set
        assert all(r[0] == "2025-06-10" for r in rows)  # single dated session
    finally:
        sdk.close()


# ── R5 (#1544): TR union pool (point + event) + event annotation ───────────

def test_hybrid_search_tr_union_includes_events(tmp_path):
    """R5 D4: ``hybrid_search(entity_types=("point", "event"))`` merges
    event hits into the pool — each hit carries ``scores.rrf`` (comparable
    across the two calls — same k constant, same leg structure) and the
    merge is deterministic (RRF desc, id tiebreak). The retrievable event
    here is created inline with a ``subject`` (the engine fetches
    ``n.subject`` as event content) — the deterministic timeline events
    (name-only) prove the graph surface, not retrieval."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        sdk._create_event("adopted dog", "core:occurrence",
                         subject="Ava adopted a dog last week",
                         sessionId="mini-s0", lme_question_id="mini_tr_003",
                         lme_session_index=0, startedAt="2025-06-10",
                         is_episodic=True)
        hits = hybrid_search(sdk, q["question"], limit=20,
                             entity_types=("point", "event"),
                             recency_fields={"point": "createdAt",
                                             "event": "startedAt"},
                             recency_boost=0.5)
        # the event hit surfaced with a comparable rrf score
        ev_hits = [h for h in hits
                   if h.get("point_kind") == "core:occurrence"]
        assert ev_hits
        for h in hits:
            assert (h.get("scores") or {}).get("rrf") is not None
        # deterministic merge: rrf desc, then id
        rrf = [((h.get("scores") or {}).get("rrf") or 0.0, h["id"])
               for h in hits]
        assert rrf == sorted(rrf, key=lambda t: (-t[0], t[1]))
    finally:
        sdk.close()


def test_hybrid_search_default_stays_points_only(tmp_path):
    """R5 D4 regression: the default ``entity_types=("point",)`` path is
    unchanged — an event in the graph does NOT join the pool unless the
    caller opts in (baseline isolation, M8)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        sdk._create_event("adopted dog", "core:occurrence",
                         subject="Ava adopted a dog last week",
                         sessionId="mini-s0", lme_question_id="mini_tr_003",
                         lme_session_index=0, startedAt="2025-06-10",
                         is_episodic=True)
        hits = hybrid_search(sdk, q["question"], limit=20)
        kinds = {h.get("point_kind") for h in hits}
        assert kinds and "core:occurrence" not in kinds
    finally:
        sdk.close()


def test_annotate_hits_resolves_event_session_linkage(tmp_path):
    """R5 D8: ``event_props_for_hits`` resolves an event id to its session
    linkage (sessionId → session_id, lme_session_index) and ``_annotate_hits``
    maps it to the dataset's haystack_dates — the same session_date
    annotation path as points. ``has_answer`` stays False (evidence marking
    is point-level)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        from tools.longmem_eval.ingest import event_props_for_hits
        from tools.longmem_eval.retrieve import _annotate_hits
        proj = sdk._get_proj()
        ev = proj.g.query(
            "MATCH (e:Event {eventKind:'lmeHaystackSession'}) "
            "RETURN e.eventId").result_set
        eid = ev[0][0]
        props = event_props_for_hits(proj, [eid])
        assert props[eid]["lme_session_index"] == 0
        assert props[eid]["session_id"] == "mini-s0"
        assert props[eid]["has_answer"] is False
        ann = _annotate_hits([{"id": eid, "content": "x",
                               "match_source": "rrf"}],
                             props, q["haystack_dates"])
        assert ann[0]["session_date"] == "2025-06-10"
    finally:
        sdk.close()


# ── R5 (#1544): TR wiring — union pool, window filter, time-ascending ──────

def _tr_question(two_sessions: bool = True) -> dict:
    """A TR-shaped question with one/two dated sessions (the mini fixture's
    TR question has a single session; the ordering/window tests need two)."""
    base = {
        "question_id": "mini_tr_tmp",
        "question_type": "temporal-reasoning",
        "question": "How many days ago did Ava tell you she adopted a dog?",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["s0", "s1"],
        "haystack_dates": ["2025-06-10", "2025-06-14"],
        "haystack_sessions": [
            [{"role": "user", "content": "I adopted a dog last week.",
              "has_answer": True}],
            [{"role": "user", "content": "I got a new job."}],
        ],
        "answer_session_ids": ["s0"],
    }
    if not two_sessions:
        base["haystack_session_ids"] = ["s0"]
        base["haystack_dates"] = ["2025-06-10"]
        base["haystack_sessions"] = base["haystack_sessions"][:1]
    return base


def test_tr_question_uses_tr_top_k_and_events_pool(tmp_path):
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        # a retrievable event (subject content matching the question) —
        # proves the TR union pool carries event hits (E2E-4's "no
        # point-only filter")
        sdk._create_event("adopted dog", "core:occurrence",
                         subject="Ava adopted a dog last week",
                         sessionId="mini-s0", lme_question_id="mini_tr_003",
                         lme_session_index=0, startedAt="2025-06-10",
                         is_episodic=True)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    tr_top_k=12, tr_date_weight=0.5)
        assert ret["context_point_count"] <= 12          # TR cap (20→12)
        # union pool engaged: the event hit joined the pool
        assert any(h.get("point_kind") == "core:occurrence"
                   for h in ret["hits"])
        assert ret["context_tokens"] > 0
        # TR questions surface the detected constraint kind
        assert ret["tr_constraint"] == "ordering"
        assert ret["tr_window_fallback"] is False
    finally:
        sdk.close()


def test_tr_context_renders_time_ascending(tmp_path):
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20,
                                    tr_top_k=12)
        # the READER's context is time-ascending (D6) — dated hits sorted
        # by session_date, undated last; the pool (ret["hits"]) keeps
        # retrieval order (recall measures retrieval, not rendering).
        ctx_dates = [h["session_date"] for h in ret["context_points"]
                     if h["session_date"]]
        assert ctx_dates == sorted(ctx_dates)
        assert ctx_dates  # both dated sessions present in context
    finally:
        sdk.close()


def test_tr_context_keeps_item_cap(tmp_path):
    """S28 (C1 #1745): TR questions keep the pinned ``tr_top_k``=12 item
    cap even with a generous ``context_item_cap`` + budget walk — R5's
    transcript-flood control is never silently undone by the C1 interleave."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        q["haystack_sessions"] = [
            [{"role": "user",
              "content": f"planning detail {i} about the upcoming trip",
              "has_answer": i == 5} for i in range(10)],
            [{"role": "user", "content": f"work meeting note {i}",
              "has_answer": False} for i in range(10)],
        ]
        ingest_haystack(sdk, q, chunk_turns=1)  # 10 chunks/session
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20,
                                    tr_top_k=12, context_item_cap=40)
        assert ret["context_point_count"] <= 12          # TR cap (12)
        assert ret["context_point_count"] > 0
        assert ret["context_tokens"] > 0
        # the pool is NOT capped at 12 (only the reader context is)
        assert len(ret["hits"]) >= 12
    finally:
        sdk.close()


def test_tr_window_and_ceiling_combined(tmp_path):
    """S28 (C1 #1745): the TR time-window filter + the tr_top_k item
    ceiling coexist with the C1 budget walk — an out-of-window session is
    filtered before truncation and the reader context stays <= tr_top_k."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        q["question"] = "What did Ava do 10 days ago?"
        q["haystack_dates"] = ["2025-06-10", "2025-06-01"]
        q["haystack_sessions"] = [
            [{"role": "user",
              "content": f"in-window planning detail {i}",
              "has_answer": i == 5} for i in range(10)],
            [{"role": "user", "content": f"old note {i}",
              "has_answer": False} for i in range(10)],
        ]
        ingest_haystack(sdk, q, chunk_turns=1)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20,
                                    tr_top_k=12, context_item_cap=40)
        assert ret["tr_constraint"] == "recency"
        assert ret["tr_window_fallback"] is False
        assert ret["context_point_count"] <= 12
        # only the in-window session (2025-06-10) survives the filter
        pool_dates = {h["session_date"] for h in ret["hits"]
                      if h["session_date"]}
        assert pool_dates == {"2025-06-10"}
    finally:
        sdk.close()


def test_non_tr_question_path_unchanged(tmp_path, monkeypatch):
    """R5 regression: a non-TR question ignores every TR knob — points-only
    pool, top_k 20 (not TR-capped), RRF order, no constraint surface."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    tr_top_k=12, tr_date_weight=0.5)
        assert ret["tr_constraint"] is None
        assert ret["tr_window_fallback"] is False
        assert ret["context_point_count"] <= 20  # not TR-capped
        # points-only pool: no event kind anywhere in the hits
        kinds = {h.get("point_kind") for h in ret["hits"]}
        assert "lmeHaystackSession" not in kinds
    finally:
        sdk.close()


def test_tr_window_filter_excludes_out_of_window_session(tmp_path):
    """R5 D5: a numeric recency bound hard-filters the pool to the
    in-window sessions BEFORE truncation — session_recall@k measures the
    in-window pool. s1 (2025-06-01) is outside [2025-06-05, 2025-06-15]."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        q["question"] = "What did Ava do 10 days ago?"
        q["haystack_dates"] = ["2025-06-10", "2025-06-01"]
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20, tr_top_k=12)
        assert ret["tr_constraint"] == "recency"
        assert ret["tr_window_fallback"] is False
        pool_dates = {h["session_date"] for h in ret["hits"]
                      if h["session_date"]}
        assert pool_dates == {"2025-06-10"}  # only the in-window session
    finally:
        sdk.close()


def test_tr_window_filter_falls_back_when_starved(tmp_path):
    """R5 D5 defensive rule: when the filter would empty the dated pool
    (no in-window hits), the unfiltered pool is kept — the reader is never
    starved into abstention — recorded as ``tr_window_fallback: true``."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        q["question"] = "What did Ava do 3 days ago?"
        q["haystack_dates"] = ["2025-06-10", "2025-06-01"]
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20, tr_top_k=12)
        assert ret["tr_constraint"] == "recency"
        assert ret["tr_window_fallback"] is True
        assert len(ret["hits"]) > 0  # unfiltered pool retained
    finally:
        sdk.close()


def test_tr_window_applies_on_the_producers_slash_date_shape(tmp_path):
    """#9182 criterion (b), END-TO-END — the window APPLIES on the real
    producer date shape, at the CALLER's branch (where ``tr_window_fallback``
    is actually set).

    The seam-level pin lives in
    ``tests/longmem_eval/test_9182_tr_window_producer_shape.py`` and, by its
    own docstring, cannot notice a change in the caller; that module is also
    the NON-GATING lane (`tests/longmem_eval/**`, owner decision 2026-10-27),
    so the pin that actually gates a merge has to live here — next to the two
    ISO marker pins above, and reaching the same marker.

    No frozen dataset is needed: ``tools/longmem_eval/ingest.py`` copies
    ``haystack_dates[si]`` verbatim into the session's recorded date, so slash
    strings flow through the real ingest/retrieve path untouched.

    Pre-fix this reddens on the OTHER side of the seam: the recency branch ran
    ``strptime(question_date[:10], "%Y-%m-%d")``, which raises on
    ``2025/06/15 (Sun) 12:00`` → ``_apply_time_window`` returned ``[]`` →
    ``tr_window_fallback`` True and the out-of-window 2025-06-01 session
    stayed in the pool.
    """
    sdk = _fresh_sdk(tmp_path)
    try:
        q = _tr_question(two_sessions=True)
        q["question"] = "What did Ava do 10 days ago?"
        q["question_date"] = "2025/06/15 (Sun) 12:00"
        q["haystack_dates"] = ["2025/06/10 (Tue) 10:00",
                              "2025/06/01 (Sun) 09:00"]
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20, tr_top_k=12)
        assert ret["tr_constraint"] == "recency"
        assert ret["tr_window_fallback"] is False, (
            "the window must APPLY on the producer's slash date shape, not "
            "fall back to the unfiltered pool")
        pool_dates = {h["session_date"] for h in ret["hits"]
                      if h["session_date"]}
        assert pool_dates == {"2025/06/10 (Tue) 10:00"}  # 06-01 is outside
    finally:
        sdk.close()


def test_session_chunks_union_equals_full_transcript(tmp_path):
    """Owner invariant (R1 #1540): the union of a session's chunk contents
    == the full verbatim session transcript — extraction never replaces
    verbatim evidence."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        ingest_haystack(sdk, q, chunk_turns=2)
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (s:Session {id:$id})-[:CONTAINS]->"
            "(p:Point {pointKind:'session-transcript'}) RETURN p.id ORDER BY p.id",
            params={"id": "lme:mini_ie_user_001:s1"}).result_set
        ids = sorted(r[0] for r in rows)
        assert ids == ["lme:mini_ie_user_001:s1:c0", "lme:mini_ie_user_001:s1:c1"]
        texts = []
        for pid in ids:
            r = proj.g.query("MATCH (p:Point {id:$id}) RETURN p.content",
                             params={"id": pid}).result_set
            texts.append(r[0][0])
        session = q["haystack_sessions"][1]
        assert "\n".join(texts) == _session_transcript(session)
        # the chunker itself is boundary-honest too
        windows = _session_chunks(session, 2)
        assert "\n".join(t for _, t, _ in windows) == _session_transcript(session)
    finally:
        sdk.close()


def test_chunk_turns_validation():
    """chunk_turns ∈ {0, -1} raises ValueError (a 0/negative value would
    silently delete the verbatim leg — the owner invariant)."""
    session = [{"role": "user", "content": "a"}]
    with pytest.raises(ValueError, match="chunk_turns"):
        _session_chunks(session, 0)
    with pytest.raises(ValueError, match="chunk_turns"):
        _session_chunks(session, -1)


# ── Retrieval recall ───────────────────────────────────────────────────────

def test_retrieval_recalls_evidence_session(tmp_path, monkeypatch):
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        # R3 (#1542) Task 5: pinned to the sparse leg — this test asserts
        # the TF-IDF path deterministically regardless of the dev env's
        # embedder state (a vector reorder could drive recall@5 to 0.0, not
        # a floor; the vector leg owns its own tests).
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        # Embedded mode degrades to TF-IDF; the evidence session's terms
        # overlap the question → both recalls hit 1.0 at k=5.
        assert ret["session_recall@k"]["5"] == 1.0
        assert ret["turn_recall@k"]["5"] == 1.0
        assert ret["context_tokens"] > 0
        assert 0 < ret["context_point_count"] <= 20  # capped at top_k
        assert ret["retrieval_latency_ms"] > 0
        # every annotated hit carries its session linkage
        assert all("session_id" in h for h in ret["hits"])
    finally:
        sdk.close()


def test_retrieval_multi_session_evidence(tmp_path, monkeypatch):
    # #1595: the shared module-level FTS circuit breaker (left OPEN by an
    # earlier test's failed queries under parallel load — #1568 class) can
    # short-circuit retrieval to empty/partial before this test runs. Reset
    # the breaker and RETRY the retrieval with backoff (a pure read): under a
    # loaded matrix runner the first call can degrade inside the strategies'
    # collective cap while the FTS index is synchronous — a re-query is a
    # legitimate read, never a re-do. Bounded: 3 attempts, ~1.5s worst-case
    # added.
    import time

    reset_circuit_breakers()
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_msr_002")
        # R3 (#1542) Task 5: pinned to the sparse leg (see
        # test_retrieval_recalls_evidence_session).
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q)
        ret = None
        for attempt in range(3):
            reset_circuit_breakers()
            # #1608: this question's evidence turns rank at 0-indexed pos 4
            # and 8 under sparse-only TF-IDF — k=5 is a marginal boundary
            # (0.5 locally, deterministically 0.0 under CI load — the flake),
            # k=10 recovers both with the embedder (1.0) and at least one
            # without it (sparse-only 0.5). Assert both evidence SESSIONS
            # (exact) + turn recall >= 0.5 at k=10 (robust in both modes).
            ret = retrieve_for_question(sdk, q, ks=(10,), top_k=20)
            if (ret["session_recall@k"]["10"] == 1.0
                    and ret["turn_recall@k"]["10"] >= 0.5):
                break
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
        # both evidence sessions recovered (session-level recall exact) and
        # at least one evidence turn recovered by top-10 (>= 0.5 of two).
        # k=5 is intentionally NOT asserted — the second turn sits at pos 8,
        # so a k=5 floor is a ranking-boundary race under load, not a real
        # claim. #1626: with the embedder absent (sparse-only) turn@10 is
        # 0.5, not 1.0 — the >= 0.5 floor holds in both modes.
        assert ret["session_recall@k"]["10"] == 1.0  # both evidence sessions
        assert ret["turn_recall@k"]["10"] >= 0.5  # evidence turns recovered (#1608/#1626)
    finally:
        sdk.close()


# ── Official judge prompts (verbatim from LongMemEval evaluate_qa.py) ─────

def test_official_anscheck_prompts():
    p = get_anscheck_prompt("temporal-reasoning", "q", "18 days", "19 days")
    assert "off-by-one" in p and "days" in p
    p2 = get_anscheck_prompt("knowledge-update", "q", "a", "h")
    assert "updated answer" in p2
    p3 = get_anscheck_prompt("single-session-preference", "q", "rubric", "h")
    assert "rubric" in p3
    p4 = get_anscheck_prompt("single-session-user", "q", "a", "h",
                             abstention=True)
    assert "unanswerable" in p4
    p5 = get_anscheck_prompt("multi-session", "q", "a", "h")
    assert "contains the correct answer" in p5
    with pytest.raises(ValueError):
        get_anscheck_prompt("bogus-type", "q", "a", "h")
    assert _parse_judge_response("Yes.") is True
    assert _parse_judge_response("No, the response is wrong") is False
    assert is_abstention("q_abs") and not is_abstention("q1")


def test_mock_judge_semantics():
    j = MockJudge()
    assert j.judge(question_type="single-session-user", question="q",
                   answer="Catan", hypothesis="My favorite is Catan.",
                   abstention=False)
    assert not j.judge(question_type="single-session-user", question="q",
                       answer="Catan", hypothesis="My favorite is Monopoly.",
                       abstention=False)
    # abstention: correct iff the response flags unanswerability
    assert j.judge(question_type="single-session-user", question="q",
                   answer="The user never mentioned a favorite color.",
                   hypothesis="I do not know; the history does not mention it.",
                   abstention=True)
    assert not j.judge(question_type="single-session-user", question="q",
                       answer="The user never mentioned a favorite color.",
                       hypothesis="Her favorite color is red.", abstention=True)
    assert not j.judge(question_type="single-session-user", question="q",
                       answer="Catan", hypothesis="", abstention=False)


# ── Near-miss policy (issue #1949 decision record) ─────────────────────────

def test_near_miss_decision_recorded_strict():
    """Issue #1949 decision: KEEP STRICT grading. The anscheck templates are
    the benchmark's verbatim rubric — partial credit would change label
    semantics and break comparability with published LongMemEval
    accuracies. The near-miss is a *known rubric edge* (pinned by
    NEAR_MISS_GRADING), not a silent re-grade."""
    assert NEAR_MISS_GRADING == "strict"
    # The rubric's own subset rule is what pins the strict reading:
    p = get_anscheck_prompt("single-session-user", "q",
                            "University of Melbourne in Australia",
                            "University of Melbourne.")
    assert ("If the response only contains a subset of the information "
            "required by the answer, answer no.") in p


def test_near_miss_3b6f954b_classified_not_regraded():
    """The reval3 3b6f954b shape — entity right, geographic qualifier
    missing — is classified NEAR_MISS (subset class) and STILL grades wrong,
    deterministically. A future partial-credit change must break this pin.
    """
    gold = "University of Melbourne in Australia"
    hyp = "University of Melbourne."
    assert classify_answer(gold, hyp) is AnswerGrade.NEAR_MISS
    assert grade_label(gold, hyp) is False          # strict: still wrong
    assert not MockJudge().judge(
        question_type="single-session-user", question="q",
        answer=gold, hypothesis=hyp, abstention=False)
    # Reverse direction pinned too: the full gold contained in the
    # hypothesis is CORRECT, not a near-miss.
    assert classify_answer(gold, "I went to the University of Melbourne "
                                 "in Australia.") is AnswerGrade.CORRECT


def test_near_miss_clear_wrong_still_wrong():
    """A clear wrong (different entity) is not a near-miss and grades
    wrong — unchanged from the pre-#1949 strict rubric."""
    gold = "University of Melbourne in Australia"
    hyp = "University of Sydney."
    assert classify_answer(gold, hyp) is AnswerGrade.WRONG
    assert grade_label(gold, hyp) is False
    assert not MockJudge().judge(
        question_type="single-session-user", question="q",
        answer=gold, hypothesis=hyp, abstention=False)


def test_near_miss_clear_right_still_right():
    """A clear right (gold contained in hypothesis) is not a near-miss and
    grades correct — the accuracy computation is unchanged for clear cases.
    """
    gold = "University of Melbourne in Australia"
    hyp = ("I studied abroad at the University of Melbourne in Australia "
           "during my junior year.")
    assert classify_answer(gold, hyp) is AnswerGrade.CORRECT
    assert grade_label(gold, hyp) is True
    assert MockJudge().judge(
        question_type="single-session-user", question="q",
        answer=gold, hypothesis=hyp, abstention=False)


def test_near_miss_empty_hypothesis_is_wrong_not_near_miss():
    """An empty hypothesis can never be a near-miss ("" is a substring of
    everything) — the classifier guards it as WRONG, and an empty gold is
    WRONG too."""
    assert classify_answer("University of Melbourne in Australia",
                           "") is AnswerGrade.WRONG
    assert classify_answer("", "University of Melbourne.") is AnswerGrade.WRONG
    assert grade_label("University of Melbourne in Australia", "") is False


def test_near_miss_normalization_keeps_internal_punctuation():
    """Normalization strips leading/trailing punctuation and collapses
    whitespace, but preserves INTERNAL punctuation so distinct answers
    cannot merge ("St. Louis" must not become "st louis")."""
    assert _normalize_answer_text("  University of Melbourne.  ") == \
        "university of melbourne"
    assert _normalize_answer_text("St. Louis") == "st. louis"
    assert _normalize_answer_text("a   b") == "a b"


def test_normalization_coerces_non_string_gold_answers():
    """#2450: gold answers are not always strings — the census dataset carries
    integer golds (e.g. temporal-reasoning Q71017276, gold=4). The old
    `(text or "").strip()` returned the int unchanged for truthy values and
    crashed with AttributeError, dropping the whole question from the run.
    Non-strings must coerce; None/"" stay empty (never a crash)."""
    assert _normalize_answer_text(4) == "4"
    assert _normalize_answer_text(3.14) == "3.14"
    assert _normalize_answer_text(None) == ""
    assert _normalize_answer_text("") == ""
    # End-to-end through the grader the judge lane actually calls.
    assert classify_answer(4, "4") is AnswerGrade.CORRECT
    assert classify_answer(4, "five") is AnswerGrade.WRONG
    assert classify_answer(None, "anything") is AnswerGrade.WRONG


def test_mock_reader_returns_evidence():
    r = MockReader()
    hits = [
        {"id": "x", "content": "[user] filler", "has_answer": False},
        {"id": "y", "content": "[user] Tokyo in November it is.",
         "has_answer": True},
        {"id": "z", "content": "[user] The city is Tokyo.", "has_answer": True},
    ]
    assert r.answer(context_hits=hits, question="q") == (
        "[user] Tokyo in November it is. [user] The city is Tokyo.")
    assert r.answer(context_hits=[{"id": "a", "content": "  ", "has_answer": False}],
                    question="q") == ""
    assert r.answer(context_hits=[], question="q") == ""


# ── Official API call shapes (P1: judge/reader must match official protocol) ─


def test_official_judge_call_shape():
    """The judge's request MUST match official evaluate_qa.py verbatim:
    messages=[user], n=1, temperature=0, max_tokens=10 — NO response_format
    (JSON mode), NO system message."""
    m = OfficialJudgeModel(
        id="gpt-4o-2024-08-06", base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY")
    req = m.build_request("user prompt")
    assert req["model"] == "gpt-4o-2024-08-06"
    assert req["messages"] == [{"role": "user", "content": "user prompt"}]
    assert req["n"] == 1
    assert req["temperature"] == 0
    assert req["max_tokens"] == 10
    assert "response_format" not in req  # no JSON mode
    # #8486 (2026-10-25): the OFFICIAL judge's request carries no provider
    # extras — a thinking-disable here would be a shape deviation on the one
    # provider whose shape must be verbatim.
    assert "thinking" not in req


def test_judge_disables_thinking_on_a_reasoning_by_default_provider():
    """A judge on a reasoning-by-default provider MUST disable thinking.

    Measured 2026-10-25 against api.deepseek.com under this exact call shape
    (max_tokens=10): both served ids returned ``content=''`` with
    ``finish_reason='length'`` and the whole budget in hidden reasoning, while
    the same request with ``thinking:{type:disabled}`` returned ``'yes'`` with
    ``finish_reason='stop'`` and 1 completion token. The benchmark's label rule
    is ``'yes' in response.lower()``, so an empty content grades every question
    WRONG — a 0% accuracy that is a transport artifact, not a measurement.
    """
    m = OfficialJudgeModel(
        id="deepseek-v4-pro", base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY")
    req = m.build_request("Is the response correct?")
    assert req["thinking"] == {"type": "disabled"}
    # …and the official shape is otherwise untouched by the addition.
    assert req["messages"] == [
        {"role": "user", "content": "Is the response correct?"}]
    assert (req["n"], req["temperature"], req["max_tokens"]) == (1, 0, 10)
    assert "response_format" not in req


def test_build_judge_endpoint_follows_the_named_provider(monkeypatch):
    """A ``<provider>:<model>`` spec is AUTHORITATIVE for the judge endpoint.

    #8486 (2026-10-25): the factory resolved the endpoint by PRIORITY, so on a
    box holding an ``OPENROUTER_API_KEY`` a ``deepseek:deepseek-v4-pro`` spec
    was served by OpenRouter (first in ``_PROVIDER_PRIORITY``) while the spec
    and the receipt named DeepSeek — and ``OfficialJudgeModel`` read
    ``disables_thinking`` off OpenRouter's key env, leaving the
    empty-content → ``0.0000`` class this PR exists to prevent unguarded on
    exactly the box that has both keys. Same endpoint-truth rule
    ``build_reader`` already applies (M5 #1525).

    This is the FACTORY path, which is the only one a run takes — the
    direct-``OfficialJudgeModel`` test above cannot see the divergence.
    """
    for k in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    judge = build_judge("deepseek:deepseek-v4-pro")
    # the recorded provider is the endpoint actually used, not the priority one
    assert judge.provider == "deepseek"
    m = judge._model
    assert m.base_url == "https://api.deepseek.com/v1"
    assert m.api_key_env == "DEEPSEEK_API_KEY"
    # …so the thinking-disable is keyed to the provider that is really serving
    assert m.disables_thinking is True
    assert m.build_request("Is the response correct?")["thinking"] == {
        "type": "disabled"}


def test_build_judge_endpoint_reports_openrouter_when_the_spec_names_it(
        monkeypatch):
    """The converse pin: an ``openrouter:`` spec keeps its own endpoint (a
    thinking-disable there would be a shape deviation on a provider that does
    not reason by default) — so the fix cannot be 'always use DeepSeek'."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    judge = build_judge("openrouter:openai/gpt-4o-2024-08-06")
    assert judge.provider == "openrouter"
    m = judge._model
    assert m.base_url == "https://openrouter.ai/api/v1"
    assert m.api_key_env == "OPENROUTER_API_KEY"
    assert m.disables_thinking is False
    assert "thinking" not in m.build_request("Is the response correct?")


def test_build_judge_fails_closed_on_missing_keys(monkeypatch):
    """Endpoint truth must not weaken the fail-closed posture (the branches
    the ``named=`` fix reorders): NO key at all is a RuntimeError whatever the
    spec names, and a named provider whose own key is missing is a ValueError
    naming that key — never a silent fall-through to another provider."""
    for k in ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
              "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError, match="no LLM provider key configured"):
        build_judge("deepseek:deepseek-v4-pro")
    # another provider's key is set, but not the one the spec names
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        build_judge("deepseek:deepseek-v4-pro")
    # …and an unknown provider name is refused before any key logic
    with pytest.raises(ValueError, match="unknown provider"):
        build_judge("nosuchprovider:some-model")


def test_llm_judge_sends_only_the_anscheck_prompt():
    """LLMJudge must NOT prepend an empty system message — the anscheck
    prompt is the single user message (official call shape)."""
    calls: list[str] = []

    class _RecordingModel:
        def complete(self, *, user: str) -> str:
            calls.append(user)
            return "Yes, the response is correct."

    j = LLMJudge(_RecordingModel(), model_id="gpt-4o")
    assert j.judge(question_type="single-session-user", question="q",
                   answer="a", hypothesis="h", abstention=False) is True
    assert len(calls) == 1
    assert calls[0].startswith("I will give you a question, a correct answer")
    assert "\n\nQuestion: q\n\nCorrect Answer: a\n\nModel Response: h" in calls[0]


def test_openai_compat_model_overridable_call_params():
    """response_format/max_tokens are overridable on OpenAICompatModel;
    the default stays json_object/no-max_tokens so other extraction callers
    are unaffected (PR #1355 P1)."""
    # defaults unchanged → legacy JSON mode, no max_tokens
    m = OpenAICompatModel(id="deepseek-chat",
                          base_url="https://api.example.com/v1")
    req = m.build_request("SYS", "USER")
    assert req["response_format"] == {"type": "json_object"}
    assert "max_tokens" not in req
    # explicit overrides (the LongMemEval reader): no JSON mode + bounded
    # max_tokens — the official gen.py call shape
    m2 = OpenAICompatModel(id="deepseek-chat",
                           base_url="https://api.example.com/v1",
                           response_format=None, max_tokens=500)
    req2 = m2.build_request("SYS", "USER")
    assert "response_format" not in req2
    assert req2["max_tokens"] == 500
    # an explicit non-default response_format is honored verbatim
    m3 = OpenAICompatModel(id="x", base_url="https://api.example.com/v1",
                           response_format={"type": "text"})
    assert m3.build_request("S", "U")["response_format"] == {"type": "text"}


# ── Temporal-reasoning context (P1: dates must reach the reader) ───────────


def test_reader_context_surfaces_question_and_session_dates(tmp_path):
    """P1 temporal fix: the reader must see ``Current Date: {question_date}``
    and per-session dates (official gen.py shape) — without them TR questions
    are structurally unanswerable (TR ≈ 0% regardless of retrieval)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_tr_003")
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        # every annotated hit carries its dataset session date
        assert all("session_date" in h for h in ret["hits"])
        text = render_context(ret["hits"],
                              question_date=q.get("question_date", "") or None)
        assert "Current Date: 2025-06-15" in text
        assert "session date 2025-06-10" in text
        # the (mock) reader consumes the same dated context
        hyp = MockReader().answer(
            context_hits=ret["hits"], question=q["question"],
            question_date=q.get("question_date", "") or None)
        assert hyp  # evidence is retrievable + answer-bearing
    finally:
        sdk.close()


def test_render_context_without_dates_is_backward_compatible():
    hits = [{"id": "x", "content": "hi", "lme_session_index": 0}]
    assert render_context(hits) == "[session 0] hi"
    assert render_context(hits, question_date=None) == "[session 0] hi"


# ── #1367: supersede/NAND structure surfaced to the reader ────────────────

def test_render_context_annotates_superseded_and_superseding_hits():
    """#1367: a superseded hit must carry a SUPERSEDED BY marker (with the
    superseding claim's content_snippet) and a superseding hit a SUPERSEDES
    marker — the reader must see "this statement replaced that one" (the
    knowledge-update + multi-session weakness). Reuses the #1353 promoted
    D8 fields; no second supersede-detection path."""
    hits = [
        {"id": "ku_old", "content": "I used to prefer espresso in the morning.",
         "lme_session_index": 0, "session_date": "2025-06-02",
         "superseded_by": {
             "id": "ku_new",
             "content_snippet": "Actually, I now prefer drip coffee over espresso.",
             "created_at": "2025-06-16",
         }},
        {"id": "ku_new", "content": "Actually, I now prefer drip coffee over espresso.",
         "lme_session_index": 1, "session_date": "2025-06-16",
         "supersedes": [{"id": "ku_old",
                          "content_snippet": "I used to prefer espresso in the morning.",
                          "created_at": "2025-06-02"}]},
    ]
    text = render_context(hits, question_date="2025-06-18")
    assert text.startswith("Current Date: 2025-06-18")
    # the superseded hit is marked AND the superseding claim is present
    assert "[SUPERSEDED BY: Actually, I now prefer drip coffee over espresso.]" in text
    assert "I used to prefer espresso in the morning." in text
    # the superseding hit carries the replaced-claim marker
    assert "[SUPERSEDES: I used to prefer espresso in the morning.]" in text
    # the superseding claim's full content is in the context either way
    assert "Actually, I now prefer drip coffee over espresso." in text


def test_render_context_multiple_supersedes_and_chain_midpoint():
    """#1367: multiple replaced claims join with ' ; ' and a hit that both
    replaced something AND was replaced (a chain mid-point) shows both
    markers."""
    hits = [{"id": "mid", "content": "I now prefer pour-over.",
             "lme_session_index": 0,
             "supersedes": [
                 {"id": "a", "content_snippet": "espresso first",
                  "created_at": "d1"},
                 {"id": "b", "content_snippet": "drip second",
                  "created_at": "d2"}],
             "superseded_by": {
                 "id": "c", "content_snippet": "cold brew third",
                 "created_at": "d3"}}]
    text = render_context(hits)
    assert "[SUPERSEDED BY: cold brew third] [SUPERSEDES: espresso first ; drip second]" in text


def test_render_context_supersede_markers_absent_without_promoted_fields():
    """#1367 backward compat: hits WITHOUT the promoted D8 fields (embedded
    TF-IDF fallback — CI) render byte-identically to today; empty/None
    supersession state adds no markers either."""
    hits = [{"id": "x", "content": "hi", "lme_session_index": 0,
             "session_date": "2025-06-10"}]
    assert render_context(hits) == (
        "[session 0] (session date 2025-06-10) hi")
    hits2 = [{"id": "x", "content": "hi", "lme_session_index": 0,
              "superseded_by": None, "supersedes": []}]
    assert render_context(hits2) == "[session 0] hi"
    # a malformed promoted entry (missing content_snippet) is ignored
    hits3 = [{"id": "x", "content": "hi", "lme_session_index": 0,
              "superseded_by": {"id": "y"}, "supersedes": [{"id": "z"}]}]
    assert render_context(hits3) == "[session 0] hi"


def test_annotate_hits_passes_through_supersession_state():
    """#1367: the annotation step carries the search payload's promoted
    superseded_by/supersedes into the annotated hits the reader sees — and
    stays a no-op (None/[]) when the engine didn't decorate (embedded)."""
    raw = [
        # full-path (Docker/HNSW): D8 fields present on the raw hit
        {"id": "ku_old", "content": "I used to prefer espresso.",
         "match_source": "rrf",
         "superseded_by": {"id": "ku_new",
                            "content_snippet": "drip now", "created_at": "t"}},
        # embedded fallback: raw hit carries NO promoted keys
        {"id": "plain", "content": "just a fact", "match_source": "tfidf"},
    ]
    props = {"ku_old": {"lme_session_index": 0, "session_id": "s0",
                         "has_answer": False},
             "plain": {"lme_session_index": 1, "session_id": "s1",
                        "has_answer": False}}
    annotated = _annotate_hits(raw, props, ["2025-06-02", "2025-06-16"])
    by_id = {h["id"]: h for h in annotated}
    assert by_id["ku_old"]["superseded_by"] == {
        "id": "ku_new", "content_snippet": "drip now", "created_at": "t"}
    assert by_id["ku_old"]["supersedes"] == []
    assert by_id["plain"]["superseded_by"] is None
    assert by_id["plain"]["supersedes"] == []
    # every annotated hit carries the keys (reader-side contract)
    assert all("superseded_by" in h and "supersedes" in h for h in annotated)
    # the decorated hit renders with its marker end-to-end
    text = render_context(annotated[:1])
    assert "[SUPERSEDED BY: drip now]" in text


def test_annotate_hits_surfaces_the_verbatim_span_2684():
    """#2684 (Slice B): the value-bearing verbatim SPAN rides the annotated
    hit — the exact surface ``package_evidence_pool`` reads — so the assembly
    hands the consumer an ADDRESS into the Source's raw text, not just a
    distilled claim. A spanless point keeps its pre-change key set exactly
    (additive + all-or-nothing)."""
    from tortoise.retrieval import package_evidence_pool

    raw = [{"id": "pt_v", "content": "the tea set cost 400 dollars",
            "match_source": "rrf"},
           {"id": "pt_plain", "content": "no quantities here",
            "match_source": "rrf"}]
    props = {"pt_v": {"lme_session_index": 0, "session_id": "s0",
                      "has_answer": False,
                      "quote": "the tea set cost 400 dollars",
                      "source_turn_id": "lme:q1:s0:t3",
                      "span_start": 12, "span_end": 41},
             "pt_plain": {"lme_session_index": 1, "session_id": "s1",
                          "has_answer": False, "quote": "",
                          "source_turn_id": "",
                          "span_start": None, "span_end": None}}
    annotated = _annotate_hits(raw, props, ["2025-06-02", "2025-06-16"])
    by_id = {h["id"]: h for h in annotated}
    assert (by_id["pt_v"]["span_start"], by_id["pt_v"]["span_end"]) == (12, 41)
    # #2684: the span's CONTENT identity rides the same present-only surface
    # (the grouping key a consumer derives without re-reading the raw turn).
    from tortoise.commit_schema import span_content_hash
    assert by_id["pt_v"]["span_hash"] == span_content_hash(
        "the tea set cost 400 dollars")
    assert "span_start" not in by_id["pt_plain"]
    assert "span_end" not in by_id["pt_plain"]
    assert "span_hash" not in by_id["pt_plain"]
    # the ASSEMBLY surfaces it WITH the point (Slice A's package copies the
    # kept anchor's keys) — the consumer re-fetches, never re-derives.
    packaged, _stats = package_evidence_pool(annotated)
    assert (packaged[0]["span_start"], packaged[0]["span_end"]) == (12, 41)
    assert packaged[0]["span_hash"] == by_id["pt_v"]["span_hash"]


def test_ingest_v2_carries_the_value_span_to_the_node_and_the_hit(tmp_path):
    """#2684 end to end on the eval measurement lane: the extractor's span
    rides the payload ONTO the node, ``point_props_for_hits`` fetches it, and
    ``_annotate_hits`` surfaces it on the hit the package reads."""
    from tools.longmem_eval import retrieve as rt
    from tools.longmem_eval.ingest import point_props_for_hits
    from tools.longmem_eval.ingest_v2 import _write_payload

    sdk = _fresh_sdk(tmp_path)
    try:
        payload = {
            "entities": [], "events": [], "operators": [],
            "points": [{
                "id": "pt_span",
                "content": "the tea set cost 400 dollars",
                "pointKind": "statement",
                "quote": "the tea set cost 400 dollars",
                "source_turn_id": 0,
                "span_start": 0, "span_end": 29,
            }],
        }
        _write_payload(sdk, payload, sid="s0", qid="q1", si=0,
                       evidence_turns=[], session_date=None, turns=[],
                       ev_sessions=set(), n_turns=1)
        props = point_props_for_hits(sdk._get_proj(), ["pt_span"])
        assert (props["pt_span"]["span_start"],
                props["pt_span"]["span_end"]) == (0, 29)
        annotated = rt._annotate_hits(
            [{"id": "pt_span", "content": "the tea set cost 400 dollars",
              "match_source": "fts"}], props, [])
        assert (annotated[0]["span_start"],
                annotated[0]["span_end"]) == (0, 29)
    finally:
        sdk.close()


def test_ingest_v2_drops_a_half_span_without_losing_the_point(tmp_path):
    """All-or-nothing: a malformed half-span must cost the POINTER, never the
    claim. ``create_point`` would raise on a half span and the ingest catch
    would drop the whole point (a silent fidelity-AND-content loss); the
    writer validates first instead."""
    from tools.longmem_eval.ingest import point_props_for_hits
    from tools.longmem_eval.ingest_v2 import _write_payload

    sdk = _fresh_sdk(tmp_path)
    try:
        payload = {
            "entities": [], "events": [], "operators": [],
            "points": [{
                "id": "pt_half",
                "content": "the tea set cost 400 dollars",
                "pointKind": "statement", "quote": "the tea set cost 400 dollars",
                "span_start": 0,          # half an address — not an address
            }],
        }
        _write_payload(sdk, payload, sid="s0", qid="q1", si=0,
                       evidence_turns=[], session_date=None, turns=[],
                       ev_sessions=set(), n_turns=1)
        props = point_props_for_hits(sdk._get_proj(), ["pt_half"])
        assert "pt_half" in props, "the claim itself must still land"
        assert props["pt_half"]["span_start"] is None
        assert props["pt_half"]["span_end"] is None
    finally:
        sdk.close()


def test_ingest_v2_does_not_retype_a_stored_entity(tmp_path):
    """#9572 (round 7): the eval ingest lane fabricated a kind too.

    `_write_payload` passed `objectKind=str(e.get("kind", "core:other"))`, so an
    entity naming NO kind shipped the classifier's repair sentinel, and the
    Object fold's `ON MATCH o.objectKind=coalesce($ok, o.objectKind)` then
    re-typed a stored `capability` → `core:other` on re-ingest. This is the eval
    twin of the product `_payload_entity_kind` fix, and the lane is re-entrant
    per session/question — a later session that mentions an already-classified
    Object rewrote it. Pinned here (not in the #9572 file) because this lane's
    host and fixtures live here.
    """
    from tools.longmem_eval.ingest_v2 import _write_payload

    sdk = _fresh_sdk(tmp_path)
    try:
        sdk._create_object("Tea set 9572", "capability")

        def _ingest(entity):
            _write_payload(
                sdk, {"entities": [entity], "events": [], "operators": [],
                      "points": []},
                sid="s0", qid="q1", si=0, evidence_turns=[],
                session_date=None, turns=[], ev_sessions=set(), n_turns=1)

        rows = sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Tea set 9572' "
            "RETURN o.objectKind").result_set
        assert rows and rows[0][0] == "capability", rows

        for entity in ({"name": "Tea set 9572"},                      # names none
                       {"name": "Tea set 9572", "kind": "core:other"}  # repaired
                       ):
            _ingest(entity)
            got = sdk._get_proj().g.query(
                "MATCH (o:Object) WHERE o.name = 'Tea set 9572' "
                "RETURN o.objectKind").result_set
            assert got and got[0][0] == "capability", (entity, got)

        # …and a payload that DOES name a kind still writes it
        _ingest({"name": "Tea set 9572", "kind": "tool"})
        got = sdk._get_proj().g.query(
            "MATCH (o:Object) WHERE o.name = 'Tea set 9572' "
            "RETURN o.objectKind").result_set
        assert got and got[0][0] == "tool", got
    finally:
        sdk.close()


def test_ingest_v2_supersession_end_to_end(tmp_path, monkeypatch):
    """E5 Task 4 (#1537): the v2 eval ingest materializes point-level
    supersession records via the EXISTING canonical sdk.supersede_knowledge() — a
    two-session question ("gym at 6pm" → "gym at 5pm") lands a CORRECTS
    edge old→new with the old point superseded, and re-ingest is idempotent
    (no raise, single edge, zero writes). The extractor's S3 is simulated as
    a REAL backend (search_graph returns the live graph's statement points —
    embedded mode skips S3 by design) so the REVISES detection sees session
    0's point; the payload written by session 1 must carry the supersession
    record (the old bug: _write_payload never saw it)."""
    import json

    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2
    from tortoise.ids import content_hash

    class _MockModel:
        """Deterministic adapter — S1 story + per-session S2/S4 fixtures."""
        def __init__(self, resp):
            self._resp = resp

        def complete(self, *, system: str, user: str) -> str:
            return self._resp(system, user)

    def _s2(content: str) -> dict:
        return {"entities": [{"name": "gym", "kind": "core:plan",
                              "lifecycle": "created", "supersedes": None,
                              "note": None}],
                "events": [], "operators": [],
                "points": [{"content": content, "pointKind": "statement",
                            "about_entities": ["gym"], "when": None}]}

    def _resp(system: str, user: str) -> str:
        if "STORY SUMMARIZER" in system:
            return "Gym session at 6pm." if "6pm" in user else "Gym session at 5pm."
        # S2 carries the story in the USER prompt; S4 carries it in the SYSTEM
        # prompt (the search results may also mention the old content — match
        # the full story sentence, case+punctuation exact, to disambiguate).
        blob = user if "GRAPH MAPPER" in system else system
        is_6pm = "Gym session at 6pm." in blob
        fixture = _s2("gym at 6pm") if is_6pm else _s2("gym at 5pm")
        if "GRAPH MAPPER" in system:
            return json.dumps(fixture)
        if "GAP REVIEWER" in system:
            return json.dumps(fixture)  # no gaps
        raise AssertionError(f"unexpected system prompt: {system[:50]}")

    def _fake_search(sdk, embed_list, story, **kw):
        """Simulate a real backend: S3 returns the live graph's statement
        points (the current session's points are written AFTER its search)."""
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point {pointKind:'statement'}) RETURN p.id, p.content "
            "LIMIT 25").result_set
        return {"mode": "real", "degraded": False, "reason": None,
                "entities": [], "events": [],
                "points": [{"id": r[0], "content": r[1], "kind": "statement"}
                            for r in rows],
                "queries_run": 1}

    monkeypatch.setattr(ev2, "search_graph", _fake_search)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "q_sup",
            "haystack_session_ids": ["s0", "s1"],
            "haystack_dates": ["2026-06-02", "2026-06-16"],
            "haystack_sessions": [
                [{"role": "user", "content": "gym at 6pm",
                  "has_answer": True}],
                [{"role": "user", "content": "gym at 5pm",
                  "has_answer": True}],
            ],
        }
        model = _MockModel(_resp)
        stats = ingest_haystack_v2(sdk, question, model=model)
        proj = sdk._get_proj()
        # extractor ids are content-addressed pt_<sha[:62]> (commit_schema's
        # point_content_id keeps the full sha — the extractor truncates)
        def _pid(c: str) -> str:
            return f"pt_{content_hash(c)[:62]}"

        old_id = _pid("gym at 6pm")
        new_id = _pid("gym at 5pm")
        # old point exists; CORRECTS edge new→old; old superseded + outdated
        rows = proj.g.query(
            "MATCH (old:Point {id:$old}) RETURN old.status, old.outdated",
            params={"old": old_id}).result_set
        assert rows and rows[0][0] == "superseded" and rows[0][1] is True
        n = proj.g.query(
            "MATCH (new:Point {id:$new})-[:CORRECTS]->(old:Point {id:$old}) "
            "RETURN count(old)",
            params={"new": new_id, "old": old_id}).result_set[0][0]
        assert n == 1
        assert stats["supersessions_written"] == 1
        # the REVISES reason is preserved on the new point (observability)
        rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN coalesce(p.reason, '')",
            params={"id": new_id}).result_set
        assert rows and rows[0][0] == "REVISES"

        # idempotent re-ingest: no raise, no second edge, zero writes
        stats2 = ingest_haystack_v2(sdk, question, model=_MockModel(_resp))
        assert stats2["points"] == 0
        assert stats2["supersessions_written"] == 0
        n2 = proj.g.query(
            "MATCH (:Point {id:$old})<-[:CORRECTS]-(p:Point) RETURN count(p)",
            params={"old": old_id}).result_set[0][0]
        assert n2 == 1
    finally:
        sdk.close()


def test_ingest_v2_supersession_missing_endpoint_skips(tmp_path, monkeypatch):
    """E5 Task 4: a supersession record whose endpoints are missing is
    skipped with a warning (fail-open) — never a crash or phantom edge."""
    from tools.longmem_eval.ingest_v2 import _write_payload

    sdk = _fresh_sdk(tmp_path)
    try:
        payload = {"entities": [], "events": [], "operators": [],
                   "points": [{"id": "pt_new", "content": "gym at 5pm",
                               "pointKind": "statement"}],
                   "supersessions": [
                       {"superseded": "pt_missing", "supersedes_by": "pt_new",
                        "evidence": "fact-value contradiction (later session "
                                     "value change)"}]}
        stats = _write_payload(sdk, payload, sid="s1", qid="q", si=0,
                               evidence_turns=[], turns=[],
                               ev_sessions=set())
        assert stats["supersessions_written"] == 0
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (p:Point {id:'pt_missing'}) RETURN count(p)").result_set
        assert rows[0][0] == 0
    finally:
        sdk.close()


def test_retrieve_for_question_surfaces_supersession_annotation(tmp_path):
    """#1367 + E5 (#1537): a real superseded claim in the eval graph (via
    the PRODUCTION supersede_point → CORRECTS edge) is (a) co-retrieved —
    include_terminal=True lets the superseded point survive base retrieval —
    (b) decorated with superseded_by/supersedes even in EMBEDDED mode (the
    call-site fetch_point_epistemic_state decoration, E5 Task 5; the old
    "embedded CI itself can't decorate" caveat is gone by design), and (c)
    rendered with the SUPERSEDED BY marker end-to-end (E2E-6 read side)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini()
                 if x["question_id"] == "mini_ku_004")
        ingest_haystack(sdk, q)
        # real supersession on the eval graph (CORRECTS ku_new → ku_old)
        sdk._create_point(
            "statement", "I used to prefer espresso in the morning.",
            id="ku_old", status="live", lme_question_id=q["question_id"],
            lme_session_index=0, is_episodic=True)
        sdk._create_point(
            "statement", "I now prefer drip coffee over espresso.",
            id="ku_new", status="live", lme_question_id=q["question_id"],
            lme_session_index=1, is_episodic=True)
        sdk._supersede_point("ku_old", "ku_new")

        # co-retrieve with a query matching the OLD claim verbatim — the
        # superseded point must surface in the hits (embedded mode)
        q2 = dict(q)
        q2["question"] = "I used to prefer espresso in the morning"
        ret = retrieve_for_question(sdk, q2, ks=(5,), top_k=20)
        assert all("superseded_by" in h and "supersedes" in h
                   for h in ret["hits"])
        old_hits = [h for h in ret["hits"] if h["id"] == "ku_old"]
        assert old_hits, "superseded point must co-retrieve (E2E-6 read side)"
        old = old_hits[0]
        assert old["superseded_by"] \
            and old["superseded_by"]["id"] == "ku_new"
        assert old["supersedes"] == []

        # the marker renders end-to-end in embedded mode (E5 Task 5
        # decoration + the #1367 render machinery)
        text = render_context(ret["hits"], question_date=q.get("question_date"))
        assert "[SUPERSEDED BY: I now prefer drip coffee over espresso.]" in text
        assert "I used to prefer espresso in the morning." in text
    finally:
        sdk.close()


def test_retrieve_for_question_structural_recall_amplifier(tmp_path):
    """R4 (#1543) — graph as recall amplifier: the answer statement has no
    text overlap with the question; it enters top-k via the structural leg
    (kind-scan of statement points + 1-2 hop IMPL expansion from the text
    hit). match_source is never null (E2E-1)."""
    from tools.longmem_eval.ingest import EXTRACTION_POINT_KIND, ingest_haystack
    from tools.longmem_eval.retrieve import retrieve_for_question

    sdk = _fresh_sdk(tmp_path)
    try:
        # a question whose answer turn is the seed text hit
        q = next(x for x in _mini()
                 if x["question_id"] == "mini_ku_004")
        ingest_haystack(sdk, q)
        # mint an extracted statement (v2-write shape) with NO text overlap
        # with the question, then wire turn → op → statement (IMPL)
        sdk._create_point(
            EXTRACTION_POINT_KIND, "personal best 5K time is 27:12",
            id="r4-amp-stmt-1", session_id="s1",
            lme_question_id=q["question_id"], lme_session_index=0,
            is_episodic=True, status="draft")
        sdk._get_proj().g.query(
            "MATCH (t:Point) WHERE t.id = $tid "
            "MATCH (s:Point) WHERE s.id = $sid "
            "CREATE (op:Point {is_operator:true, op_type:'IMPL', label:'supports'}) "
            "CREATE (t)-[:IMPL {idx:0}]->(op) "
            "CREATE (op)-[:IMPL {idx:1}]->(s)",
            params={"tid": "lme:mini_ku_004:s0:t0", "sid": "r4-amp-stmt-1"},
        )
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        ids = {h["id"] for h in ret["hits"]}
        assert "r4-amp-stmt-1" in ids       # amplifier surfaced the statement
        assert all(h["match_source"] for h in ret["hits"])  # never null
    finally:
        sdk.close()


# ── Error isolation + checkpoint/resume (P2) ───────────────────────────────


def test_single_question_failure_does_not_abort_run(tmp_path):
    """A failing question is recorded in report['failures'] and the run
    continues — one transient LLM error never aborts the whole 500-Q run."""
    class _ExplodingReader(MockReader):
        def answer(self, **kw):
            raise RuntimeError("transient provider boom")

    # M2 (#1523) guard: a plain RuntimeError is UNKNOWN-class (transient-safe
    # per the P2 taxonomy) — the fatal-abort guard must NOT fire for it, so
    # the run keeps recording failures and continuing.
    from tortoise.model_adapters import is_fatal
    assert not is_fatal(RuntimeError("transient provider boom"))

    outcomes, report = run_evaluation(
        _mini()[:2], reader=_ExplodingReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=0,
    )
    assert outcomes == []  # both questions failed
    assert report["n_failed"] == 2
    assert len(report["failures"]) == 2
    qids = {f["question_id"] for f in report["failures"]}
    assert qids == {"mini_ie_user_001", "mini_msr_002"}
    assert all("error" in f and "failed_at_utc" in f for f in report["failures"])
    # aggregates over completed questions only — no crash on empty
    assert report["accuracy"]["overall"] == 0.0


def test_checkpoint_resume_skips_completed_questions(tmp_path):
    cp = tmp_path / "lme-state.json"
    instances = _mini()[:2]
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path), checkpoint=str(cp))
    outcomes, report = run_evaluation(instances, **kwargs)
    assert len(outcomes) == 2
    assert report["n_failed"] == 0
    assert cp.is_file()
    # M7 (D7): the checkpoint carries the code fingerprint — a resume with
    # IDENTICAL kwargs matches and proceeds (pinned here).
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert "fingerprint" in saved
    assert saved["fingerprint"]["reader_model"] == "mock-reader"
    assert saved["fingerprint"]["judge_model"] == "mock-judge"
    assert saved["fingerprint"]["ks"] == [5]
    assert saved["fingerprint"]["max_retries"] == 3

    # resume: both are skipped (no re-execution) → identical outcomes
    outcomes2, report2 = run_evaluation(instances, **kwargs)
    assert [o["question_id"] for o in outcomes2] == \
        [o["question_id"] for o in outcomes]
    assert outcomes2[0]["label"] == outcomes[0]["label"]
    assert report2["n_failed"] == 0

    # failures are checkpointed too and skipped on resume
    class _ExplodingReader(MockReader):
        def answer(self, **kw):
            raise RuntimeError("boom")

    outcomes3, report3 = run_evaluation(
        _mini()[:2], reader=_ExplodingReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        checkpoint=str(tmp_path / "lme-fail.json"), max_retries=0)
    assert outcomes3 == []
    assert report3["n_failed"] == 2
    # M7 (D7): failure entries carry the P2-aligned eval error class — a
    # RuntimeError at the reader that burned its retries (max_retries=0) is
    # reader:retries_exhausted.
    assert {f["error_class"] for f in report3["failures"]} == \
        {"reader:retries_exhausted"}
    # a resume over the failed checkpoint keeps skipping them (no re-run);
    # the resume must use the SAME config (max_retries is part of the
    # fingerprint — a different value is a refused stale resume, D7).
    outcomes4, report4 = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        checkpoint=str(tmp_path / "lme-fail.json"), max_retries=0)
    assert outcomes4 == []
    assert report4["n_failed"] == 2


def test_checkpoint_resume_gate_rejects_dead_fts_leg(tmp_path, capsys):
    """#1764, M7-path end-to-end: a checkpoint whose completed outcomes ran
    with a dead FTS leg (fts.count=0 — the pilot's crash artifact) is
    rejected at resume and every question re-encodes; the checkpoint
    self-heals (fresh healthy outcomes overwrite the stale records)."""
    cp = tmp_path / "lme-state.json"
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path), checkpoint=str(cp))
    run_evaluation(_mini()[:2], **kwargs)
    # simulate the pre-crash artifact: a dead FTS leg AND zero session
    # recall on every outcome (the pilot's stale shape — the session never
    # surfaced, so no recall could be recorded)
    saved = json.loads(cp.read_text(encoding="utf-8"))
    for o in saved["outcomes"]:
        o["legs"] = [{"leg": "fts", "ran": True, "degraded": False,
                       "reason": "empty_results", "count": 0}]
        o["session_recall@k"] = {k: 0.0 for k in o.get("session_recall@k", {})}
        o["turn_recall@k"] = {k: 0.0 for k in o.get("turn_recall@k", {})}
    Path(cp).write_text(json.dumps(saved), encoding="utf-8")

    outcomes, _report = run_evaluation(_mini()[:2], **kwargs)
    assert len(outcomes) == 2
    # both re-encoded fresh — live mini retrieval has a healthy FTS leg
    assert all(any(leg.get("leg") == "fts" and leg.get("count", 0) > 0
                   for leg in (o.get("legs") or [])) for o in outcomes)
    assert "resume-quality gate" in capsys.readouterr().err.lower()
    # the checkpoint self-heals: on-disk outcomes carry healthy fts legs now
    healed = json.loads(cp.read_text(encoding="utf-8"))
    assert all(any(leg.get("leg") == "fts" and leg.get("count", 0) > 0
                   for leg in (o.get("legs") or []))
               for o in healed["outcomes"])


# ── Dataset download atomicity (P2: corrupt cache) ─────────────────────────


def test_download_is_atomic_and_validated(monkeypatch, tmp_path):
    """Interrupted downloads must never poison the cache: temp .part file +
    JSON validation + atomic rename into place."""
    from tools.longmem_eval import dataset as ds  # noqa: I001
    import urllib.error
    import urllib.request

    # digest-pin the fake payload so the download passes the T2 sha256 guard
    mini_payload = b'[{"question_id": "mini_x"}]'
    monkeypatch.setitem(ds.SPLIT_DIGESTS, "s", ds._sha256_bytes(mini_payload))

    class _FakeResp:
        def __init__(self, mode):
            self._mode = mode
            self._payload = mini_payload

        def read(self, n):
            if self._mode == "interrupted":
                raise urllib.error.URLError("connection reset")
            data, self._payload = self._payload[:n], self._payload[n:]
            return data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    calls = {"n": 0}

    def _fake_urlopen(req, timeout=120):
        calls["n"] += 1
        return _FakeResp("interrupted" if calls["n"] == 1 else "ok")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    dest = tmp_path / ds.SPLIT_FILES["s"]

    with pytest.raises(urllib.error.URLError):
        ds._download("https://example.invalid/x.json", dest)
    # interrupted download leaves NO final file and cleans up the .part
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()

    ds._download("https://example.invalid/x.json", dest)
    assert dest.is_file()
    assert json.loads(dest.read_text(encoding="utf-8")) == [
        {"question_id": "mini_x"}]
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_creates_missing_cache_dir(monkeypatch, tmp_path):
    """#1360: a fresh (non-existent) cache dir must be auto-created — first-
    run downloads previously crashed with FileNotFoundError writing the .part."""
    from tools.longmem_eval import dataset as ds  # noqa: I001
    import urllib.request

    mini_payload = b'[{"question_id": "mini_x"}]'
    monkeypatch.setitem(ds.SPLIT_DIGESTS, "s", ds._sha256_bytes(mini_payload))

    class _FakeResp:
        def __init__(self):
            self._payload = mini_payload

        def read(self, n):
            data, self._payload = self._payload[:n], self._payload[n:]
            return data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=120: _FakeResp())

    # Parent chain does NOT exist (fresh cache on first run).
    dest = tmp_path / "fresh" / "nested" / "cache" / ds.SPLIT_FILES["s"]
    ds._download("https://example.invalid/x.json", dest)

    assert dest.is_file()
    assert json.loads(dest.read_text(encoding="utf-8")) == [
        {"question_id": "mini_x"}]
    # No .part residue
    assert not dest.with_name(dest.name + ".part").exists()


def test_corrupt_cache_is_not_served(monkeypatch, tmp_path):
    """A corrupt cached file must raise (or re-download), never be served."""
    from tools.longmem_eval import dataset as ds
    cache = tmp_path / "cache"
    cache.mkdir()
    bad = cache / ds.SPLIT_FILES["s"]
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("TORTOISE_LME_CACHE_DIR", str(cache))

    # download disabled → fail loudly rather than serve the corrupt file
    with pytest.raises((json.JSONDecodeError, ValueError, UnicodeDecodeError)):
        ds.load_dataset("s", limit=1, download=False)


# ── Full run is gated on dataset + keys (never in CI) ─────────────────────

@pytest.mark.slow
def test_full_run_gated_on_keys(monkeypatch):
    for k in ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
              "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError):
        build_reader()  # fail-closed without keys


@pytest.mark.slow
def test_dataset_download_gated_on_network(monkeypatch, tmp_path):
    monkeypatch.setenv("TORTOISE_LME_CACHE_DIR", str(tmp_path / "cache"))
    from tools.longmem_eval import dataset as ds

    with pytest.raises(Exception):  # noqa: B017
        ds.load_dataset("s", limit=1, download=False)  # no cache → fails


# ── #1369: v2 ingest mode (deterministic — monkeypatched extractor) ─────

def test_v2_ingest_writes_payload_with_evidence_marks(tmp_path, monkeypatch):
    """#1369 + R1 (#1540): ingest_haystack_v2 writes the extractor payload
    (points with evidence marks by content overlap, entities, events,
    operators) and retains the Session + turn-granular raw chunks — the
    answer session's chunk carries the containment mark (M6, mark c)."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    payload = {
        "entities": [{"name": "the strategy", "kind": "core:strategy"}],
        "events": [{"content": "we decided X", "eventKind": "core:decision"}],
        "points": [
            {"id": "pt_alpha", "content": "the quantum observation is the key fact",
             "pointKind": "statement",
             "quote": "quantum observation is key",
             "search_keys": ["quantum observation"],
             "source_turn_id": 0},
            {"id": "pt_beta", "content": "unrelated mechanics note",
             "pointKind": "statement"},
        ],
        "operators": [{"src": "pt_alpha", "dst": "pt_beta", "op_type": "IMPL"}],
    }

    def _fake_extract(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_v2_q",
            "haystack_session_ids": ["sess-1"],
            "haystack_dates": ["2026-08-01"],
            "haystack_sessions": [[
                {"role": "user", "content": "quantum observation is key",
                 "has_answer": True},
                {"role": "assistant", "content": "ack"},
            ]],
        }
        stats = ingest_haystack_v2(sdk, question, model=object(),
                                   chunk_turns=2)
        assert stats["points"] == 2
        assert stats["operators"] == 1
        assert stats["entities"] == 1
        assert stats["events"] == 1
        # R1: the 2-turn session yields one chunk (chunk_turns=2); the
        # :raw id is retired
        assert stats["chunks"] == 1
        proj = sdk._get_proj()
        raw_rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN count(*)",
            params={"id": "lme:test_v2_q:s0:raw"}).result_set
        assert raw_rows[0][0] == 0  # :raw gone
        chunk_rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.has_answer",
            params={"id": "lme:test_v2_q:s0:c0"}).result_set
        assert chunk_rows[0][0] is True  # containment mark (turn 0 is evidence)
        # the evidence-overlapping point carries has_answer
        ev_rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.has_answer",
            params={"id": "pt_alpha"}).result_set
        assert ev_rows[0][0] is True
        # E3: turn points exist with speaker; the extracted point resolves
        # the source_turn_id index → turn node id (D6/D8)
        tr = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.speaker",
            params={"id": "lme:test_v2_q:s0:t0"}).result_set
        assert tr and tr[0][0] == "user"
        pt_props = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.quote, p.search_keys, "
            "p.source_turn_id, coalesce(p.speaker, '')",
            params={"id": "pt_alpha"}).result_set
        assert pt_props[0][0] == "quantum observation is key"
        # R2 (#1541) D3: search_keys is stored FLAT (a string), not a list
        # (_flatten_search_keys_prop) — the pre-R2 list expectation is stale.
        assert pt_props[0][1] == "quantum observation"
        assert pt_props[0][2] == "lme:test_v2_q:s0:t0"
        # review-gate fix, graph mirror: speaker is NEVER written on an
        # extracted point (derived at read time from the source-turn link)
        assert pt_props[0][3] == ""
        # pt_beta (no E3 fields) stays pre-E3-shaped — the E3-additive props
        # (search_keys/source_turn_id) and speaker do NOT exist on the node
        # (EXISTS, not coalesce: absent ≠ empty; quote='' is always written
        # by this path — a pre-existing field, not an E3 addition)
        beta = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN "
            "toBoolean(EXISTS(p.search_keys)), toBoolean(EXISTS(p.source_turn_id)), "
            "toBoolean(EXISTS(p.speaker)), coalesce(p.has_answer, false)",
            params={"id": "pt_beta"}).result_set
        assert beta[0][0] is False and beta[0][1] is False
        assert beta[0][2] is False
        # has_answer is M6's domain (#1526), not E3's: the fixture's session
        # carries a has_answer turn, so M6 mark (a) source-session attribution
        # marks EVERY point from that session — including the non-overlapping
        # pt_beta (M6 recalibration, OR of 3 marks; the pre-M6 overlap-only
        # negative is obsolete). E3 does not change evidence marking.
        assert beta[0][3] is True
        # CONTAINS edges: session → chunk + extracted points + turn points
        cnt = proj.g.query(
            "MATCH (s:Session {id:$id})-[:CONTAINS]->(p) RETURN count(*)",
            params={"id": "lme:test_v2_q:s0"}).result_set
        assert cnt[0][0] == 5  # 1 chunk + 2 extracted + 2 turn points
    finally:
        sdk.close()


def test_ingest_truncation_tokens_max_preserving(tmp_path, monkeypatch):
    """#2134 Task 0 (P1-41/P2-32 + R3-6): the truncation-token recovery keys
    are MAX-PRESERVING at the ingest roll-up — the per-session values are
    already stage-sums, so a per-question `+=` would produce an N× value that
    makes Task 1's "measured max list" read unsatisfiable. The outcome
    carries the per-session MAX under a `_max` suffix, and per-seam keys
    (s2/s4) stay separable — never conflated into one S2+S4 sum."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    # Session-level recovery values as the extractor emits them (already
    # stage-sums before this roll-up): combined + per-seam keys. Three
    # truncating sessions — 17K/25K/8K combined (the plan's ``never the
    # 50000 sum`` pin), with per-seam keys in separate sessions so each
    # seam's max stays separable.
    _per_session = [
        {"truncation_completion_tokens": 17000,
         "truncation_prompt_tokens": 900,
         "truncation_completion_tokens_s2": 17000,
         "repaired": 2},  # a non-truncation counter that MUST stay a sum
        {"truncation_completion_tokens": 25000,
         "truncation_prompt_tokens": 1100,
         "truncation_completion_tokens_s4": 25000,
         "repaired": 1},
        {"truncation_completion_tokens": 8000,
         "truncation_prompt_tokens": 300,
         "truncation_completion_tokens_s2": 8000,
         "repaired": 0},
    ]
    _idx = {"n": 0}

    def _fake_extract(model, conversation, **kw):
        rec = _per_session[_idx["n"] % len(_per_session)]
        _idx["n"] += 1
        return {"payload": {"entities": [], "events": [], "points": [],
                             "operators": []},
                "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": [],
                "stats": {"recovery": rec}}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_max_q",
            "haystack_session_ids": ["sess-1", "sess-2", "sess-3"],
            "haystack_dates": ["2026-08-01"] * 3,
            "haystack_sessions": [[
                {"role": "user", "content": "hi", "has_answer": False},
            ]] * 3,
        }
        stats = ingest_haystack_v2(sdk, question, model=object(),
                                   chunk_turns=2)
        rec = stats["recovery"]
        # max-preserving: the per-session MAX (25000), NEVER the 50000 sum
        assert rec["truncation_completion_tokens_max"] == 25000
        assert rec["truncation_prompt_tokens_max"] == 1100
        # the summed key is REPLACED by the _max capture (never N×)
        assert "truncation_completion_tokens" not in rec
        # R3-6: per-seam maxes stay separable — s4's 25000 never inflates
        # the s2 max, and vice versa
        assert rec["truncation_completion_tokens_s2_max"] == 17000
        assert rec["truncation_completion_tokens_s4_max"] == 25000
        # non-truncation recovery counters stay SUMS (unchanged semantics)
        assert rec["repaired"] == 3
    finally:
        sdk.close()


def test_v2_ingest_surfaces_s4_merge_composition(tmp_path, monkeypatch):
    """#2408 (Task 2): ingest_v2 surfaces the extractor's s4_merge
    composition dict as a scalar SUM across sessions (each field is a count
    over DISTINCT per-session items), and the healthy-path s2/s4 out-token
    recovery keys ride the else-branch SUM (NOT max — total-spend, distinct
    from the truncation keys' per-list max convention)."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    per_session = [
        {"s2_out_tokens": 1000, "s4_out_tokens": 2500},
        {"s2_out_tokens": 500, "s4_out_tokens": 1500},
        {"s2_out_tokens": 2000, "s4_out_tokens": 4000},
    ]
    per_merge = [
        {"s2_items": 10, "s4_items": 14, "corrected_by_s4": 10,
         "verbatim_reemissions": 8},
        {"s2_items": 8, "s4_items": 10, "corrected_by_s4": 5,
         "verbatim_reemissions": 3},
        {"s2_items": 12, "s4_items": 16, "corrected_by_s4": 12,
         "verbatim_reemissions": 9},
    ]
    _idx = {"n": 0}

    def _fake_extract(model, conversation, **kw):
        i = _idx["n"] % 3
        _idx["n"] += 1
        return {"payload": {"entities": [], "events": [], "points": [],
                             "operators": []},
                "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": [],
                "stats": {"recovery": per_session[i],
                          "s4_merge": per_merge[i]}}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_s4merge_q",
            "haystack_session_ids": ["sess-1", "sess-2", "sess-3"],
            "haystack_dates": ["2026-08-01"] * 3,
            "haystack_sessions": [[
                {"role": "user", "content": "hi", "has_answer": False},
            ]] * 3,
        }
        stats = ingest_haystack_v2(sdk, question, model=object(),
                                   chunk_turns=2)
        rec = stats["recovery"]
        # healthy-path out tokens SUM across sessions (total-spend) — the
        # else branch, NOT max-preserving
        assert rec["s2_out_tokens"] == 3500   # 1000+500+2000
        assert rec["s4_out_tokens"] == 8000   # 2500+1500+4000
        # the s4_merge composition dict SUMS across sessions
        sm = stats["s4_merge"]
        assert sm["s2_items"] == 30
        assert sm["s4_items"] == 40
        assert sm["corrected_by_s4"] == 27
        assert sm["verbatim_reemissions"] == 20
    finally:
        sdk.close()


def test_v2_ingest_out_of_range_source_turn_drops_link(tmp_path, monkeypatch):
    """E3: the index→node-id resolution guard (type() is int, bounded to the
    session's turn count) silently drops a link for out-of-range / non-int /
    boolean payload source_turn_id — no dangling turn node id is ever written."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    payload = {"entities": [], "events": [], "points": [
        {"id": "pt_bad", "content": "beyond session turns",
         "pointKind": "statement", "source_turn_id": 5},
        {"id": "pt_str", "content": "string turn ref",
         "pointKind": "statement", "source_turn_id": "0"},
        {"id": "pt_bool", "content": "boolean turn ref",
         "pointKind": "statement", "source_turn_id": True},
    ], "operators": []}

    def _fake_extract(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)
    sdk = _fresh_sdk(tmp_path)
    try:
        # 1-turn session: index 5 is beyond the session, "0" is a string,
        # True is a bool (int subclass) — all must drop the link
        question = {
            "question_id": "q_out", "haystack_session_ids": ["sess-1"],
            "haystack_dates": ["2026-08-01"],
            "haystack_sessions": [[{"role": "user", "content": "hi"}]],
        }
        ingest_haystack_v2(sdk, question, model=object())
        proj = sdk._get_proj()
        for pid in ("pt_bad", "pt_str", "pt_bool"):
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) RETURN coalesce(p.source_turn_id, '')",
                params={"id": pid}).result_set
            assert rows and rows[0][0] == "", f"{pid} must have no source_turn_id"
    finally:
        sdk.close()


def test_v2_chunks_marked_by_containment(tmp_path, monkeypatch):
    """M6/R1: a 4-turn session with evidence in turn 3 → chunk c1 (turns
    2-3) is containment-marked, chunk c0 (turns 0-1) is not."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    def _fake_extract(model, conversation, **kw):
        return {"payload": {"entities": [], "events": [], "points": [],
                            "operators": []},
                "minted_kinds": [], "supersessions": [], "errors": [],
                "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "containment_q",
            "haystack_session_ids": ["cs-0"],
            "haystack_dates": ["2026-08-01"],
            "haystack_sessions": [[
                {"role": "user", "content": "filler one"},
                {"role": "user", "content": "filler two"},
                {"role": "user", "content": "filler three"},
                {"role": "user", "content": "the dog is named Rex",
                 "has_answer": True},
            ]],
        }
        ingest_haystack_v2(sdk, question, model=object(), chunk_turns=2)
        proj = sdk._get_proj()

        def _mark(pid):
            rows = proj.g.query(
                "MATCH (p:Point {id:$id}) RETURN coalesce(p.has_answer, false)",
                params={"id": pid}).result_set
            return bool(rows[0][0])

        assert _mark("lme:containment_q:s0:c0") is False  # turns 0-1
        assert _mark("lme:containment_q:s0:c1") is True   # turns 2-3
    finally:
        sdk.close()


def test_v2_extractor_failure_retains_chunks(tmp_path, monkeypatch):
    """The exact "silent evidence-leg emptiness" guard (R8 #1540): chunks +
    containment marks are written BEFORE extraction, so an extractor
    failure still retains the verbatim evidence and the session remains
    retrievable; the error is recorded and the run continues."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    def _boom(model, conversation, **kw):
        raise RuntimeError("extractor crash")

    monkeypatch.setattr(ev2, "extract_session_v2", _boom)

    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        stats = ingest_haystack_v2(sdk, q, model=object(), chunk_turns=2)
        assert stats["errors"]  # extractor failure recorded
        proj = sdk._get_proj()
        # the evidence-session chunk (s1:c1 contains the answer turn) was
        # still written AND containment-marked
        rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN coalesce(p.has_answer, false)",
            params={"id": "lme:mini_ie_user_001:s1:c1"}).result_set
        assert rows[0][0] is True
        # the session still surfaces via its chunks (raw recall floor)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["session_recall@k"]["5"] >= 0.5
        # D5: no extracted points → evidence_recall is N/A (None), never
        # a forced 0.0, while the chunk containment view is real
        assert ret["evidence_recall@k"]["5"] is None
        assert isinstance(ret["chunk_evidence_recall@k"]["5"], float)
    finally:
        sdk.close()


def test_v2_ingest_writes_when_and_started_at(tmp_path, monkeypatch):
    """T7 (#1533): a dated haystack session writes Point.when and
    Event.startedAt onto the graph nodes (the E1 write side) — the
    call-site threading assert also covers T9 for the dated leg."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    payload = {
        "entities": [],
        "events": [{"content": "we decided X", "eventKind": "core:decision",
                     "started_at": "2026-08-01"}],
        "points": [{"id": "pt_alpha", "content": "the strategy shifted",
                     "pointKind": "statement", "when": "2026-08-01"}],
        "operators": [],
    }

    def _fake_extract(model, conversation, **kw):
        assert kw.get("session_date") == "2026-08-01"  # T9: threaded
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_v2_dates_q",
            "haystack_session_ids": ["sess-1"],
            "haystack_dates": ["2026-08-01"],
            "haystack_sessions": [[{"role": "user", "content": "shifted",
                                    "has_answer": True}]],
        }
        stats = ingest_haystack_v2(sdk, question, model=object())
        assert stats["points"] == 1
        assert stats["events"] == 1
        proj = sdk._get_proj()
        when_rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.when",
            params={"id": "pt_alpha"}).result_set
        assert when_rows[0][0] == "2026-08-01"
        sat_rows = proj.g.query(
            "MATCH (e:Event {name:'we decided X'}) RETURN e.startedAt"
        ).result_set
        assert sat_rows[0][0] == "2026-08-01"
    finally:
        sdk.close()


def test_v2_ingest_undated_writes_no_dates(tmp_path, monkeypatch):
    """T8 (#1533, E2E-4 owned negative): an undated session writes no
    when/startedAt props onto the graph nodes."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    payload = {
        "entities": [],
        "events": [{"content": "we decided X", "eventKind": "core:decision"}],
        "points": [{"id": "pt_alpha", "content": "the strategy shifted",
                     "pointKind": "statement"}],
        "operators": [],
    }

    def _fake_extract(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_v2_undated_q",
            "haystack_session_ids": ["sess-1"],
            "haystack_dates": [],
            "haystack_sessions": [[{"role": "user", "content": "shifted"}]],
        }
        ingest_haystack_v2(sdk, question, model=object())
        proj = sdk._get_proj()
        when_rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN p.when",
            params={"id": "pt_alpha"}).result_set
        assert not when_rows[0][0]
        sat_rows = proj.g.query(
            "MATCH (e:Event {name:'we decided X'}) RETURN e.startedAt"
        ).result_set
        assert not sat_rows[0][0]
    finally:
        sdk.close()


def test_v2_ingest_threads_session_date(tmp_path, monkeypatch):
    """T9 (#1533): ingest_haystack_v2 hands the dataset's session date to
    extract_session_v2; an undated session passes None (no false date)."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    received = []

    def _fake_extract(model, conversation, **kw):
        received.append(kw.get("session_date"))
        return {"payload": {}, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "test_v2_thread_q",
            "haystack_session_ids": ["sess-1", "sess-2"],
            "haystack_dates": ["2026-08-01"],  # session 0 dated
            "haystack_sessions": [
                [{"role": "user", "content": "a"}],
                [{"role": "user", "content": "b"}],  # session 1 undated
            ],
        }
        ingest_haystack_v2(sdk, question, model=object())
        assert received == ["2026-08-01", None]
    finally:
        sdk.close()


def test_v2_ingest_cli_flag(tmp_path, monkeypatch):
    """#1369: --ingest-mode v2 is a valid CLI flag and routes to the v2
    ingestion — the report methodology records ingest_mode=v2 and the
    extractor stats surface (monkeypatched extractor, no API)."""
    import subprocess
    import sys
    r = subprocess.run(
        [sys.executable, "-m", "tools.longmem_eval.run", "--help"],
        capture_output=True, text=True, cwd=str(Path(__file__).parent.parent))
    assert "--ingest-mode" in r.stdout
    assert "deterministic" in r.stdout and "v2" in r.stdout

    # Real routing: run the mini with --ingest-mode v2 --mock and a
    # monkeypatched extractor; the report must record the v2 methodology
    # and the ingest stats must show the mocked points.
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.run import run_main

    payload = {"entities": [], "events": [], "points": [
        {"id": "pt_cli", "content": "the answer to the question",
         "pointKind": "statement"}], "operators": []}

    def _fake(model, conversation, **kw):
        return {"payload": payload, "minted_kinds": [], "supersessions": [],
                "errors": [], "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake)
    report = run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                       "--ingest-mode", "v2", "--mock",
                       "--skip-preflight"])
    assert report["methodology"]["ingest_mode"] == "v2"
    assert "v2 extractor ingestion" in report["methodology"]["extraction_approach"]
    o = report["outcomes"][0]
    assert o["n_ingest_errors"] == 0
    assert report["retrieval"]["evidence_recall@k"] is not None


# ── E3 (issue #1535): read-time speaker derivation ─────────────────────────

class TestE3SpeakerDerivation:
    def test_context_renders_speaker_prefix(self):
        # prefix-renderer behavior: a known speaker decorates between the
        # session prefix and the content (derivation itself is covered by
        # test_annotate_hits_resolves_turn_speaker + the retrieve path test)
        from tools.longmem_eval import retrieve as rt
        hits = [{"id": "pt_x", "content": "my 5K best is 27:12",
                 "speaker": "user", "lme_session_index": 0,
                 "session_date": "", "has_answer": False,
                 "superseded_by": None, "supersedes": []}]
        ctx = rt.render_context(hits)
        assert ctx == "[session 0] [user] my 5K best is 27:12"

    def test_context_unchanged_without_speaker(self):
        # byte-identical backward-compat: no speaker → EXACT pre-E3 rendering
        from tools.longmem_eval import retrieve as rt
        hits = [{"id": "pt_y", "content": "plain fact",
                 "speaker": None, "lme_session_index": 0,
                 "session_date": "", "has_answer": False,
                 "superseded_by": None, "supersedes": []}]
        assert rt.render_context(hits) == "[session 0] plain fact"

    def test_turn_point_content_no_double_speaker_decoration(self):
        # P1-1: turn points are written with content "[role] text" AND the
        # speaker prop — decorating on top would render "[user] [user] ..."
        # (the deterministic leg's primary recall surface). The role bracket
        # already carries the attribution; decoration must be skipped.
        from tools.longmem_eval import retrieve as rt
        hits = [{"id": "lme:q1:s0:t0",
                 "content": "[user] my 5K best is 27:12",
                 "speaker": "user", "lme_session_index": 0,
                 "session_date": "", "has_answer": False,
                 "superseded_by": None, "supersedes": []}]
        assert rt.render_context(hits) == "[session 0] [user] my 5K best is 27:12"

    def test_non_role_bracket_still_decorated(self):
        # P1-1 guard precision: only a leading ROLE bracket suppresses the
        # decoration — a session/date-style bracket elsewhere must not
        content = "[context] the 5K best is 27:12"  # not a role bracket
        from tools.longmem_eval import retrieve as rt
        hits = [{"id": "pt_z", "content": content,
                 "speaker": "user", "lme_session_index": 0,
                 "session_date": "", "has_answer": False,
                 "superseded_by": None, "supersedes": []}]
        ctx = rt.render_context(hits)
        assert ctx == "[session 0] [user] [context] the 5K best is 27:12"

    def test_annotate_hits_resolves_turn_speaker(self, tmp_path):
        from tools.longmem_eval import retrieve as rt
        from tools.longmem_eval.ingest import point_props_for_hits
        sdk = _fresh_sdk(tmp_path)
        try:
            sdk._create_point("statement", "my 5K best is 27:12", id="pt_x",
                             source_turn_id="lme:q1:s0:t0",
                             lme_session_index=0, is_episodic=True)
            sdk._create_point("event", "[user] my 5K best is 27:12",
                             id="lme:q1:s0:t0", speaker="user",
                             lme_session_index=0, is_episodic=True)
            proj = sdk._get_proj()
            props = point_props_for_hits(proj, ["pt_x", "lme:q1:s0:t0"])
            assert props["pt_x"]["source_turn_id"] == "lme:q1:s0:t0"
            annotated = rt._annotate_hits(
                [{"id": "pt_x", "content": "my 5K best is 27:12",
                  "match_source": "fts"}], props, [])
            assert annotated[0]["speaker"] == "user"
        finally:
            sdk.close()

    def test_retrieve_for_question_resolves_turn_not_in_batch(self, tmp_path,
                                                               monkeypatch):
        """D7's primary derivation surface: the extracted point is retrieved
        but its turn node is NOT in the hit batch — the _speaker_for_turns
        batch lookup supplies the speaker. hybrid_search is pinned to return
        ONLY pt_x so the turn can never be in the batch (the backfill is the
        only possible speaker source; deleting it fails this test)."""
        from tools.longmem_eval import retrieve as rt
        sdk = _fresh_sdk(tmp_path)
        try:
            sdk._create_point("statement", "my 5K best is 27:12", id="pt_x",
                             source_turn_id="lme:q1:s0:t0",
                             lme_question_id="q1", lme_session_index=0,
                             session_id="s0", is_episodic=True)
            sdk._create_point("event", "[user] ack",
                             id="lme:q1:s0:t0", speaker="user",
                             lme_question_id="q1", lme_session_index=0,
                             session_id="s0", is_episodic=True)
            monkeypatch.setattr(
                rt, "hybrid_search",
                lambda sdk, query, limit, *, leg_trace=None,
                       entity_types=("point",), recency_fields=None,
                       recency_boost=0.0, retrieval_budget_ms=None:
                       [{"id": "pt_x", "content": "my 5K best is 27:12",
                         "match_source": "fts"}])
            question = {
                "question_id": "q1", "question": "what is the 5K best",
                "answer_session_ids": ["s0"], "haystack_dates": ["2026-08-01"],
                "haystack_sessions": [[{"role": "user", "content": "my 5K best is 27:12"}]],
            }
            out = rt.retrieve_for_question(sdk, question, ks=(5,), top_k=20)
            assert {h["id"] for h in out["hits"]} == {"pt_x"}
            assert out["hits"][0]["speaker"] == "user"
            ctx = rt.render_context(out["hits"])
            assert "[user] my 5K best is 27:12" in ctx
        finally:
            sdk.close()

    def test_missing_turn_node_speaker_empty(self, tmp_path):
        """A dangling source_turn_id (turn node does not exist) yields empty
        speaker — byte-identical render, never a crash."""
        from tools.longmem_eval import retrieve as rt
        sdk = _fresh_sdk(tmp_path)
        try:
            sdk._create_point("statement", "my 5K best is 27:12", id="pt_x",
                             source_turn_id="lme:q1:s0:t99",
                             lme_question_id="q1", lme_session_index=0,
                             session_id="s0", is_episodic=True)
            question = {
                "question_id": "q1", "question": "what is the 5K best",
                "answer_session_ids": ["s0"], "haystack_dates": ["2026-08-01"],
                "haystack_sessions": [[{"role": "user", "content": "my 5K best is 27:12"}]],
            }
            out = rt.retrieve_for_question(sdk, question, ks=(5,), top_k=20)
            hit = next(h for h in out["hits"] if h["id"] == "pt_x")
            assert hit["speaker"] == ""
            ctx = rt.render_context(out["hits"])
            assert "[speaker]" not in ctx
        finally:
            sdk.close()

# ── R1 #1540: per-session chunk dedup + budget-capped context ─────────────

def test_session_dedup_cap_in_pool(tmp_path, monkeypatch):
    """E2E-1 pool contract (R1 #1540): at most max_chunks_per_session raw
    chunks per session survive in the pool (rank order); points are never
    capped; dedup_stats counts the capped chunks."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        for ci in range(5):
            sdk._create_point("session-transcript", f"chunk {ci}", id=f"a{ci}",
                             session_id="sess-a", lme_question_id="dedup_q",
                             lme_session_index=0, is_episodic=True,
                             status="draft")
        sdk._create_point("statement", "the answer point", id="b0",
                         session_id="sess-b", lme_question_id="dedup_q",
                         lme_session_index=1, is_episodic=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                 entity_types=("point",), recency_fields=None,
                 recency_boost=0.0):
            return ([{"id": f"a{ci}", "content": f"chunk {ci}",
                      "match_source": "tfidf"} for ci in range(5)]
                    + [{"id": "b0", "content": "the answer point",
                        "match_source": "tfidf"}])

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        q = {"question_id": "dedup_q", "question_type": "single-session-user",
             "question": "what", "answer": "x", "question_date": "2025-06-15",
             "haystack_session_ids": ["sess-a", "sess-b"],
             "haystack_dates": ["2025-06-10", "2025-06-12"],
             "answer_session_ids": ["sess-b"],
             "haystack_sessions": [
                 [], [{"role": "user", "content": "the answer point",
                       "has_answer": True}]]}
        ret = retrieve_for_question(sdk, q, ks=(5, 10), top_k=20,
                                    max_chunks_per_session=2)
        a_chunks = [h for h in ret["hits"]
                    if _is_raw_chunk(h) and h["session_id"] == "sess-a"]
        assert len(a_chunks) == 2
        assert ret["dedup_stats"]["chunks_capped"] == 3
        # pinned contract: ret["hits"] == the deduped pool
        assert len(ret["hits"]) == 3
        assert ret["hits"][-1]["id"] == "b0"  # points never capped
    finally:
        sdk.close()


def test_dedup_missing_session_index_no_collapse():
    """Distinct sessions with missing/-1 lme_session_index never collapse
    into one shared -1 bucket (that would over-dedup different sessions
    together — D3 #1540)."""
    hits = [
        {"id": "a0", "content": "a", "point_kind": "session-transcript",
         "session_id": "sess-a", "lme_session_index": -1},
        {"id": "a1", "content": "b", "point_kind": "session-transcript",
         "session_id": "sess-a", "lme_session_index": -1},
        {"id": "a2", "content": "c", "point_kind": "session-transcript",
         "session_id": "sess-a", "lme_session_index": -1},
        {"id": "b0", "content": "d", "point_kind": "session-transcript",
         "session_id": "sess-b", "lme_session_index": -1},
        {"id": "b1", "content": "e", "point_kind": "session-transcript",
         "session_id": "sess-b", "lme_session_index": -1},
        {"id": "b2", "content": "f", "point_kind": "session-transcript",
         "session_id": "sess-b", "lme_session_index": -1},
    ]
    pool = _dedup_pool(hits, max_chunks_per_session=2)
    assert [h["id"] for h in pool] == ["a0", "a1", "b0", "b1"]
    # missing session_id entirely → bucket by lme_session_index (distinct
    # indices are distinct buckets, never one shared idx:-1)
    hits2 = [
        {"id": "x0", "content": "a", "point_kind": "session-transcript",
         "session_id": "", "lme_session_index": 0},
        {"id": "x1", "content": "b", "point_kind": "session-transcript",
         "session_id": "", "lme_session_index": 0},
        {"id": "x2", "content": "c", "point_kind": "session-transcript",
         "session_id": "", "lme_session_index": 0},
        {"id": "y0", "content": "d", "point_kind": "session-transcript",
         "session_id": "", "lme_session_index": 1},
        {"id": "y1", "content": "e", "point_kind": "session-transcript",
         "session_id": "", "lme_session_index": 1},
    ]
    pool2 = _dedup_pool(hits2, max_chunks_per_session=2)
    assert [h["id"] for h in pool2] == ["x0", "x1", "y0", "y1"]


def test_session_crowded_out_still_surfaces(tmp_path, monkeypatch):
    """Pool-depth headroom (R2 #1540 + #1947): candidates are fetched at
    the deepened ``pool_size`` depth (default 120 — #1947: the old
    ``max(ks)*3`` = 60-item pool kept marked evidence points out, so a
    monopolizing session's points cannot crowd other sessions out BEFORE
    dedup runs — a session ranked beyond the raw top-20 still appears in
    the pool and its session_recall@k is non-zero at k=25)."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        # env-hermetic: the default-depth assertions below must not be
        # affected by a stray TORTOISE_LME_POOL_SIZE in the shell
        monkeypatch.delenv("TORTOISE_LME_POOL_SIZE", raising=False)
        for i in range(20):
            sdk._create_point("event", f"filler {i}", id=f"a{i}",
                             session_id="crowd-a", lme_question_id="crowd_q",
                             lme_session_index=0, is_episodic=True,
                             status="draft")
        sdk._create_point("event", "the sky is blue", id="b0",
                         session_id="crowd-b", lme_question_id="crowd_q",
                         lme_session_index=1, is_episodic=True, status="draft")
        captured = {}

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                 entity_types=("point",), recency_fields=None,
                 recency_boost=0.0):
            captured["limit"] = limit
            return ([{"id": f"a{i}", "content": f"filler {i}",
                      "match_source": "tfidf"} for i in range(20)]
                    + [{"id": "b0", "content": "the sky is blue",
                        "match_source": "tfidf"}])

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        q = {"question_id": "crowd_q", "question_type": "single-session-user",
             "question": "what color is the sky", "answer": "blue",
             "question_date": "2025-06-15",
             "haystack_session_ids": ["crowd-a", "crowd-b"],
             "haystack_dates": ["2025-06-10", "2025-06-12"],
             "answer_session_ids": ["crowd-b"],
             "haystack_sessions": [
                 [{"role": "user", "content": f"filler {i}",
                   "has_answer": False} for i in range(20)],
                 [{"role": "user", "content": "the sky is blue",
                   "has_answer": True}]]}
        ret = retrieve_for_question(sdk, q, ks=(20, 25), top_k=20)
        assert captured["limit"] == 120  # #1947 default pool size
        # B's point (ranked 21st raw) is in the deduped pool — with depth
        # max(ks)=25 it would have been excluded entirely
        assert ret["hits"][-1]["id"] == "b0"
        assert ret["session_recall@k"]["25"] > 0.0
        assert ret["session_recall@k"]["20"] == 0.0  # honest windowing
        assert ret["dedup_stats"]["pool_depth_requested"] == 120
    finally:
        sdk.close()


def test_recall_on_deduped_pool(tmp_path, monkeypatch):
    """Recall@k is computed on the DEDUPED pool (the retrieval contract): a
    session's 3rd-ranked evidence chunk is capped away, so
    chunk_evidence_recall@k honestly reflects only what the reader could
    see (2 of 3 marked chunks), while session recall stays 1.0."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        for ci in range(3):
            sdk._create_point("session-transcript", f"evidence chunk {ci}",
                             id=f"e{ci}", session_id="sess-e",
                             lme_question_id="pool_q", lme_session_index=0,
                             is_episodic=True, has_answer=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                 entity_types=("point",), recency_fields=None,
                 recency_boost=0.0):
            return [{"id": f"e{ci}", "content": f"evidence chunk {ci}",
                     "match_source": "tfidf"} for ci in range(3)]

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        q = {"question_id": "pool_q", "question_type": "single-session-user",
             "question": "evidence", "answer": "x", "question_date": "2025-06-15",
             "haystack_session_ids": ["sess-e"], "haystack_dates": ["2025-06-10"],
             "answer_session_ids": ["sess-e"],
             "haystack_sessions": [[{"role": "user", "content": "evidence chunk 0",
                                     "has_answer": True}]]}
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20,
                                    max_chunks_per_session=2)
        assert ret["session_recall@k"]["5"] == 1.0  # present via capped chunks
        assert ret["dedup_stats"]["chunks_capped"] == 1
        assert ret["chunk_evidence_recall@k"]["5"] == 2 / 3
        assert ret["evidence_recall@k"]["5"] is None  # no extracted points
    finally:
        sdk.close()


def test_context_interleaves_points_and_chunks_by_rank():
    """C1 (#1745): rank-interleaved assembly — a chunk ranked above a
    point in the pool appears BEFORE that point in the context (the R1
    points-first partition is deliberately reversed: it starved the chunk
    leg whenever the pool had >= top_k points)."""
    pool = [
        {"id": "chunk1", "content": "chunk number one here",
         "point_kind": "session-transcript", "lme_session_index": 0,
         "session_date": ""},
        {"id": "pt1", "content": "point one", "point_kind": "statement",
         "lme_session_index": 0},
        {"id": "chunk2", "content": "chunk number two here",
         "point_kind": "session-transcript", "lme_session_index": 1,
         "session_date": ""},
        {"id": "pt2", "content": "point two", "point_kind": "statement",
         "lme_session_index": 1},
    ]
    ctx = _assemble_context(pool, top_k=20, max_context_tokens=10**6)
    assert [h["id"] for h in ctx] == ["chunk1", "pt1", "chunk2", "pt2"]
    # top_k bounds the rank-interleaved list
    ctx2 = _assemble_context(pool, top_k=2, max_context_tokens=10**6)
    assert [h["id"] for h in ctx2] == ["chunk1", "pt1"]


def test_context_item_cap_and_token_budget():
    """C1 (#1745): with a 60-item pool the context fills to
    min(context_item_cap, budget-selected) — the item cap binds FIRST when
    the pool is under the token budget; a tight budget shows the token
    budget binding within the cap."""
    pool = [{"id": f"p{i}", "content": f"point number {i} details",
             "point_kind": "statement", "lme_session_index": i % 3}
            for i in range(60)]
    # item cap binds: budget never binds (10**6), 60-item pool → exactly 40
    ctx = _assemble_context(pool, top_k=20, max_context_tokens=10**6,
                            context_item_cap=40)
    assert len(ctx) == 40
    assert [h["id"] for h in ctx] == [f"p{i}" for i in range(40)]
    # token budget binds within the cap: fewer than 40 items, tokens <= cap
    ctx2 = _assemble_context(pool, top_k=20, max_context_tokens=50,
                             context_item_cap=40)
    assert 0 < len(ctx2) < 40
    assert _estimate_tokens(render_context(ctx2)) <= 50


def test_context_token_budget_enforced():
    """Cap below the full pool → context_tokens ≤ cap; the truncated tail
    follows rank order (interleaved — a chunk can survive while a later
    point is dropped, C1 #1745)."""
    pool = [
        {"id": "chunk1", "content": "chunk number one here",
         "point_kind": "session-transcript", "lme_session_index": 0,
         "session_date": ""},
        {"id": "pt1", "content": "point one", "point_kind": "statement",
         "lme_session_index": 0},
        {"id": "chunk2", "content": "chunk number two here",
         "point_kind": "session-transcript", "lme_session_index": 1,
         "session_date": ""},
        {"id": "pt2", "content": "point two", "point_kind": "statement",
         "lme_session_index": 1},
    ]
    # budget 12: chunk1 ([session 0] + 4 words) + pt1 fit; the later tail
    # is truncated by the budget in rank order
    ctx = _assemble_context(pool, top_k=20, max_context_tokens=12)
    assert _estimate_tokens(render_context(ctx)) <= 12
    assert [h["id"] for h in ctx] == ["chunk1", "pt1"]
    # tight budget 5: the leading chunk is oversized for the budget and
    # SKIPPED (skip-not-starve); the next-ranked point fits
    ctx2 = _assemble_context(pool, top_k=20, max_context_tokens=5)
    assert _estimate_tokens(render_context(ctx2)) <= 5
    assert [h["id"] for h in ctx2] == ["pt1"]


def test_context_points_reader_alignment(tmp_path):
    """The alignment invariant (R1 #1540): context_tokens ==
    _estimate_tokens(render_context(context_points, question_date)) exactly
    — no per-block int drift — with several blocks and the date header."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    max_context_tokens=3000)
        assert ret["context_point_count"] > 0
        text = render_context(ret["context_points"],
                              question_date=q.get("question_date") or None)
        assert ret["context_tokens"] == _estimate_tokens(text)
        assert ret["context_tokens"] <= 3000
    finally:
        sdk.close()


def test_context_oversized_hit_skips_not_starves():
    """Skip-and-continue (R1 #1540): a mid-rank hit whose own cost exceeds
    the cap is DROPPED; later hits still append (no starvation)."""
    pool = [
        {"id": "pt1", "content": "point one", "point_kind": "statement",
         "lme_session_index": 0},
        {"id": "huge", "content": " ".join(["word"] * 5000),
         "point_kind": "statement", "lme_session_index": 0},
        {"id": "pt2", "content": "point two", "point_kind": "statement",
         "lme_session_index": 0},
    ]
    ctx = _assemble_context(pool, top_k=20, max_context_tokens=100)
    ids = [h["id"] for h in ctx]
    assert "huge" not in ids
    assert "pt1" in ids and "pt2" in ids  # later hits still selected
    assert len(ctx) == 2


# ── #1947: deepened retrieval pool (pool-size knob + depth diagnostic) ──


def _deep_pool_question() -> dict:
    """A single-session question whose graph carries marked statement points
    ranked at pool depth 60-119 (beyond the old 60-item pool) — the #1947
    reval3 shape: marked points sit too deep for the old pool to admit
    them, so no boost multiplier can surface them (depth, not multiplier,
    is the binding constraint)."""
    return {
        "question_id": "deep_pool_q", "question_type": "single-session-user",
        "question": "what is the widget status", "answer": "42",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["deep-s0"],
        "haystack_dates": ["2025-06-15"],
        "answer_session_ids": ["deep-s0"],
        "haystack_sessions": [[{"role": "user", "content": "x",
                                "has_answer": True}]],
    }


def _inject_deep_pool_search(monkeypatch, *, limit) -> None:
    """Fake hybrid_search returning ``limit`` hits whose ids exist in the
    graph (``_annotate_hits`` resolves props per id) — the #1947 fetch-
    depth seam (mirrors ``test_session_crowded_out_still_surfaces``)."""
    from tools.longmem_eval import retrieve as rtr

    def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None, entity_types=("point",),
                     recency_fields=None, recency_boost=0.0):
        return [{"id": f"pt{i}", "content": f"filler content {i}",
                 "match_source": "tfidf"} for i in range(limit)]

    monkeypatch.setattr(rtr, "hybrid_search", _fake_search)


def _write_deep_pool_graph(sdk, *, n_points: int = 120) -> list[int]:
    """Write ``n_points`` statement points; every 12th from rank 60 on is
    marked (``has_answer=True``) — the reval3 marked-points-beyond-60
    shape. Returns the marked ranks."""
    marked_ranks = [i for i in range(60, n_points, 12)]
    for i in range(n_points):
        sdk._create_point(
            "event", f"filler content {i}", id=f"pt{i}",
            session_id="deep-s0", lme_question_id="deep_pool_q",
            lme_session_index=0, is_episodic=True,
            has_answer=(i in marked_ranks), status="draft")
    return marked_ranks


def test_mark_bands_boundaries():
    """#1947: the depth-diagnostic band histogram buckets marked ranks at
    the exact 0-based boundaries — ranks 0-19 → top-20, 20-39 → 21-40,
    40-119 → 41-120, 120+ → 121+ (reachable when ``pool_size`` is raised
    above the 120 default)."""
    from tools.longmem_eval.retrieve import _mark_bands

    assert _mark_bands([]) == {"top-20": 0, "21-40": 0, "41-120": 0, "121+": 0}
    # boundaries inclusive on the low side (0-based pool ranks)
    assert _mark_bands([0, 19])["top-20"] == 2
    assert _mark_bands([20, 39]) == {
        "top-20": 0, "21-40": 2, "41-120": 0, "121+": 0}
    assert _mark_bands([40, 119]) == {
        "top-20": 0, "21-40": 0, "41-120": 2, "121+": 0}
    assert _mark_bands([120, 239]) == {
        "top-20": 0, "21-40": 0, "41-120": 0, "121+": 2}
    # a mixed distribution sums to the input length
    mixed = _mark_bands([3, 25, 55, 130, 250])
    assert sum(mixed.values()) == 5


def test_pool_size_knob_controls_fetch_depth(tmp_path, monkeypatch):
    """#1947: the pool fetch depth is a knob — the explicit ``pool_size``
    arg wins over env ``TORTOISE_LME_POOL_SIZE``, which wins over the
    deepened default 120 (up from the old ``max(ks) * 3`` = 60).
    ``max(ks)`` is always the floor: recall@k is computed over the deduped
    pool, so a knob below the deepest recall horizon would silently
    truncate the surface the metrics measure."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        sdk._create_point("event", "the sky is blue", id="b0",
                         session_id="deep-s0", lme_question_id="deep_pool_q",
                         lme_session_index=0, is_episodic=True,
                         status="draft")
        captured = {}

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                         retrieval_budget_ms=None, entity_types=("point",),
                         recency_fields=None, recency_boost=0.0):
            captured["limit"] = limit
            return [{"id": "b0", "content": "the sky is blue",
                     "match_source": "tfidf"}]

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        q = _deep_pool_question()

        # default (no env): 120 — the #1947 deepened pool depth
        monkeypatch.delenv("TORTOISE_LME_POOL_SIZE", raising=False)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        assert captured["limit"] == 120
        assert ret["pool_depth"]["requested"] == 120
        assert ret["dedup_stats"]["pool_depth_requested"] == 120

        # explicit arg wins over env
        monkeypatch.setenv("TORTOISE_LME_POOL_SIZE", "180")
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    pool_size=240)
        assert captured["limit"] == 240
        assert ret["pool_depth"]["requested"] == 240

        # env fallback when the arg is None
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        assert captured["limit"] == 180
        assert ret["pool_depth"]["requested"] == 180

        # max(ks) floor: a knob below the deepest recall horizon cannot
        # truncate the pool the recall metrics measure
        ret = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20,
                                    pool_size=10)
        assert captured["limit"] == 20
        assert ret["pool_depth"]["requested"] == 20

        # garbage env → retrieve-layer clamp falls back to the default
        monkeypatch.setenv("TORTOISE_LME_POOL_SIZE", "banana")
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        assert captured["limit"] == 120
    finally:
        sdk.close()


def test_deep_pool_admits_marked_points_beyond_60(tmp_path, monkeypatch):
    """#1947: the deepened pool (120) admits marked points ranked 60-119
    that the old 60-item pool excluded (reval3: 66% of marked points sat
    beyond the pool — C2's binding constraint was DEPTH). The
    ``pool_depth`` diagnostic reports their entry + rank bands; pool
    recall@20 stays honest (the marked points sit beyond top-20 until the
    C2 boost — #1945's region — re-ranks them in)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        marked_ranks = _write_deep_pool_graph(sdk)
        _inject_deep_pool_search(monkeypatch, limit=120)
        q = _deep_pool_question()
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        # the pool is 120 items deep (fetch depth, no truncation)
        assert len(ret["hits"]) == 120
        assert ret["pool_depth"]["requested"] == 120
        assert ret["pool_depth"]["pool_size"] == 120
        # all 5 marked points entered the pool (graph denominator 5)
        assert ret["pool_depth"]["marked_points_total"] == len(marked_ranks)
        assert ret["pool_depth"]["marked_points_in_pool"] == len(marked_ranks)
        # rank bands: all in the 41-120 headroom — beyond top-20 and the
        # reader's 40-item window; that is the material #1945's boost
        # re-ranks (this change only admits them into the pool)
        assert ret["pool_depth"]["marked_points_bands"] == {
            "top-20": 0, "21-40": 0, "41-120": len(marked_ranks), "121+": 0}
        # recall@20 stays honest: the marked points are beyond top-20
        assert ret["evidence_recall@k"]["20"] == 0.0
        assert ret["reader_evidence@k"]["20"] == 0.0
        # no marked chunks in this graph (point-only fixture)
        assert ret["pool_depth"]["marked_chunks_in_pool"] == 0
    finally:
        sdk.close()


def test_deep_pool_context_selection_40_of_120(tmp_path, monkeypatch):
    """#1947: C1 context selection handles a 120-item pool — the
    rank-interleave picks exactly ``context_item_cap`` (40) items within
    the 8k token budget from the deep pool. The direct
    ``_assemble_context`` contract mirrors the retrieval path (context
    budget 8k at ~130 tok/item ≈ 40 items; the item cap binds first)."""
    pool = [
        {"id": f"p{i}", "content": f"point number {i} details",
         "point_kind": "statement", "lme_session_index": i % 4}
        for i in range(120)
    ]
    # direct unit contract: exactly 40 of 120, tokens within the 8k budget
    ctx = _assemble_context(pool, top_k=20, max_context_tokens=8000,
                            context_item_cap=40)
    assert len(ctx) == 40
    assert [h["id"] for h in ctx] == [f"p{i}" for i in range(40)]
    assert _estimate_tokens(render_context(ctx)) <= 8000

    # retrieval path: the deep pool flows through C1 unchanged
    sdk = _fresh_sdk(tmp_path)
    try:
        _write_deep_pool_graph(sdk)
        _inject_deep_pool_search(monkeypatch, limit=120)
        ret = retrieve_for_question(sdk, _deep_pool_question(),
                                    ks=(5, 10, 20), top_k=20)
        assert ret["pool_depth"]["pool_size"] == 120
        assert ret["context_point_count"] == 40
        assert ret["context_tokens"] <= 8000
        # the marked points sit beyond the reader window (ranks 60-119) —
        # the depth diagnostic is the signal; the C2 boost (#1945) is what
        # lifts them into the 40-item window
        assert ret["pool_depth"]["marked_points_in_pool"] == 5
        assert ret["reader_evidence@k"]["20"] == 0.0
    finally:
        sdk.close()


# ── C2 (#1745): evidence-mark boost (rank offset, read-time recompute) ──


def _boost_question() -> dict:
    """A question whose evidence lives in session ``b-s1`` (the answer turn
    "I painted the wall a light gray"); ``b-s0`` is a filler session."""
    return {
        "question_id": "boost_q", "question_type": "single-session-user",
        "question": "What color did Ava paint the wall?",
        "answer": "light gray", "question_date": "2025-06-15",
        "haystack_session_ids": ["b-s0", "b-s1"],
        "haystack_dates": ["2025-06-10", "2025-06-14"],
        "answer_session_ids": ["b-s1"],
        "haystack_sessions": [
            [{"role": "user", "content": f"unrelated filler chat {i}",
              "has_answer": False} for i in range(6)],
            [{"role": "user",
              "content": "I painted the wall a light gray",
              "has_answer": True}],
        ],
    }


def _boost_pool(n_fillers: int = 24, *, verbatim: bool = True) -> list[dict]:
    """A synthetic annotated pool: ``n_fillers`` unmarked b-s0 hits + ONE
    marked b-s1 hit at rank ``n_fillers + 1`` (real annotated-hit shapes —
    the same fields ``_annotate_hits`` produces)."""
    pool = [
        {"id": f"fill{i}", "content": f"unrelated filler chat {i}",
         "session_id": "b-s0", "point_kind": "statement",
         "lme_session_index": 0, "session_date": "2025-06-10",
         "quote": "", "has_answer": False}
        for i in range(n_fillers)
    ]
    pool.append({
        "id": "evidence-pt",
        "content": "I painted the wall a light gray",
        "session_id": "b-s1", "point_kind": "statement",
        "lme_session_index": 1, "session_date": "2025-06-14",
        # verbatim: the quote carries the answer turn (D3-anchored);
        # source-only: no quote -> mark (a) only
        "quote": ("I painted the wall a light gray" if verbatim else ""),
        "has_answer": True,
    })
    return pool


def test_evidence_boost_promotes_marked_hits():
    """C2 (#1745): a marked point at pool rank 25 surfaces into the top-20
    context AFTER the boost; unmarked hits at the same rank do not. The
    boost is a stable rank offset, not an RRF-score multiplier (scores are
    dropped in ``_annotate_hits``). #1945 note: this fixture's point content
    IS the answer turn, which contains the gold "light gray" — so the
    answer_string class (x2.0, the strongest) fires here alongside verbatim;
    the asserted ceiling/order invariants are factor-independent (verified
    by the isolated cerulean fixture in
    ``test_evidence_boost_answer_string_class_is_strongest``)."""
    pool = _boost_pool(24)  # evidence-pt at rank 25 (index 24)
    assert pool[24]["id"] == "evidence-pt"
    # pre-boost: the marked point is outside top-20
    pre = _assemble_context(pool, top_k=20, max_context_tokens=10**6)
    assert "evidence-pt" not in [h["id"] for h in pre]
    # post-boost: read-time verbatim recompute -> full boost -> top-20
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()))
    assert stats["applied"] is True
    assert stats["marks_census"]["verbatim"] == 1
    assert stats["marks_census"]["source_session"] == 1
    # #1945: the fixture's content carries the gold answer string too
    assert stats["marks_census"]["answer_string"] == 1
    assert stats["pre_boost_ranked_ids"] == [h["id"] for h in pool]
    assert "evidence-pt" in [h["id"] for h in boosted[:20]]
    post = _assemble_context(boosted, top_k=20, max_context_tokens=10**6)
    assert "evidence-pt" in [h["id"] for h in post]
    # unmarked relative order preserved: the fillers keep their order
    fill_ids = [h["id"] for h in boosted if h["id"].startswith("fill")]
    assert fill_ids == [f"fill{i}" for i in range(24)]


def test_evidence_boost_precision_guard_recomputed():
    """C2 (#1745): the verbatim-vs-source split is recomputed at READ TIME
    via ``evidence.mark_for`` on real annotated-hit shapes (the OR'd
    ``has_answer`` prop cannot express it) — verbatim marks get the full
    boost, source-session-only points the reduced one."""
    question = _boost_question()
    pool = [
        {"id": f"fill{i}", "content": f"unrelated filler chat {i}",
         "session_id": "b-s0", "point_kind": "statement",
         "lme_session_index": 0, "session_date": "2025-06-10",
         "quote": "", "has_answer": False}
        for i in range(23)
    ]
    # source-only at rank 24 (index 23): same evidence session, NO quote
    pool.append({"id": "source-pt",
                 "content": "The wall painting took all day",
                 "session_id": "b-s1", "point_kind": "statement",
                 "lme_session_index": 1, "session_date": "2025-06-14",
                 "quote": "", "has_answer": True})
    # verbatim at rank 25 (index 24): quote carries the answer turn
    pool.append({"id": "verbatim-pt",
                 "content": "I painted the wall a light gray",
                 "session_id": "b-s1", "point_kind": "statement",
                 "lme_session_index": 1, "session_date": "2025-06-14",
                 "quote": "I painted the wall a light gray",
                 "has_answer": True})
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(question))
    assert stats["marks_census"]["verbatim"] == 1
    assert stats["marks_census"]["source_session"] == 2  # both marked
    # #1945: the verbatim fixture's content carries the gold "light gray"
    # too (answer_string x2.0 fires on it — the isolated cerulean fixture
    # covers the verbatim-only isolation)
    assert stats["marks_census"]["answer_string"] == 1
    ids = [h["id"] for h in boosted]
    v_pos, s_pos = ids.index("verbatim-pt"), ids.index("source-pt")
    # verbatim outranks source despite being one rank BELOW pre-boost
    assert v_pos < s_pos
    # both moved up from their pre-boost ranks (24 and 23)
    assert v_pos < 24 and s_pos < 23
    # full > reduced: the verbatim hit jumps farther than the source-only
    assert (24 - v_pos) > (23 - s_pos) >= 1


def _answer_string_question() -> dict:
    """A question whose GOLD ANSWER ("cerulean") is NOT a substring of its
    answer turn ("I painted the wall a light gray") — so an answer-string-ONLY
    point (content carries the gold, no quote) and a verbatim-ONLY point
    (quote carries the turn, content does not carry the gold) are cleanly
    separable boost classes (mark (d) #1763 vs mark (b) M6)."""
    return {
        "question_id": "boost_as_q", "question_type": "single-session-user",
        "question": "What color did Ava paint the wall?",
        "answer": "cerulean", "question_date": "2025-06-15",
        "haystack_session_ids": ["b-s0", "b-s1"],
        "haystack_dates": ["2025-06-10", "2025-06-14"],
        "answer_session_ids": ["b-s1"],
        "haystack_sessions": [
            [{"role": "user", "content": f"unrelated filler chat {i}",
              "has_answer": False} for i in range(6)],
            [{"role": "user",
              "content": "I painted the wall a light gray",
              "has_answer": True}],
        ],
    }


def _answer_string_pool() -> list[dict]:
    """20 unmarked b-s0 fillers + verbatim-only at index 20 (quote carries
    the answer turn; content does NOT carry the gold "cerulean" -> mark (b)
    only) + answer-string-only at index 21 (content carries the gold; no
    quote -> mark (d) only)."""
    pool = [
        {"id": f"fill{i}", "content": f"unrelated filler chat {i}",
         "session_id": "b-s0", "point_kind": "statement",
         "lme_session_index": 0, "session_date": "2025-06-10",
         "quote": "", "has_answer": False}
        for i in range(20)
    ]
    pool.append({"id": "verbatim-pt",
                 "content": "She described the shade she used",
                 "session_id": "b-s1", "point_kind": "statement",
                 "lme_session_index": 1, "session_date": "2025-06-14",
                 "quote": "I painted the wall a light gray",
                 "has_answer": True})
    pool.append({"id": "answer-pt",
                 "content": "The final color was cerulean",
                 "session_id": "b-s1", "point_kind": "statement",
                 "lme_session_index": 1, "session_date": "2025-06-14",
                 "quote": "", "has_answer": True})
    return pool


def test_evidence_boost_answer_string_class_is_strongest():
    """#1945: the answer-string mark (d, #1763) is a FIRST-CLASS boost
    class — the strongest signal (the point's content carries the GOLD
    ANSWER), so its multiplier is >= verbatim's (x1.5). A point whose
    content contains the gold answer but has no quote (answer-string-only)
    starting BELOW a verbatim-only point must outrank it post-boost."""
    from tools.longmem_eval.retrieve import (
        DEFAULT_EVIDENCE_BOOST_ANSWER_STRING,
        DEFAULT_EVIDENCE_BOOST_VERBATIM,
    )
    # design contract: the answer-precise class is the strongest (>= verbatim)
    assert DEFAULT_EVIDENCE_BOOST_ANSWER_STRING >= DEFAULT_EVIDENCE_BOOST_VERBATIM
    pool = _answer_string_pool()
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(_answer_string_question()))
    # read-time census: the answer-string mark counts its own class
    assert stats["marks_census"]["answer_string"] == 1
    assert stats["marks_census"]["verbatim"] == 1
    assert stats["marks_census"]["source_session"] == 2
    assert stats["boost_answer_string"] == DEFAULT_EVIDENCE_BOOST_ANSWER_STRING
    ids = [h["id"] for h in boosted]
    a_pos, v_pos = ids.index("answer-pt"), ids.index("verbatim-pt")
    # the answer-string point started BELOW the verbatim point (21 vs 20)
    # but the stronger multiplier outranks it post-boost
    assert a_pos < v_pos
    assert a_pos < 21 and v_pos < 20
    # stronger class moves farther (bounded by the position ceiling)
    assert (21 - a_pos) > (20 - v_pos) >= 1


def test_evidence_boost_answer_string_knob_honored():
    """#1945: the answer-string boost class is knob-exposed
    (``boost_answer_string``) — a stronger multiplier moves the class
    farther (still position-ceiling bounded)."""
    pool = _answer_string_pool()
    boosted, stats = _apply_evidence_boost(
        pool, mark_for=mark_for_question(_answer_string_question()),
        boost_answer_string=4.0)
    assert stats["boost_answer_string"] == 4.0
    a_pos = [h["id"] for h in boosted].index("answer-pt")
    # 21 / 4.0 = 5.25 scaled priority -> lands strictly above the default
    # multiplier's position (x2.0 -> pos 11 on this fixture)
    assert a_pos < 11


def test_evidence_boost_no_marked_point_displacement():
    """P1-1c (C2 #1745): boosted CHUNKS do not push marked POINTS out of
    top-20 — the boost is additive to evidence, not a redistribution
    between evidence classes. The real displacement scenario: verbatim-
    marked chunks (full boost) ranked just below source-only marked points
    (reduced boost) must not crowd the points out."""
    question = _boost_question()
    pool = []
    # 15 source-only marked points at ranks 0..14 (reduced boost 1.15 —
    # content does NOT contain the answer turn, no quote)
    for i in range(15):
        pool.append({"id": f"mark-pt{i}",
                     "content": f"wall painting note {i} about the decor",
                     "session_id": "b-s1", "point_kind": "statement",
                     "lme_session_index": 1, "session_date": "2025-06-14",
                     "quote": "", "has_answer": True})
    # 10 verbatim-marked chunks at ranks 15..24 (full boost 1.5 — content
    # contains the answer turn verbatim)
    for i in range(10):
        pool.append({"id": f"ev-chunk{i}",
                     "content": "I painted the wall a light gray",
                     "session_id": "b-s1",
                     "point_kind": "session-transcript",
                     "lme_session_index": 1, "session_date": "2025-06-14",
                     "quote": "I painted the wall a light gray",
                     "has_answer": True})
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(question))
    # read-time census: 15 source-only points + 10 verbatim/raw chunks
    assert stats["marks_census"]["source_session"] == 25
    assert stats["marks_census"]["verbatim"] == 10
    assert stats["marks_census"]["raw_chunk"] == 10
    # #1945: the chunk fixtures' content IS the answer turn (carries the
    # gold "light gray") — the answer_string class (x2.0) fires on all 10;
    # the no-displacement invariant holds for ANY stronger class (ceiling
    # is factor-independent)
    assert stats["marks_census"]["answer_string"] == 10
    top20 = {h["id"] for h in boosted[:20]}
    # every marked POINT stays in top-20 (the boosted chunks cannot
    # redistribute evidence out of the reader's reach)
    assert all(f"mark-pt{i}" in top20 for i in range(15))
    # the verbatim chunks DID move up (the boost is not a no-op)
    assert "ev-chunk0" in top20


def test_evidence_boost_boundary_point_not_displaced():
    """Review F2 (C2 #1745) boundary fixture: the reproduced cross-class
    displacement — 19 unmarked fillers + a source-marked point at index 19
    (in top-20 pre-boost) + 5 verbatim chunks at indices 20-24 (higher
    factor). The OLD plain ascending sort demoted the point 19 -> 22 (out
    of top-20, evidence_recall@20 dropped 1 -> 0 with the boost ON); the
    position-ceiling promotion must keep the point at a position <= 19
    while STILL surfacing at least one verbatim chunk into top-20 (the
    boost is not a no-op)."""
    question = _boost_question()
    pool = [
        {"id": f"fill{i}", "content": f"unrelated filler chat {i}",
         "session_id": "b-s0", "point_kind": "statement",
         "lme_session_index": 0, "session_date": "2025-06-10",
         "quote": "", "has_answer": False}
        for i in range(19)
    ]
    # source-marked point at index 19 (evidence session, no quote)
    pool.append({"id": "source-pt",
                 "content": "The wall painting took all day",
                 "session_id": "b-s1", "point_kind": "statement",
                 "lme_session_index": 1, "session_date": "2025-06-14",
                 "quote": "", "has_answer": True})
    # 5 verbatim-marked chunks at indices 20-24 (full boost)
    for i in range(5):
        pool.append({"id": f"chunk{20 + i}",
                     "content": "I painted the wall a light gray",
                     "session_id": "b-s1",
                     "point_kind": "session-transcript",
                     "lme_session_index": 1, "session_date": "2025-06-14",
                     "quote": "I painted the wall a light gray",
                     "has_answer": True})
    # pre-boost: the source point IS in top-20 (index 19)
    assert pool[19]["id"] == "source-pt"
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(question))
    assert stats["marks_census"]["verbatim"] == 5
    assert stats["marks_census"]["source_session"] == 6
    # #1945: the chunk fixtures carry the gold "light gray" -> the
    # answer_string class (x2.0) fires on all 5 (stronger than the
    # docstring's verbatim x1.5); the position-ceiling property asserted
    # below is factor-independent
    assert stats["marks_census"]["answer_string"] == 5
    ids = [h["id"] for h in boosted]
    pos = ids.index("source-pt")
    # (a) the point is never demoted below its original pool index
    assert pos <= 19
    assert "source-pt" in ids[:20]
    # (b) the boost is not a no-op: at least one chunk entered top-20
    assert any(f"chunk{20 + i}" in ids[:20] for i in range(5))


def test_evidence_boost_stored_mark_fallback_source_class():
    """Review F11 (C2 #1745): a hit with a STORED ``has_answer=True`` but
    NO read-time marks (content/quote don't match any answer turn AND its
    session is not an evidence session at read time — ``mark_for`` returns
    all-False) falls back to the SOURCE-class factor — never verbatim
    (no full boost on ambiguous provenance), never unboosted (the stored
    mark is still evidence the extractor wrote). The stored-mark hit must
    move up past an identical unmarked control hit below it that does not
    move."""
    question = _boost_question()
    pool = [
        {"id": f"fill{i}", "content": f"unrelated filler chat {i}",
         "session_id": "b-s0", "point_kind": "statement",
         "lme_session_index": 0, "session_date": "2025-06-10",
         "quote": "", "has_answer": False}
        for i in range(20)
    ]
    # stored-mark hit at index 20: b-s0 (NOT an evidence session), no
    # quote, content does not contain the answer turn — all-False marks
    # at read time, but the STORED has_answer=True survives.
    pool.append({"id": "stored-pt",
                 "content": "unrelated filler chat stored",
                 "session_id": "b-s0", "point_kind": "statement",
                 "lme_session_index": 0, "session_date": "2025-06-10",
                 "quote": "", "has_answer": True})
    # identical unmarked control hit BELOW it (index 21)
    pool.append({"id": "control-pt",
                 "content": "unrelated filler chat control",
                 "session_id": "b-s0", "point_kind": "statement",
                 "lme_session_index": 0, "session_date": "2025-06-10",
                 "quote": "", "has_answer": False})
    boosted, stats = _apply_evidence_boost(pool, mark_for=mark_for_question(question))
    # read-time recompute found NOTHING (b-s0 is not an evidence session;
    # no quote; content does not contain the answer turn; no gold answer
    # string in content/quote/search_keys)
    assert stats["marks_census"] == {"source_session": 0, "verbatim": 0,
                                      "raw_chunk": 0, "answer_string": 0}
    ids = [h["id"] for h in boosted]
    stored_pos, control_pos = ids.index("stored-pt"), ids.index("control-pt")
    # source-class fallback: the stored-mark hit moved UP by the source
    # factor (never demoted below its original pool index — the
    # position-ceiling property), and outranks the identical unmarked
    # control that started BELOW it and does not move.
    assert stored_pos <= 20
    assert stored_pos < 20  # moved up, not just held
    assert control_pos == 21  # unmarked control did not move
    assert stored_pos < control_pos


def test_boost_before_recall_metrics(tmp_path, monkeypatch):
    """C2 (#1745): with the boost enabled, ``evidence_recall@k`` is
    reported over the BOOSTED pool (the marked point surfaces into
    pool[:20]) while the pre-boost ranking is preserved in
    ``ranked_ids_pre_boost`` (the C4 ablation surface). OFF by default: the
    same question reports 0.0 without the flag/env."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        q = _boost_question()
        sdk._create_point("statement", "I painted the wall a light gray",
                         id="evidence-pt", session_id="b-s1",
                         lme_question_id="boost_q", lme_session_index=1,
                         is_episodic=True, has_answer=True, status="draft",
                         quote="I painted the wall a light gray")
        for i in range(24):
            sdk._create_point("statement", f"unrelated filler chat {i}",
                             id=f"fill{i}", session_id="b-s0",
                             lme_question_id="boost_q", lme_session_index=0,
                             is_episodic=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            hits = [{"id": f"fill{i}",
                     "content": f"unrelated filler chat {i}",
                     "match_source": "tfidf"} for i in range(24)]
            hits.append({"id": "evidence-pt",
                         "content": "I painted the wall a light gray",
                         "match_source": "tfidf"})
            return hits

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        # default OFF: marked point at pool rank 25 -> evidence@20 = 0.0
        ret_off = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        assert ret_off["evidence_recall@k"]["20"] == 0.0
        assert ret_off["evidence_boost"]["applied"] is False
        assert ret_off["ranked_ids_pre_boost"] == ret_off["ranked_ids"]
        # ON: the boost surfaces it into pool[:20] -> evidence@20 = 1.0
        ret_on = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20,
                                       evidence_boost=True)
        assert ret_on["evidence_boost"]["applied"] is True
        assert ret_on["evidence_recall@k"]["20"] == 1.0
        assert "evidence-pt" in ret_on["ranked_ids"][:20]
        # pre-boost ranking preserved for the ablation (identical to OFF)
        assert ret_on["ranked_ids_pre_boost"] == ret_off["ranked_ids"]
        # env-enabled (the re-validation path: TORTOISE_LME_EVIDENCE_BOOST=1)
        monkeypatch.setenv("TORTOISE_LME_EVIDENCE_BOOST", "1")
        ret_env = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        assert ret_env["evidence_recall@k"]["20"] == 1.0
        # fail-safe gate (review P2-1): only 1/true/yes/on enables — a
        # garbage value must NOT flip the metric semantics
        monkeypatch.setenv("TORTOISE_LME_EVIDENCE_BOOST", "garbage")
        ret_garbage = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        assert ret_garbage["evidence_boost"]["applied"] is False
        monkeypatch.delenv("TORTOISE_LME_EVIDENCE_BOOST")
    finally:
        sdk.close()


def test_answer_string_evidence_recall_emitted(tmp_path, monkeypatch):
    """#1945: the retrieval leg emits the HONEST answer-availability metric
    per outcome — ``answer_string_evidence_recall@k`` (mark (d) #1763: gold
    answer string contained in the point's content/quote/search_keys) over
    the effective pool — the seam report.py aggregates as
    ``retrieval.answer_string_evidence_recall@k``. OFF by default (fail-safe,
    #1745): the answer-string-marked point ranks outside pool[:20] -> 0.0;
    with the boost ON the answer_string class (strongest multiplier)
    surfaces it -> 1.0 (the honest metric rides the BOOSTED pool, same
    surface as the legacy evidence_recall@k — C2 placement)."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        q = _boost_question()  # gold "light gray"
        sdk._create_point("statement", "I painted the wall a light gray",
                         id="evidence-pt", session_id="b-s1",
                         lme_question_id="boost_q", lme_session_index=1,
                         is_episodic=True, has_answer=True, status="draft",
                         quote="I painted the wall a light gray")
        for i in range(24):
            sdk._create_point("statement", f"unrelated filler chat {i}",
                             id=f"fill{i}", session_id="b-s0",
                             lme_question_id="boost_q", lme_session_index=0,
                             is_episodic=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                         retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            hits = [{"id": f"fill{i}",
                     "content": f"unrelated filler chat {i}",
                     "match_source": "tfidf"} for i in range(24)]
            hits.append({"id": "evidence-pt",
                         "content": "I painted the wall a light gray",
                         "match_source": "tfidf"})
            return hits

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        # OFF (default): the honest metric is EMITTED with the marked point
        # outside pool[:20] -> 0.0 at every k (1 marked, 0 surfaced)
        ret_off = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        aser_off = ret_off["answer_string_evidence_recall@k"]
        assert aser_off["5"] == 0.0
        assert aser_off["20"] == 0.0
        assert ret_off["evidence_boost"]["applied"] is False
        # ON: the answer_string class (x2.0) surfaces the point -> 1.0
        ret_on = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20,
                                       evidence_boost=True)
        assert ret_on["answer_string_evidence_recall@k"]["20"] == 1.0
        # the honest metric rides the BOOSTED pool (legacy metric agrees)
        assert ret_on["evidence_recall@k"]["20"] == 1.0
        assert ret_on["evidence_boost"]["applied"] is True
        assert ret_on["evidence_boost"]["marks_census"]["answer_string"] == 1
        # pre-boost ranking preserved for the ablation (identical to OFF)
        assert ret_on["ranked_ids_pre_boost"] == ret_off["ranked_ids"]
    finally:
        sdk.close()


def test_evidence_boost_rejects_invalid_multipliers():
    """C2 (review P1-2 + F9): a boost factor < 1.0 or NON-FINITE is
    rejected at the function boundary — 0.0 would ZeroDivide the rank
    scaling, a negative factor would silently invert the pool order, and
    NaN/Inf would poison every sort key (NaN passes the < 1.0 comparison;
    inf zeroes every key) — review F9 pins the isfinite guard."""
    pool = _boost_pool(5)
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_verbatim=0.0)
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_source=-1.0)
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_verbatim=float("nan"))
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_source=float("inf"))
    # #1945: the answer-string class gets the same boundary guard
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_answer_string=0.0)
    with pytest.raises(ValueError, match=r"must be >= 1.0"):
        _apply_evidence_boost(pool, mark_for=mark_for_question(_boost_question()),
                              boost_answer_string=float("nan"))
    # env multipliers outside [0,1] are honored (the rerank._env_float
    # MMR-lambda clamp must NOT swallow the 1.5/1.15 defaults)
    import os as _os
    _os.environ["TORTOISE_LME_EVIDENCE_BOOST_VERBATIM"] = "1.2"
    try:
        from tools.longmem_eval.rerank import _env_boost_float
        assert _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                1.5) == 1.2
        assert _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                1.5) == 1.2  # no [0,1] clamp
        _os.environ["TORTOISE_LME_EVIDENCE_BOOST_VERBATIM"] = "0.5"
        assert _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                1.5) == 1.5  # < 1.0 -> default
        # review F9: NaN/Inf fall back to the default (never poisoned keys)
        _os.environ["TORTOISE_LME_EVIDENCE_BOOST_VERBATIM"] = "nan"
        assert _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                1.5) == 1.5
        _os.environ["TORTOISE_LME_EVIDENCE_BOOST_VERBATIM"] = "inf"
        assert _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                1.5) == 1.5
    finally:
        _os.environ.pop("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM", None)


# ── Task 0 (#1745): ranked ids + evidence-turn matches ──────────────────────


def test_ranked_ids_populated(tmp_path, monkeypatch):
    """Task 0 (#1745): ``retrieve_for_question`` fills ``ranked_ids`` /
    ``evidence_turn_matches`` on the hybrid arm (the pilot's context
    composition was unreconstructable — 0/50 populated)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini()
                 if x["question_id"] == "mini_ie_user_001")
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        assert ret["ranked_ids"] == [h["id"] for h in ret["hits"]]
        assert ret["ranked_ids"]
        assert ret["ranked_ids_pre_boost"] == ret["ranked_ids"]
        assert isinstance(ret["evidence_turn_matches"], list)
        # the deterministic evidence-turn ids that surface in the pool
        # appear in the matches (turn recall@5 == 1.0 on this question)
        ev_ids = {
            f"lme:mini_ie_user_001:s{si}:t{ti}"
            for si, session in enumerate(q["haystack_sessions"])
            for ti, turn in enumerate(session)
            if turn.get("has_answer")
        }
        assert ev_ids & set(ret["ranked_ids"])
        assert (ev_ids & set(ret["ranked_ids"])
                <= set(ret["evidence_turn_matches"]))
    finally:
        sdk.close()


# ── C5 (#1745): max_chunks_per_session 2 -> 3 ───────────────────────────────


def test_max_chunks_per_session_three(tmp_path, monkeypatch):
    """C5 (#1745): the DEFAULT per-session chunk cap is 3 — pool + context
    respect the 3/session cap and session recall stays stable (H4
    regression: the evidence chunk is not capped out at 2)."""
    from tools.longmem_eval import retrieve as rtr

    assert rtr.DEFAULT_MAX_CHUNKS_PER_SESSION == 3
    q = {
        "question_id": "cap3_q", "question_type": "single-session-user",
        "question": "What is the name of the cat?", "answer": "Whiskers",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["cap-s0", "cap-s1"],
        "haystack_dates": ["2025-06-10", "2025-06-12"],
        "answer_session_ids": ["cap-s1"],
        "haystack_sessions": [
            [{"role": "user", "content": f"filler topic {i} details",
              "has_answer": False} for i in range(8)],
            [{"role": "user", "content": "the cat is named Whiskers",
              "has_answer": True}],
        ],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        # 4 raw chunks from the filler session (all rank above the evidence
        # chunk) + the containment-marked evidence chunk from the answer
        # session — a pool where the 2-cap would starve the evidence chunk
        for ci in range(4):
            sdk._create_point("session-transcript", f"filler chunk {ci}",
                             id=f"c{ci}", session_id="cap-s0",
                             lme_question_id="cap3_q", lme_session_index=0,
                             is_episodic=True, has_answer=False,
                             status="draft")
        sdk._create_point("session-transcript", "the cat is named Whiskers",
                         id="ev-chunk", session_id="cap-s1",
                         lme_question_id="cap3_q", lme_session_index=1,
                         is_episodic=True, has_answer=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            hits = [{"id": f"c{ci}", "content": f"filler chunk {ci}",
                     "match_source": "tfidf"} for ci in range(4)]
            hits.append({"id": "ev-chunk",
                         "content": "the cat is named Whiskers",
                         "match_source": "tfidf"})
            return hits

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        per_session: dict[str, int] = {}
        for h in ret["hits"]:
            if _is_raw_chunk(h):
                per_session[h["session_id"]] = (
                    per_session.get(h["session_id"], 0) + 1)
        assert all(v <= 3 for v in per_session.values())
        # 3 of s0's 4 chunks survive the cap (2 was capping the evidence)
        assert per_session.get("cap-s0", 0) == 3
        assert ret["dedup_stats"]["chunks_capped"] == 1
        assert ret["session_recall@k"]["20"] == 1.0
        # the reader context respects the same cap
        ctx_chunks = [h for h in ret["context_points"]
                      if _is_raw_chunk(h) and h["session_id"] == "cap-s0"]
        assert len(ctx_chunks) <= 3
    finally:
        sdk.close()


def test_evidence_denominator_points_only(tmp_path, monkeypatch):
    """D5 (R1 #1540): a question with containment-marked chunks but no
    marked extracted points → evidence_recall@k is N/A (None) while
    chunk_evidence_recall@k is real and non-vacuous — the denominator split
    removes the granularity-bias confound."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    def _fake(model, conversation, **kw):
        # the extractor produces NOTHING — only the containment-marked
        # chunks carry evidence
        return {"payload": {"entities": [], "events": [], "points": [],
                            "operators": []},
                "minted_kinds": [], "supersessions": [], "errors": [],
                "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake)
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        ingest_haystack_v2(sdk, q, model=object(), chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        # no extracted (non-chunk) marked points → N/A, never a forced 0.0
        assert ret["evidence_recall@k"]["5"] is None
        # the raw-chunk containment view is real: the evidence chunk (s1:c1
        # contains "My favorite board game is Catan.") surfaces in top-5
        assert isinstance(ret["chunk_evidence_recall@k"]["5"], float)
        assert ret["chunk_evidence_recall@k"]["5"] > 0.0
    finally:
        sdk.close()


def test_reader_context_contains_chunk_evidence(tmp_path, monkeypatch):
    """H1 regression guard (C1 #1745): when the evidence lives in a raw
    chunk ranked BELOW 20 points, the rank-interleaved assembly still puts
    it in the reader context (points-first starved it entirely)."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        q = _boost_question()
        q["question_id"] = "chunk-ev-q"
        # 25 unmarked extracted points + ONE containment-marked evidence
        # chunk (session b-s1, chunk_turns=1 transcript)
        for i in range(25):
            sdk._create_point("statement", f"unrelated filler chat {i}",
                             id=f"fill{i}", session_id="b-s0",
                             lme_question_id="chunk-ev-q",
                             lme_session_index=0, is_episodic=True,
                             status="draft")
        sdk._create_point("session-transcript",
                         "I painted the wall a light gray",
                         id="evidence-chunk", session_id="b-s1",
                         lme_question_id="chunk-ev-q", lme_session_index=1,
                         is_episodic=True, has_answer=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            hits = [{"id": f"fill{i}",
                     "content": f"unrelated filler chat {i}",
                     "match_source": "tfidf"} for i in range(25)]
            hits.append({"id": "evidence-chunk",
                         "content": "I painted the wall a light gray",
                         "match_source": "tfidf"})
            return hits

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        ret = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        # 26-item pool; the chunk ranks at 26 — points-first would drop it
        # (20 points precede), rank-interleave includes it (cap 40)
        assert "evidence-chunk" in [h["id"] for h in ret["context_points"]]
        assert ret["context_point_count"] == 26
        # the POOL metric is the upper bound: the chunk ranks outside
        # pool[:20] (chunk_evidence_recall@20 = 0.0 is honest — C1's
        # reader_evidence surface is what moved)
        assert ret["chunk_evidence_recall@k"]["20"] == 0.0
        assert ret["reader_evidence@k"]["20"] is None  # no marked points
    finally:
        sdk.close()


def test_recall_metrics_turn_evidence_semantics_pinned():
    """#1948: pins the turn-vs-evidence denominator semantics —
    ``turn_recall@k`` and ``evidence_recall@k`` are THE SAME formula (marked
    non-chunk hits in top-k / evidence_point_count) whenever evidence points
    exist (the reval3 0.722-vs-0.299 aggregate split is a denominator/
    population artifact, not a retrieval phenomenon); on degraded questions
    with zero evidence points, evidence_recall@k is None (M6) and
    turn_recall@k falls back to the DETERMINISTIC answer-turn binary."""
    hits = [
        {"id": f"h{i}", "session_id": f"s{i % 2}",
         "has_answer": i < 3, "point_kind": "statement"}
        for i in range(10)
    ]
    # healthy: 5 evidence points exist, 3 marked hits in top-10 — the pair
    # is numerically identical (same formula, same denominator).
    # #2516 (C1): the return arity grew by the gold-cutoff variant's
    # per-question fraction (``session_recall@n_gold``). Unpack it here — a
    # stale 4-tuple unpack is a ValueError, so this line is the guard that the
    # variant's shape stays wired to every caller of this helper.
    session, turn, ev, chunk, at_gold = _recall_metrics(
        hits, ks=(10,), answer_sessions={"s0"},
        evidence_turn_ids=set(), evidence_point_count=5,
        chunk_evidence_point_count=0)
    assert turn["10"] == ev["10"] == 3 / 5
    assert session["10"] == 1.0
    assert chunk["10"] is None
    # one gold session → N_gold=1 → top-1 holds h0 ("s0") → 1/1.
    assert at_gold == 1.0
    # degraded: 0 evidence points → evidence is None; turn falls back to
    # the binary answer-turn match (h2 is in top-10, h99 is not → 1/2).
    session, turn, ev, chunk, at_gold = _recall_metrics(
        hits, ks=(10,), answer_sessions={"s0"},
        evidence_turn_ids={"h2", "h99"}, evidence_point_count=0,
        chunk_evidence_point_count=0)
    assert ev["10"] is None
    assert turn["10"] == 0.5
    assert at_gold == 1.0
    # degraded + no answer-turn ids either → both None (never forced 0.0).
    session, turn, ev, chunk, at_gold = _recall_metrics(
        hits, ks=(10,), answer_sessions={"s0"},
        evidence_turn_ids=set(), evidence_point_count=0,
        chunk_evidence_point_count=0)
    assert ev["10"] is None
    assert turn["10"] is None
    assert at_gold == 1.0
    # no gold session → the variant is NOT ELIGIBLE (None), never a
    # fabricated 1.0 — the official ``all([])`` edge is not minted here.
    assert _recall_metrics(
        hits, ks=(10,), answer_sessions=set(),
        evidence_turn_ids=set(), evidence_point_count=5,
        chunk_evidence_point_count=0)[4] is None


def test_reader_surface_counts_context_evidence_beyond_pool_k(tmp_path, monkeypatch):
    """#1948: ``reader_surface@k`` is the honest reader-surface measure —
    evidence-bearing content (points AND chunks) in the FULL reader context
    counts as read even when it ranks beyond pool[:k] (the reval3
    rank-31-chunk case: in context, answered correctly, chunk@20 = 0.0).
    The pool@k metrics undercount the rank-(20, context-cap] window; the
    legacy metrics are unchanged."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        q = _boost_question()
        q["question_id"] = "reader-surface-q"
        # 24 unmarked extracted points + a marked point at rank 25 + a
        # marked chunk at rank 26 — both evidence-bearing items sit in the
        # rank-(20, 40] window the pool@20 metrics cannot see.
        for i in range(24):
            sdk._create_point("statement", f"unrelated filler chat {i}",
                             id=f"fill{i}", session_id="b-s0",
                             lme_question_id="reader-surface-q",
                             lme_session_index=0, is_episodic=True,
                             status="draft")
        sdk._create_point("statement", "I painted the wall a light gray",
                         id="evidence-pt", session_id="b-s1",
                         lme_question_id="reader-surface-q",
                         lme_session_index=1, is_episodic=True,
                         has_answer=True, status="draft")
        sdk._create_point("session-transcript",
                         "I painted the wall a light gray",
                         id="evidence-chunk", session_id="b-s1",
                         lme_question_id="reader-surface-q",
                         lme_session_index=1, is_episodic=True,
                         has_answer=True, status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            hits = [{"id": f"fill{i}",
                     "content": f"unrelated filler chat {i}",
                     "match_source": "tfidf"} for i in range(24)]
            hits.append({"id": "evidence-pt",
                         "content": "I painted the wall a light gray",
                         "match_source": "tfidf"})
            hits.append({"id": "evidence-chunk",
                         "content": "I painted the wall a light gray",
                         "match_source": "tfidf"})
            return hits

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        ret = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        # 26-item pool; both marked items rank beyond pool[:20] but inside
        # the default 40-item context cap — the reader saw them.
        assert ret["context_point_count"] == 26
        ctx_ids = {h["id"] for h in ret["context_points"]}
        assert {"evidence-pt", "evidence-chunk"} <= ctx_ids
        # legacy pool metrics: honest about pool[:20] — both miss
        assert ret["evidence_recall@k"]["20"] == 0.0
        assert ret["chunk_evidence_recall@k"]["20"] == 0.0
        assert ret["reader_evidence@k"]["20"] == 0.0  # points-only, [:20]
        # the reader-surface metric: 2/2 evidence-bearing items were in the
        # reader's ACTUAL context, at every k (k-independent by construction)
        assert ret["reader_surface@k"]["20"] == 1.0
        assert ret["reader_surface@k"]["5"] == 1.0
    finally:
        sdk.close()


def test_reader_surface_vacuity_is_none(tmp_path, monkeypatch):
    """#1948: on a question with NO evidence-bearing content at all, the
    reader-surface denominator is empty → N/A (None), mirroring
    evidence_recall@k (M6 — "no evidence exists" stays distinguishable)."""
    from tools.longmem_eval import retrieve as rtr

    sdk = _fresh_sdk(tmp_path)
    try:
        q = _boost_question()
        q["question_id"] = "reader-surface-vac"
        for i in range(5):
            sdk._create_point("statement", f"unrelated filler chat {i}",
                             id=f"fill{i}", session_id="b-s0",
                             lme_question_id="reader-surface-vac",
                             lme_session_index=0, is_episodic=True,
                             status="draft")

        def _fake_search(sdk_, query, limit, *, leg_trace=None,
                     retrieval_budget_ms=None,
                         entity_types=("point",), recency_fields=None,
                         recency_boost=0.0):
            return [{"id": f"fill{i}",
                     "content": f"unrelated filler chat {i}",
                     "match_source": "tfidf"} for i in range(5)]

        monkeypatch.setattr(rtr, "hybrid_search", _fake_search)
        ret = retrieve_for_question(sdk, q, ks=(5, 20), top_k=20)
        assert ret["reader_surface@k"]["20"] is None
        assert ret["reader_surface@k"]["5"] is None
    finally:
        sdk.close()


def test_reader_evidence_recall_diagnostic(tmp_path, monkeypatch):
    """C4 (#1745): ``reader_evidence@k`` ≈ ``evidence@k`` on the mini
    fixture — the pool->context drop is ~0 after C1 (evidence in the pool
    reaches the reader context)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        for k in (5, 10, 20):
            ev = ret["evidence_recall@k"][str(k)]
            rre = ret["reader_evidence@k"][str(k)]
            if ev is not None:
                assert rre == ev  # no pool->context drop on the mini
        # the honest reader-surface keys exist and are populated
        assert ret["reader_evidence@k"]["20"] == 1.0
    finally:
        sdk.close()


def test_reader_surface_survives_run_evaluation(tmp_path):
    """#1948 (review P1): the runner's outcome allowlist copies
    ``reader_surface@k`` end-to-end — run_evaluation outcomes AND the
    report's retrieval block carry the metric (the deliverable is emitted
    in real runs, not only in retrieve_for_question's raw dict)."""
    q = _mini()[0]
    outcomes, report = run_evaluation(
        [q], reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
        split="s", work_dir=str(tmp_path), max_context_tokens=3000,
    )
    assert len(outcomes) == 1
    assert "reader_surface@k" in outcomes[0]
    assert "reader_evidence@k" in outcomes[0]
    r = report["retrieval"]
    assert "reader_surface@k" in r
    assert "reader_surface_n@k" in r


def test_degenerate_knobs_raise():
    """R6 (R1 #1540): degenerate knob values raise at the function
    boundary — never a silent run (a 0 chunk cap deletes the raw leg; a 0
    context cap empties the reader context)."""
    with pytest.raises(ValueError, match="max_chunks_per_session"):
        _dedup_pool([], max_chunks_per_session=0)
    with pytest.raises(ValueError, match="max_context_tokens"):
        _assemble_context([], top_k=20, max_context_tokens=0)


# ── R1 #1540: read-path wiring (D6) + knobs (D7) ──────────────────────────

class _RecordingReader(MockReader):
    """Captures run_evaluation's reader.answer kwargs."""

    def __init__(self):
        super().__init__()
        self.calls: list[dict] = []

    def answer(self, **kw):
        self.calls.append(dict(kw))
        return super().answer(**kw)


def test_reader_receives_capped_context(tmp_path):
    """D6 (R1 #1540) + C1 (#1745): the reader consumes EXACTLY the
    budget-capped, rank-interleaved context (ret["context_points"]), not
    the full pool — and the rendered token estimate stays under the cap."""
    reader = _RecordingReader()
    q = _mini()[0]
    run_evaluation(
        [q], reader=reader, judge=MockJudge(), ks=(5, 10, 20), top_k=20,
        split="s", work_dir=str(tmp_path), max_context_tokens=3000,
    )
    assert len(reader.calls) == 1
    context_hits = reader.calls[0]["context_hits"]
    assert context_hits  # evidence reaches the reader
    text = render_context(context_hits, question_date=q.get("question_date") or None)
    assert _estimate_tokens(text) <= 3000
    # rank-interleaved: the reader context is a rank-order prefix of the
    # pool (no points-first tiering — chunks interleave at their rank)
    assert len(context_hits) <= 20
    # an identical fresh ingest reproduces the retrieval contract (the
    # pipeline is deterministic: embedded TF-IDF + mocked reader/judge)
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    max_context_tokens=3000)
        assert [h["id"] for h in context_hits] == \
            [h["id"] for h in ret["context_points"]]
    finally:
        sdk.close()


def test_knob_cli_flags(tmp_path, monkeypatch):
    """R1 knobs thread through the CLI into ingest + methodology (the
    report does not carry per-question ingest stats — assert via the
    captured kwarg + methodology)."""
    import tools.longmem_eval.run as run_mod
    from tools.longmem_eval.ingest import ingest_haystack as _orig_ingest

    captured = {}

    def _capture(sdk, question, **kw):
        captured["chunk_turns"] = kw.get("chunk_turns")
        return _orig_ingest(sdk, question, **kw)

    monkeypatch.setattr(run_mod, "ingest_haystack", _capture)
    out = tmp_path / "report.json"
    report = run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                       "--mock", "--skip-preflight",
                       "--chunk-turns", "4", "--context-cap", "5000",
                       "--max-chunks-per-session", "1", "--output", str(out)])
    assert captured["chunk_turns"] == 4
    m = report["methodology"]
    assert m["chunk_turns"] == 4
    assert m["context_token_cap"] == 5000
    assert m["max_chunks_per_session"] == 1


def test_knob_env_vars(tmp_path, monkeypatch):
    """The TORTOISE_LME_* env surface works without CLI flags (mirrors the
    --reader-model/env pattern)."""
    monkeypatch.setenv("TORTOISE_LME_CHUNK_TURNS", "3")
    monkeypatch.setenv("TORTOISE_LME_CONTEXT_CAP", "6000")
    monkeypatch.setenv("TORTOISE_LME_MAX_CHUNKS_PER_SESSION", "1")
    report = run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                       "--mock", "--skip-preflight"])
    m = report["methodology"]
    assert m["chunk_turns"] == 3
    assert m["context_token_cap"] == 6000
    assert m["max_chunks_per_session"] == 1


def test_knob_cli_validation():
    """Degenerate knob values are rejected at the CLI (argparse type guard)
    with a non-zero exit and a clear message — never a silent run."""
    import subprocess
    import sys

    base = [sys.executable, "-m", "tools.longmem_eval.run", "--data",
            str(MINI), "--limit", "1", "--mock"]
    for flag, bad in (("--chunk-turns", "0"), ("--chunk-turns", "-1"),
                      ("--max-chunks-per-session", "0"), ("--context-cap", "0")):
        r = subprocess.run(
            [*base, flag, bad], capture_output=True, text=True,
            cwd=str(Path(__file__).parent.parent))
        assert r.returncode != 0, f"{flag} {bad} must be rejected"
        assert flag in r.stderr, f"{flag} {bad}: missing clear message"
    # C2 (review F9): boost multipliers < 1.0 OR non-finite (NaN/Inf) are
    # rejected at the run layer (SystemExit) — 0.0 would ZeroDivide the
    # rank scaling, a negative would invert the pool, NaN/Inf poison keys.
    # The fail-loud message names the ENV knob (the run-layer resolver's
    # contract); the CLI flag itself is argparse-typed float.
    for flag, bad in (("--evidence-boost-verbatim", "0.5"),
                      ("--evidence-boost-verbatim", "nan"),
                      ("--evidence-boost-source", "inf")):
        r = subprocess.run(
            [*base, flag, bad], capture_output=True, text=True,
            cwd=str(Path(__file__).parent.parent))
        assert r.returncode != 0, f"{flag} {bad} must be rejected"
        assert "EVIDENCE_BOOST" in r.stderr, \
            f"{flag} {bad}: missing clear message"


def test_report_methodology_records_r1_knobs():
    """D7 (R1 #1540): outcomes_to_report methodology carries the three knob
    values + the updated retrieval/recall_definition/reader_context_format
    strings."""
    outcomes = [{
        "question_id": "q-knob-1",
        "question_type": "single-session-user",
        "question_date": "2024-01-15",
        "label": True,
        "hypothesis": "h",
        "session_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "turn_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "evidence_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "chunk_evidence_recall@k": {"5": 0.5, "10": 0.5, "20": 0.5},
        "n_ingest_errors": 0,
        "context_tokens": 120,
        "context_point_count": 3,
        "retrieval_latency_ms": 11.0,
        "reader_latency_ms": 22.0,
        "judge_latency_ms": 33.0,
        "total_ms": 66.0,
    }]
    report = outcomes_to_report(
        outcomes, reader_model="r", judge_model="j", ks=(5, 10, 20),
        top_k=20, split="s",
        r1_knobs={"chunk_turns": 2, "context_token_cap": 8000,
                  "max_chunks_per_session": 2},
        dataset_semantics_audit=_trusted_audit())
    m = report["methodology"]
    assert m["chunk_turns"] == 2
    assert m["context_token_cap"] == 8000
    assert m["max_chunks_per_session"] == 2
    assert "turn-granular raw chunks" in m["retrieval"]
    assert "DEDUPED" in m["recall_definition"]
    assert "chunk_evidence_recall@k" in m["recall_definition"]
    # C1 (#1745): the reader-context format string records the
    # rank-interleaved assembly (points-first deliberately reversed)
    assert "rank-interleaved" in m["reader_context_format"]
    assert "points-first" not in m["reader_context_format"]
    # C2 (#1745): the recall definition records the boosted-pool semantics
    assert "boosted pool" in m["recall_definition"]
    assert "reader_evidence@k" in m["recall_definition"]
    assert "chunk_turns" in m["extraction_approach"]


def test_r1_knobs_threaded_dispatch(tmp_path):
    """The --workers > 1 path with R1 knobs: every question completes
    exactly once (no duplicates/losses), and the checkpoint written during
    the run loads back and resumes cleanly."""
    cp = tmp_path / "state.json"
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path), workers=4,
                  chunk_turns=1, max_context_tokens=4000,
                  max_chunks_per_session=1, checkpoint=str(cp))
    outcomes, report = run_evaluation(_mini()[:2], **kwargs)
    assert len(outcomes) == 2
    assert len({o["question_id"] for o in outcomes}) == 2  # no dupes/losses
    assert report["n_failed"] == 0
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert len(saved["outcomes"]) == 2
    # resume: completed questions are skipped and continue cleanly (thread
    # completion order is nondeterministic — compare as sets)
    outcomes2, _ = run_evaluation(_mini()[:2], **kwargs)
    assert {o["question_id"] for o in outcomes2} == \
        {o["question_id"] for o in outcomes}
    by_qid = {o["question_id"]: o for o in outcomes2}
    for o in outcomes:
        assert by_qid[o["question_id"]]["label"] == o["label"]


# ── R1 #1540: granularity sweep micro-test (run protocol step 2) ──────────

def test_granularity_sweep_ci(tmp_path, monkeypatch):
    """Run protocol step 2 (R1 #1540): the 3-point sweep (chunk_turns
    {1,2,4}) completes in v2 mode with a mocked extractor over the mini
    fixture, respects the context cap, holds per-session dedup, and selects
    the same deterministic winner on consecutive runs."""
    import hashlib

    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.sweep_granularity import run_sweep

    def _fake_extract(model, conversation, **kw):
        # each session's extracted point CONTAINS the session verbatim → the
        # evidence marks are non-vacuous and the selection metric is
        # actually knob-responsive (points + chunks compete for the pool)
        content = " ".join(t["content"] for t in conversation)
        pid = "pt_" + hashlib.sha256(content.encode()).hexdigest()[:12]
        return {"payload": {"entities": [], "events": [],
                            "points": [{"id": pid, "content": content,
                                        "pointKind": "statement"}],
                            "operators": []},
                "minted_kinds": [], "supersessions": [], "errors": [],
                "warnings": []}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    _pin_no_embedder(monkeypatch)  # #4821: the waived-leg status must be fixed

    def _run():
        return run_sweep(
            _mini(), chunk_turns_values=(1, 2, 4), context_cap=8000,
            max_chunks_per_session=2, ingest_mode="v2",
            reader=MockReader(), judge=MockJudge(),
            ks=(5, 10, 20), work_dir=str(tmp_path),
            # #4821: the sweep takes the SAME explicit waiver the rest of the
            # suite takes (``--skip-preflight``) — its subject is the wiring +
            # the D2 selection rule, not the dense leg. The env is PINNED below
            # so the recorded status is deterministic either way: a waiver on a
            # host WITH an embedder records 'enabled', not 'unavailable'.
            dense_leg_required=False,
        )

    results, winner = _run()
    assert [r["chunk_turns"] for r in results] == [1, 2, 4]
    assert all(r["n_completed"] == 5 for r in results)
    assert all(r["context_tokens_mean"] <= 8000 for r in results)
    assert winner is not None
    assert winner["chunk_turns"] in (1, 2, 4)
    # #4821: the waived leg is RECORDED on every cell (never silent)
    assert all(r["vector_strategy"] == "unavailable" for r in results)
    # determinism: two consecutive runs select the same winner
    _, winner2 = _run()
    assert winner2["chunk_turns"] == winner["chunk_turns"]
    # per-session dedup holds across sweep granularities: on a fresh ingest
    # at chunk_turns=1 (3 chunks per 3-turn session) the pool keeps ≤ 2
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_msr_002")
        ingest_haystack(sdk, q, chunk_turns=1)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    max_chunks_per_session=2)
        per_session = {}
        for h in ret["hits"]:
            if _is_raw_chunk(h):
                per_session[h["session_id"]] = per_session.get(h["session_id"], 0) + 1
        assert all(v <= 2 for v in per_session.values())
    finally:
        sdk.close()


# ── #4821: the sweep cannot bypass the dense-leg gate ─────────────────────
#
# `sweep_granularity.py` was a SECOND CLI entry point into the harness that
# called `run_evaluation(...)` directly (line 105), so it never ran the
# dense-leg pre-flight that `run.py`'s `run_main` gates every run with
# (R3 #1542, fail-closed since #4718). In an env with no embedder it
# completed KEYWORD-ONLY and printed `SELECTED granularity: chunk_turns = X`
# — the only artifact an operator sees, since per-cell reports are not saved
# — handing a degraded instrument's choice to the pilot (step 3) and the
# 500-Q run (step 5).
#
# The gate now runs in `run_sweep` through the SAME seam `run_main` uses
# (`gate_dense_leg` → `run_measured_evaluation`), so there is one path to a
# measurement and one place the dense-leg status is threaded from. A THIRD
# entry point cannot quietly re-introduce the class:
# `test_no_entry_point_bypasses_the_dense_leg_gate` fails if any module in
# the package calls `run_evaluation` directly.


def _pin_no_embedder(monkeypatch):
    """The env #4718 makes fatal: the pinned model cannot load."""
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))


def test_sweep_granularity_requires_dense_leg_by_default(monkeypatch, capsys):
    """#4821 (a) THE BYPASS: a sweep with the default posture and no
    embedder fails closed BEFORE any cell runs, with the gate's own
    attributable message — no keyword-only table, no selected granularity.

    RED when the fix is deleted: pre-fix, ``run_sweep`` called
    ``run_evaluation`` directly, so no SystemExit happened and every cell
    completed keyword-only."""
    import tools.longmem_eval.sweep_granularity as sg

    _pin_no_embedder(monkeypatch)
    cells: list[int] = []
    monkeypatch.setattr(sg, "run_measured_evaluation",
                        lambda *a, **k: cells.append(1))
    with pytest.raises(SystemExit) as ei:
        sg.run_sweep(_mini(), chunk_turns_values=(1,), ingest_mode="v2",
                     reader=MockReader(), judge=MockJudge(), limit=1)
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "EMBEDDER PRE-FLIGHT FAILED" in err
    assert "no_embedder" in err
    assert "NO measurement" in err
    assert cells == [], "a cell ran despite the failed gate"


# ── #4821 review P2 (cycle 3): the SEAM's refusals are the mechanism ──────
#
# `run_measured_evaluation` is the durable half of this PR: it is what makes
# a FUTURE entry point — one nobody has written yet — unable to reach a
# measurement by forgetting the gate (`gate_dense_leg`'s docstring advertises
# exactly that, `run.py`: "an entry point **cannot forget the gate**"), and it
# is what the description reports as asserted. It was not: `rg` found ZERO
# references to `run_measured_evaluation` outside `run.py` except two
# `monkeypatch.setattr` sites that REPLACE the seam — so its body was
# unreachable from the suite, and both `ValueError` branches could be deleted
# with every test still green (PIT's `Remove Conditionals`/`Empty returns`
# class: a deleted validation branch that no test reds on is unpinned, however
# correct it reads).


def test_run_measured_evaluation_refuses_a_forgotten_gate(monkeypatch):
    """#4821 review P2 — the seam refuses a forgotten gate, and still permits
    a real gate answer.

    RED when either `ValueError` branch in `run_measured_evaluation` is
    deleted: the refusal becomes `run_evaluation(...,
    embedder_status=None)`, which is R3 #1542 D5's *programmatic*
    `reason="not_checked"` default — i.e. #4821's exact posture (a
    keyword-only run with no gate) restored silently for every entry point
    that does not exist yet. RED-as-`DID-NOT-RAISE` for the branch under test.

    Hermetic: `run_evaluation` is replaced with a recorder, so this exercises
    the seam's own validation only — no dataset, DB, embedder or network.
    """
    import tools.longmem_eval.run as runner

    calls: list[dict] = []

    def _recording_run_evaluation(instances, **kwargs):
        calls.append(kwargs)
        return [], {}

    monkeypatch.setattr(runner, "run_evaluation", _recording_run_evaluation)

    # (1) THE omission #4821 is about: the gate never ran, so there is no
    #     status to hand on. `None` must not fall through to D5's default.
    with pytest.raises(ValueError, match="requires the status dict returned by"):
        runner.run_measured_evaluation([], embedder_status=None)

    # (2) a status that was not produced by the gate is refused for its SHAPE,
    #     not crashed on via `.get()` — `reason` is the key the D5 arm reads.
    with pytest.raises(ValueError, match="requires the status dict returned by"):
        runner.run_measured_evaluation([], embedder_status={"available": True})
    with pytest.raises(ValueError, match="requires the status dict returned by"):
        runner.run_measured_evaluation([], embedder_status="available")

    # (3) R3 #1542 D5's `not_checked` marker is the PROGRAMMATIC posture, not
    #     a measurement posture — the seam refuses it by name.
    with pytest.raises(ValueError, match="not_checked"):
        runner.run_measured_evaluation(
            [], embedder_status={"available": False, "reason": "not_checked"})

    assert calls == [], "a refused status still reached run_evaluation"

    # (4) … and the seam is not a blanket refusal: a real gate answer reaches
    #     the runner, threaded as `embedder_status`. Without this arm, a seam
    #     mutated to always raise would satisfy every assertion above.
    status = {"available": True, "reason": None, "model": "pinned"}
    assert runner.run_measured_evaluation([], embedder_status=status) == ([], {})
    assert calls == [{"embedder_status": status}]


def test_sweep_granularity_waiver_labels_but_never_selects(
        monkeypatch, tmp_path, capsys):
    """#4821 (b)+(c): the ``--skip-preflight`` waiver still lets the sweep
    run (the documented debugging/offline escape hatch), but the receipt can
    never read as a measurement — each cell's ``vector_strategy`` /
    ``embedding_coverage`` rolled up from that cell's per-question outcomes,
    and the winner line never uses the SELECTED vocabulary.

    RED when the fix is deleted: pre-fix the cells carried no dense-leg
    fields at all and the winner was printed as ``SELECTED granularity``
    from a keyword-only run."""
    import tools.longmem_eval.sweep_granularity as sg

    _pin_no_embedder(monkeypatch)
    results, _winner = sg.run_sweep(
        _mini(), chunk_turns_values=(1,), context_cap=8000,
        ingest_mode="deterministic", reader=MockReader(), judge=MockJudge(),
        limit=1, work_dir=str(tmp_path), dense_leg_required=False)
    assert results
    # (c) the receipt cannot claim density it did not measure
    assert results[0]["vector_strategy"] == "unavailable"
    # The coverage witness is DETERMINISTIC here, not a disjunction: the
    # pinned no-embedder env writes every point without an embedding, so the
    # cell's rolled-up write-time coverage is exactly 0.0. `in (None, 0.0)`
    # was satisfied by a permanently-None field and could not fail (#4821
    # review P1): `embedding_coverage` is a PER-QUESTION metric, so reading
    # it off the aggregate `report["retrieval"]` always produced None.
    assert results[0]["embedding_coverage"] == 0.0
    assert results[0]["points_total"] > 0
    assert results[0]["points_embedded"] == 0
    assert sg._dense_leg_verified(results) is False
    capsys.readouterr()
    # (b) ... and the artifact says so, in the operator's own vocabulary
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000, measured=False,
                     results=results)
    out = capsys.readouterr()
    assert "SELECTED granularity" not in out.out
    assert "NOT A MEASUREMENT" in out.err
    assert "UNMEASURED candidate granularity" in out.out
    # The evidence flag is a REQUIRED keyword (PEP 3102) with no default: a
    # caller that forgets it must fail loudly instead of being handed the
    # SELECTED vocabulary by omission — the same permissive-default shape
    # this module exists to remove. #4821 review P2.
    #
    # What makes the arm below discriminating is that the call names NEITHER
    # required keyword, not the ``match=``: on the pre-fix signature (three
    # parameters, no ``measured``) that call satisfies every parameter,
    # raises NOTHING and prints ``SELECTED granularity`` — measured by
    # executing the three signature shapes. ``match=`` pins the WORDING of
    # the required-argument failure, which for the call below is the PLURAL
    # `missing 2 required keyword-only arguments: 'measured' and 'results'`
    # — ``results`` joined ``measured`` when the third cause needed it, so
    # the singular `missing 1 required keyword-only argument: 'measured'` is
    # what `main` emits and NOT what this call emits (#10356 review P2). The
    # regex deliberately spans either pluralization (it stops at
    # "argument.*measured"), so a future third keyword does not red it; the
    # ``excinfo`` assertions are what pin both names.
    #
    # This paragraph used to claim the call below raised `unexpected keyword
    # argument 'measured'`, and that a bare ``pytest.raises(TypeError)`` was
    # therefore non-discriminating (carried into `52fe93a1e`'s message too).
    # Both halves are false and the cited anchor refutes them: the call below
    # never names ``measured``, so no signature lacking the keyword can make
    # it say that — the `unexpected keyword argument 'measured'` message
    # belongs to the ``measured=False`` call ABOVE (:5125). The inverted
    # lesson is the real one: bare and anchored behave IDENTICALLY against
    # both reachable shapes (pre-fix — no exception, both red; `main` — its
    # singular required-argument wording, both accept), so dropping
    # ``match=`` is a no-op and must not read as a regression. It is kept as
    # the wording pin; the ``excinfo`` assertions below are what actually
    # assert the contract (#10355 review P2).
    #
    # The anchor for that pre-fix shape is `48d745f2e`, and the wording
    # matters because the claim is ancestry (#10355 review P2, corrected): it
    # is the pre-#4821 BASELINE — the parent of this branch's base
    # `8e49b7d2a`, NOT the commit this PR branched from. `8e49b7d2a` is
    # #10348's squash merge and its `_print_winner` already carries
    # `measured`, so a reader who takes "the commit this PR branched from"
    # literally lands on a sha that refutes the comment. Verified:
    # `git show 48d745f2e:tools/longmem_eval/sweep_granularity.py` →
    # `def _print_winner(winner: dict | None, *, ingest_mode: str,
    # context_cap: int) -> None`. Do NOT cite `origin/main` either: it moved
    # the moment this work landed and now carries `measured`.
    #
    # The earlier comment claimed the pre-fix signature "defaulted
    # `measured=True` and printed SELECTED"; that default never existed on
    # `main`, nor in this PR's history — it existed only on the intermediate
    # branch commit `6269e7d08`, verified by
    # `git show 6269e7d08:tools/longmem_eval/sweep_granularity.py`
    # (`measured: bool = True`), a commit on the SUPERSEDED branch
    # `fix/4821-dense-leg-preflight` (still pushed to `origin`, which is how
    # this sha stays resolvable), and never of `main` or of this branch. Name
    # that branch explicitly: "an ancestor of the pushed branch" is false for
    # the branch this comment lives on (`git merge-base --is-ancestor
    # 6269e7d08 HEAD` → 1), and a reader who checks it there refutes the
    # sentence instead of trusting it. Say it that way rather than as a
    # universal "never existed": that over-shoots a temporal error into a
    # factual one (#10355 review P2). The assertion is now tied to the
    # wording only the required-argument shape produces.
    with pytest.raises(
            TypeError,
            match=r"required keyword-only argument.*measured") as excinfo:
        sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                          "context_tokens_mean": 10.0},
                         ingest_mode="v2", context_cap=8000)
    # BOTH required keywords are pinned, not just the one ``match=`` names: a
    # future ``results: list[dict] = ()`` default would still raise for
    # ``measured`` and leave this arm green (#10355 review P3, optional).
    assert "results" in str(excinfo.value), str(excinfo.value)
    # ... and the arm cannot have degenerated into the OTHER failure message:
    # it names no ``measured``, so this is unreachable for it, and asserting
    # it keeps the corrected paragraph above honest.
    assert "unexpected keyword argument" not in str(excinfo.value), \
        str(excinfo.value)
    # ... and the permissive path is gone: SELECTED is unreachable by omission.
    assert "SELECTED granularity" not in capsys.readouterr().out


def test_sweep_granularity_cli_waiver_is_the_only_way_through(
        monkeypatch, tmp_path):
    """#4821 (a) at the CLI: the entry point refuses before loading the
    dataset (no output file), and the waiver is the only route through —
    which then records the dense leg as waived + unmeasured in the JSON.

    RED when the fix is deleted: ``main`` had no gate at all, so the first
    invocation exited 0 and wrote a payload with no ``dense_leg`` block."""
    import tools.longmem_eval.sweep_granularity as sg

    _pin_no_embedder(monkeypatch)
    # #4821 review P2: pin the ORDER the comment claims — the gate refuses
    # BEFORE the dataset load (fail before the ~tens-of-MB download). Without
    # this spy the test passes for the OPPOSITE order too: the fixture is a
    # local --data path so it loads fine, run_sweep then hits the same gate
    # and raises the same SystemExit(1), and out.exists() is still False.
    loaded = []
    _real_load = sg.ds.load_dataset

    def _spy_load(*a, **k):
        loaded.append((a, k))
        return _real_load(*a, **k)

    monkeypatch.setattr(sg.ds, "load_dataset", _spy_load)
    out = tmp_path / "sweep.json"
    argv = ["--data", str(MINI), "--mock", "--limit", "1",
            "--output", str(out)]
    with pytest.raises(SystemExit) as ei:
        sg.main(argv)
    assert ei.value.code == 1
    assert not out.exists(), "a receipt was written by a refused sweep"
    assert not loaded, "the dataset was loaded before the dense-leg gate"
    assert sg.main([*argv, "--skip-preflight"]) == 0
    # non-vacuity: the spy really does intercept the loader on the waived path
    assert loaded, "the waiver never reached the loader — the spy is inert"
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["dense_leg"]["waived"] is True
    assert payload["dense_leg"]["required"] is False
    assert payload["dense_leg"]["measured"] is False
    assert payload["dense_leg"]["embedder"]["reason"] == "no_embedder"
    assert all(r["vector_strategy"] == "unavailable"
               for r in payload["results"])
    # ... and the coverage witness in the WRITTEN receipt is a number, not a
    # permanently-None field (#4821 review P1).
    assert all(r["embedding_coverage"] == 0.0 for r in payload["results"])


def _option_help_block(help_text, flag):
    """The de-wrapped help text of ONE argparse option (its continuation
    lines are indented past the option column, so the block ends at the next
    line that starts a new option).

    Width-agnostic: on a narrow terminal argparse prints the option alone on
    its line and starts the help on the next one, so the option line is
    matched when the character AFTER the flag is end-of-line or a space — a
    required trailing space made this return ```` at ``COLUMNS=30`` and red
    the test with a misleading "re-anchor this test" message (#10348 review P2)."""
    lines = help_text.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith("  " + flag)
                  and ln[len("  " + flag):len("  " + flag) + 1] in ("", " ")),
                 None)
    if start is None:
        return ""
    block = [lines[start]]
    for ln in lines[start + 1:]:
        if ln.startswith("  -"):
            break
        block.append(ln)
    return " ".join(" ".join(block).split())


def _comment_blocks(source):
    """The comment text of `source`, de-wrapped and grouped into CONTIGUOUS
    COMMENT runs.

    A claim split across a line wrap (`… (fully` / `# offline; …`) is one
    sentence in the code, so it must be one string here — otherwise a
    substring pin silently misses the very claim it was added for (#10348
    review-2 P2). A bare `#` row inside a run is DROPPED rather than injected
    as an empty string: it would otherwise split the claim across a double
    space and hand back a false green for the shape it exists to catch.

    What this does NOT guarantee (measured, #10355 review P2): a run breaks at a
    row gap, not at a change of subject, so a trailing comment on a code line
    followed by an unrelated comment merges with it. Callers must therefore
    filter to the blocks that name their subject — this module's user does."""
    blocks, rows = [], []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        if rows and tok.start[0] != rows[-1][0] + 1:
            blocks.append(" ".join(text for _, text in rows if text))
            rows = []
        rows.append((tok.start[0], " ".join(tok.string.lstrip("#").split())))
    if rows:
        blocks.append(" ".join(text for _, text in rows if text))
    return [block for block in blocks if block]


def test_comment_blocks_stitches_a_wrap_and_documents_its_merge():
    """#10355 review P2: the helper's two load-bearing properties, pinned.

    (1) A claim wrapped across lines — including across a BARE `#` row, which
    a naive join turns into a double space that no substring pin can match —
    must come back as one sentence. That is the whole reason the helper exists
    (#10348 review-2 P2: the flat source-substring pin was GREEN on a
    byte-for-byte revert of the wrapped pre-fix comment).

    (2) A run is CONTIGUOUS, not RELATED: two unrelated adjacent comments do
    merge. Pinned because the docstring says so — a helper whose documented
    guarantee is looser than its name suggests is how the next caller trusts
    it for something it cannot do."""
    stitched = _comment_blocks("# --mock is fully\n#\n# offline as far as it knows\n")
    assert stitched == ["--mock is fully offline as far as it knows"], stitched

    merged = _comment_blocks("x = 1  # first subject\n# second subject\n")
    assert merged == ["first subject second subject"], merged


def test_option_help_block_survives_a_narrow_terminal(monkeypatch, capsys):
    """#10356 review P3: the width-agnostic matcher must be PINNED, not narrated.

    ``_option_help_block`` was widened to match the option line with or
    without a trailing space because at ``COLUMNS=30`` argparse prints
    ``'  --mock'`` on its own line and the pre-fix ``startswith('  --mock ')``
    matcher returned ````. The only call site pins ``COLUMNS=200``, where
    argparse pads the invocation out to the help column — so a space DOES
    follow the flag, the PRE-FIX matcher chooses the same start index, and
    reverting the widening left the suite green.

    So this test renders the help at both widths and asserts, per width, that
    the block is found AND whether the pre-fix matcher would have found it. At
    width 30 it would not: that is what makes the arm depend on the widening.
    RED on the pre-fix helper: the width-30 case returns ```` and the
    ``assert block`` below fails."""
    import tools.longmem_eval.sweep_granularity as sg

    for width, pre_fix_matches in (("30", False), ("200", True)):
        monkeypatch.setenv("COLUMNS", width)
        with pytest.raises(SystemExit) as ei:
            sg.main(["--help"])
        assert ei.value.code == 0
        help_text = capsys.readouterr().out
        block = _option_help_block(help_text, "--mock")
        assert block, (
            f"no `--mock` help block at COLUMNS={width} — the matcher is not "
            f"width-agnostic")
        option_line = next(ln for ln in help_text.splitlines()
                           if ln.startswith("  --mock"))
        assert option_line.startswith("  --mock ") is pre_fix_matches, (
            f"at COLUMNS={width} argparse rendered {option_line!r} — this width "
            f"does not discriminate the widened matcher")


def test_sweep_mock_contract_is_not_documented_as_a_dense_leg_waiver(capsys,
                                                                  monkeypatch):
    """#4821 (`--mock` contract): since the sweep gates the dense leg BEFORE the
    dataset load, `--mock` is no longer an offline-only run — a mock sweep on a
    host with no loadable embedder refuses unless `--skip-preflight` is passed.
    Both the module docstring and `--mock`'s `--help` said "a mock run must be
    fully offline" and named no waiver, which is the contract this PR makes
    false; `--help` is the surface an operator consults first, and the module
    docstring is where this PR moved the sweep's contract. The **inline
    comment** beside the ingest default carried the same claim and is scanned
    too (as COMMENT TOKENS, so a line-wrapped claim is still seen) — a
    docs-only pin left it standing.

    Non-vacuity: on the pre-fix strings (the phrase in the docstring, in
    `--help`, or in any `--mock` comment, and no waiver sentence) every
    assertion below reds — the docstring paragraph, the `--mock` help block,
    and the module's `--mock` comments each still carry the claim. `--skip-preflight` is
    asserted
    inside the `--mock` block, not merely anywhere in `--help`, where its own
    option would satisfy it for free."""
    import tools.longmem_eval.sweep_granularity as sg

    doc = sg.__doc__ or ""
    assert "``--mock``" in doc, "the mock paragraph moved — re-anchor this test"
    mock_para = doc.split("``--mock``", 1)[1].split("\n\n", 1)[0]
    assert "fully offline" not in mock_para, (
        "the docstring still promises a fully-offline mock run, which the "
        "dense-leg gate makes false")
    assert "does **NOT** waive the dense-leg gate" in mock_para, (
        "the docstring never says the mock run does not waive the gate")

    # The false claim ALSO lived in `main()` as an inline comment beside the
    # ingest default — a surface neither the docstring nor `--help` can see, so
    # the docs-only pin would have left it standing (#10348 review P2).
    #
    # A COMMENT scan, not a source substring scan: the pre-fix comment was
    # line-WRAPPED (`… (fully` / `# offline; …`), so the contiguous phrase
    # never appeared in it and a flat `"fully offline" not in source` stayed
    # GREEN on a byte-for-byte revert of that comment — measured (#10348
    # review-2 P2). Joining this module's COMMENT tokens stitches the wrap, so
    # the claim is seen however it is wrapped. Scoped to the comments that
    # mention the flag, so prose elsewhere in the module is not a false red.
    source = Path(sg.__file__).read_text(encoding="utf-8")
    mock_comments = [block for block in _comment_blocks(source)
                     if "--mock" in block.lower()]
    assert mock_comments, "no `--mock` comment found — re-anchor this test"
    joined = " ".join(mock_comments)
    assert "fully offline" not in joined, (
        "an inline `--mock` comment still promises a fully-offline mock run, "
        "which the dense-leg gate makes false")
    assert "does NOT waive the dense-leg gate" in joined, (
        "no inline `--mock` comment says the gate survives the mock run")

    with pytest.raises(SystemExit) as ei:
        # argparse wraps to the AMBIENT terminal width and, below ~20 columns,
        # breaks words mid-token (`--ingest-`/`mode`), so no substring
        # assertion can survive an arbitrary COLUMNS. Pin it: the help TEXT is
        # what this test judges, not the terminal it was rendered on
        # (#10348 review P2 — the pin red was width-dependent).
        monkeypatch.setenv("COLUMNS", "200")
        sg.main(["--help"])
    assert ei.value.code == 0
    help_text = capsys.readouterr().out
    # argparse wraps each option's help, and `--mock` is also mentioned by the
    # usage line AND by `--ingest-mode`'s help, so slice the `--mock` option's
    # own two-column block (it starts at the option column; every following
    # line is indented deeper) rather than a bare substring search.
    mock_help = _option_help_block(help_text, "--mock")
    assert mock_help, "`--mock` has no help block — re-anchor this test"
    assert "fully offline" not in mock_help, (
        "`--mock --help` still promises a fully-offline run")
    assert "Does NOT waive the dense-leg gate" in mock_help, (
        "`--mock --help` does not say the gate survives the mock run")
    assert "--skip-preflight" in mock_help, (
        "`--mock --help` names no way to actually run offline")


# ── #4821 review P2: the PERMITTING direction must be proven too ──────────
#
# The contract has two directions and only the refusing one was pinned: every
# assertion on `_dense_leg_verified` was `is False`, the `SELECTED granularity`
# line was only ever asserted ABSENT, `_print_table` was called by no test at
# all, and `main`'s v2 branch was unreachable from the suite (every `main()`
# call passed `--mock`, which forces deterministic ingest). A suite that
# EXECUTES a branch without discriminating its outcomes still lets the branch
# be rewritten — a surviving mutant is a test gap, not an opinion:
#   M-A `_dense_leg_verified` → `return False` — every legitimate hybrid sweep
#       falsely blocked. Killed by the positive controls in
#       `test_dense_leg_verified_consumes_the_write_time_witness` and by this
#       test's exit-0 arm.
#   M-B `main`: drop `or not measured` from the step-2 gate — killed by
#       `test_sweep_granularity_v2_waived_sweep_never_exits_zero`.
#   M-C `_print_winner`: `if not measured:` → `if True:` — NOT discriminated by
#       either: every other assertion on the winner line is an ABSENCE, and
#       the exit code does not depend on that print. That is what the test
#       below pins, together with `_print_table`'s `MEASURED` label (only the
#       `NOT MEASURED` side was asserted) and the measured receipt + exit code
#       end-to-end through `main`.

_ENABLED_STATUS = {"available": True, "reason": None, "model": "pinned",
                   "sentence_transformers_version": "x"}


def test_sweep_main_selects_and_exits_zero_when_measured(
        monkeypatch, tmp_path, capsys):
    """#4821 review P2 — the direction that PERMITS a sweep (M-A + M-C).

    A v2 sweep whose cells recorded ``vector_strategy=enabled`` with real
    coverage IS a measurement: the table says ``MEASURED``, the winner line
    says ``SELECTED granularity``, the receipt says ``measured: true``, and
    ``main`` exits 0. RED when ``_dense_leg_verified`` is `return False` (M-A:
    the whole legitimate hybrid path is falsely blocked — the PR's own claimed
    behaviour "(b) the legitimate path still works") and RED when
    ``_print_winner`` prints the unmeasured vocabulary unconditionally (M-C);
    both were green before this test existed.

    Hermetic — no DB, embedder, network or model. The gate, the reader/judge,
    the extractor builder and the sweep are supplied; the measured
    derivation, the table's label, the winner vocabulary, the receipt and the
    exit code are the real code.
    """
    import tests.model_adapters as _ma
    import tools.longmem_eval.sweep_granularity as sg

    winner = {"chunk_turns": 1, "evidence_recall@10": 0.9,
              "context_tokens_mean": 100.0}
    results = [_sweep_cell()]  # enabled, coverage 1.0, 40/40 points embedded
    gate_calls: dict = {}

    def _gate(*, dense_leg_required):
        gate_calls["required"] = dense_leg_required
        return _ENABLED_STATUS

    # The gate is patched rather than `run_sweep`'s `dense_leg_required`
    # driven, because a supplied `embedder_status` silently WINS over
    # `dense_leg_required` in `run_sweep` — a test that drove the requirement
    # alone would prove nothing.
    monkeypatch.setattr(sg, "gate_dense_leg", _gate)
    monkeypatch.setattr(sg, "build_reader", lambda *a, **k: MockReader())
    monkeypatch.setattr(sg, "build_judge", lambda *a, **k: MockJudge())
    # `main` imports the extractor builder locally; a real v2 run would put a
    # provider on the wire, and nothing downstream of the build is under test.
    monkeypatch.setattr(_ma, "build_extractor_model", lambda *a, **k: object())
    monkeypatch.setattr(sg, "run_sweep", lambda *a, **k: (results, winner))

    out = tmp_path / "measured-v2.json"
    rc = sg.main(["--data", str(MINI), "--ingest-mode", "v2", "--limit", "1",
                  "--chunk-turns", "1", "--output", str(out)])
    printed = capsys.readouterr()
    assert gate_calls["required"] is True, (
        "a sweep without --skip-preflight must ask the gate for a REQUIRED leg")
    assert rc == 0, "a MEASURED v2 sweep exited non-zero (M-A)"
    assert "dense leg: vector_strategy=enabled" in printed.out
    assert "(MEASURED)" in printed.out, (
        "_print_table mislabelled a measured leg")
    assert "SELECTED granularity" in printed.out, (
        "a measured sweep never printed the SELECTED vocabulary (M-C)")
    assert "NOT A MEASUREMENT" not in printed.err
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["dense_leg"]["measured"] is True
    assert payload["dense_leg"]["required"] is True
    assert payload["dense_leg"]["waived"] is False


# ── #4821 review P1: the coverage witness must actually testify ───────────

def _cell_report(*, points_total, points_embedded, per_q):
    """A ``run_evaluation``-shaped report whose coverage lives WHERE R3 D3
    puts it — per question, in ``report["outcomes"]`` — and NOT in the
    ``retrieval`` aggregate (which is left empty here on purpose: reading a
    nonexistent aggregate key is exactly the defect this pins)."""
    outcomes = [{"question_id": f"q{i}",
                 "points_total": points_total,
                 "points_embedded": points_embedded,
                 "embedding_coverage": per_q} for i in range(2)]
    return outcomes, {"retrieval": {},
                      "methodology": {"vector_strategy": "enabled"},
                      "outcomes": outcomes}


def test_sweep_granularity_rolls_up_per_question_embedding_coverage(monkeypatch):
    """#4821 review P1: a MEASURED hybrid cell reports its REAL write-time
    coverage. The sweep advertises two per-cell dense-leg witnesses; before
    this fix ``embedding_coverage`` was read off ``report["retrieval"]``,
    which never carries it, so it was ``None`` for every cell — a witness
    that could not tell coverage ``1.0`` from ``0.0``.

    RED on the pre-fix code: all four cases read ``None``, while three of
    them must be a number. The embedder is not involved — the cell's report
    is supplied, so this runs (and fails) in any environment."""
    import tools.longmem_eval.sweep_granularity as sg

    cases = [
        # (points_total/q, points_embedded/q, per-q coverage, expected cell)
        (10, 10, 1.0, 1.0),      # every point embedded
        (10, 0, 0.0, 0.0),       # keyword-only — the #4718 failure mode
        (10, 5, 0.5, 0.5),       # partial
        (None, None, None, None),  # pre-R3 resume: unknown, never a fake 0
    ]
    for points_total, points_embedded, per_q, expected in cases:
        outcomes, report = _cell_report(points_total=points_total,
                                       points_embedded=points_embedded,
                                       per_q=per_q)
        monkeypatch.setattr(sg, "run_measured_evaluation",
                            lambda *a, _o=outcomes, _r=report, **k: (_o, _r))
        results, _winner = sg.run_sweep(
            _mini(), chunk_turns_values=(1,), ingest_mode="v2",
            reader=MockReader(), judge=MockJudge(), limit=1,
            embedder_status={"available": True, "reason": None,
                             "model": "pinned"})
        assert results[0]["embedding_coverage"] == expected, (
            f"total={points_total} embedded={points_embedded}: the cell's "
            f"coverage witness did not testify")
        # the census travels with the number so it stays auditable
        expected_total = 20 if points_total is not None else None
        assert results[0]["points_total"] == expected_total
        # #4821 review P2: BOTH halves read None when the cell knows nothing
        # about its points. `points_embedded: 0` beside `points_total: None`
        # reads as "0 embedded" for an unknown population — indistinguishable
        # from "N points, none embedded", which is the ambiguity the census
        # exists to remove.
        assert results[0]["points_embedded"] == (
            2 * points_embedded if points_embedded is not None else None)
        assert (results[0]["points_total"] is None) is (
            results[0]["points_embedded"] is None), (
            "the census pair must be known or unknown TOGETHER — a None "
            "total beside a 0 embedded is an invented zero")
        assert results[0]["vector_strategy"] == "enabled"


def test_points_census_reads_the_pair_from_one_filtered_list():
    """#4821 review P3: the census is ONE pair, not two independent sums.

    Filtering each half on its own key let a HETEROGENEOUS census take its
    total from one population and its embedded count from another — an
    impossible ratio that ``_dense_leg_verified`` reads as MEASURED, because
    its zero-coverage arm only fires on ``== 0.0``. A pair whose halves are
    not BOTH known is excluded as a pair.

    RED on the pre-fix body: the mixed case returned ``(3, 7)`` and coverage
    ``2.3333`` instead of ``(3, 0)`` and ``0.0``. No embedder involved, so
    this runs and fails in any environment."""
    from tools.longmem_eval.sweep_granularity import (
        _aggregate_embedding_coverage,
        _points_census,
    )

    mixed = [
        {"question_id": "q0", "points_total": None,
         "points_embedded": 7, "embedding_coverage": None},
        {"question_id": "q1", "points_total": 3,
         "points_embedded": 0, "embedding_coverage": 0.0},
    ]
    assert _points_census(mixed) == {"points_total": 3,
                                    "points_embedded": 0,
                                    "records_refused": 0}, (
        "q0's half-known pair is an UNKNOWN, not a lie: it is excluded and "
        "NOT counted as refused")
    assert _aggregate_embedding_coverage(mixed) == 0.0, (
        "a mixed census must never publish an impossible ratio")

    # The homogeneous shapes the rest of the suite relies on are unchanged.
    assert _points_census([{"points_total": 4, "points_embedded": 2}] * 2) \
        == {"points_total": 8, "points_embedded": 4,
            "records_refused": 0}
    assert _points_census([{"points_total": None,
                            "points_embedded": None}] * 2) \
        == {"points_total": None, "points_embedded": None,
            "records_refused": 0}
    assert _aggregate_embedding_coverage(
        [{"points_total": None, "points_embedded": None}] * 2) is None


def test_points_census_refuses_an_impossible_or_half_known_pair():
    """#10355 review P2: the pair rule needs a VALUE invariant, not only a
    both-known one.

    Filtering on ``isinstance(x, int)`` alone still lets a per-record lie
    through, and every one of these rolls up to a coverage that
    ``_dense_leg_verified`` reads as MEASURED — its zero-coverage arm only
    fires on ``== 0.0`` with a positive total, so a ratio outside ``[0, 1]``
    was never refuted:

        [{total: 3, embedded: 7}]      -> (3, 7)   coverage 2.3333
        [{total: True, embedded: 5}]   -> (1, 5)   coverage 5.0   (bool is int)
        [{total: -5, embedded: 5}]     -> (-5, 5)  coverage -1.0

    The receipt exists to answer "how much of what this cell knows about was
    embedded?"; a number outside ``[0, 1]`` cannot be that answer. So a pair
    is admitted only when it is POSSIBLE (two ints that are not bools, with
    ``0 <= embedded <= total``), and a refused pair is dropped whole — and
    COUNTED OUT in ``records_refused``, which is what lets
    ``_dense_leg_verified`` refute the cell instead of certifying whatever
    survived (see ``test_a_refused_census_record_refutes_the_cell``).

    A half-known pair (``total`` known, ``embedded`` unknown) is the fourth
    state that lands in ``None/None`` — it must not publish the total as
    though the unknown half were zero, which is the fabricated-``0`` this PR
    removes — and it is an ABSENCE, so it is never counted as refused. That
    exemption is scoped to a PLAUSIBLE reported half: a lone ``-5`` or a lone
    ``True`` is a producer lie whether or not its sibling arrived, so it is
    refused (#10356 review P3 — before that arm such a row returned
    ``records_refused: 0`` and ``_dense_leg_verified`` read it MEASURED).
    Reachability is nil today (``retrieve.py`` derives both halves
    from ONE Cypher row, so ``0 <= embedded <= total`` holds by construction);
    this pins the contract the next producer reads."""
    from tools.longmem_eval.sweep_granularity import (
        _aggregate_embedding_coverage,
        _points_census,
    )

    impossible = {
        # A claimed pair that breaks the value rule is REFUSED: counted out so
        # the predicate can fail the cell closed, never silently dropped.
        "embedded exceeds total": ([{"points_total": 3,
                                    "points_embedded": 7}], 1),
        "bool total": ([{"points_total": True, "points_embedded": 5}], 1),
        "negative total": ([{"points_total": -5, "points_embedded": 5}], 1),
        # An ABSENT half is an unknown, not a lie: excluded and NOT refused.
        "half known": ([{"points_total": 3, "points_embedded": None}], 0),
        "key absent": ([{"points_total": 3}], 0),
        # A LONE half that is itself impossible is a lie even though its
        # sibling never arrived (#10356 review P3): before this arm these
        # fell through as UNKNOWNs, so the cell still read MEASURED.
        "lone negative total": ([{"points_total": -5}], 1),
        "lone bool total": ([{"points_total": True}], 1),
        "lone impossible embedded": ([{"points_embedded": -1}], 1),
        "lone non-integer half": ([{"points_total": "3"}], 1),
    }
    for why, (outcomes, refused) in impossible.items():
        assert _points_census(outcomes) == {"points_total": None,
                                            "points_embedded": None,
                                            "records_refused": refused}, why
        assert _aggregate_embedding_coverage(outcomes) is None, why

    # A POSSIBLE pair still rolls up, including a real zero-of-N — the arm
    # that refuses a zero-of-N cell must keep seeing a total to fire on.
    assert _points_census([{"points_total": 12, "points_embedded": 0}]) \
        == {"points_total": 12, "points_embedded": 0,
            "records_refused": 0}
    assert _aggregate_embedding_coverage(
        [{"points_total": 12, "points_embedded": 0}]) == 0.0

    # And no admitted shape can ever publish a ratio outside [0, 1].
    for outcome in ({"points_total": 0, "points_embedded": 0},
                    {"points_total": 5, "points_embedded": 5}):
        coverage = _aggregate_embedding_coverage([outcome])
        assert coverage is None or 0.0 <= coverage <= 1.0, outcome


def test_a_refused_census_record_refutes_the_cell(capsys):
    """#10355 review P3: refusing an impossible record is NOT the same as
    closing the class the rule names.

    ``_points_census`` refuses a pair whose halves are impossible
    (``embedded > total``, a bool, a negative) — and, since #10356, a record
    whose single reported half is itself impossible. Dropping it silently
    leaves the cell's census ``None/None``, which the coverage arm does not
    refute (an unknown population is not a miss) — so a cell whose ONLY
    record was impossible still read **MEASURED**, the exact certification the
    value rule exists to prevent. In a MIXED cell the refused points left the
    population and the published coverage is taken over a smaller one, in a
    direction the exclusion does NOT determine: ``embedded > total`` DEFLATES
    it (``[{10,0}, {3,7}]`` publishes ``0.0`` where including both is
    ``7/13``), a negative half inflates it. Either way the published number
    is unreadable, so the exclusion is fail-open in both directions — the
    "an exclusion can only inflate coverage" story this docstring used to
    tell was backwards for the shape it named first (#10356 review P2). So
    the refusal is carried out as
    ``records_refused`` and fails the cell closed:

        [{total: 3, embedded: 7}]                              -> refused, NOT MEASURED
        [{1/1}, {3/7}]  -> census (1, 1), coverage 1.0         -> refused, NOT MEASURED
        [{3, embedded: None}]   (a half-known, pre-R3 resume)  -> UNKNOWN, not refused

    RED on the pre-fix head: ``_dense_leg_verified`` had no refused arm, so
    both of the first two read **True** — the cell was certified as a dense
    measurement over a population the producer had just contradicted. No
    embedder involved, so this runs and fails in any environment."""
    import tools.longmem_eval.sweep_granularity as sg

    # (1) The cell's ONLY record is impossible. The census is unknown (None
    # both halves) — and that is exactly why the refusal has to be carried
    # out separately: the coverage arm cannot see it.
    only = [{"points_total": 3, "points_embedded": 7}]
    census = sg._points_census(only)
    assert census == {"points_total": None, "points_embedded": None,
                      "records_refused": 1}
    assert sg._aggregate_embedding_coverage(only) is None
    assert sg._dense_leg_verified([_sweep_cell(**census)]) is False

    # (2) Mixed cell: a real point pair beside an impossible one. The RATIO is
    # still published over the admitted records (1.0) — the number is not the
    # verdict — but the cell is no longer certified, and the refusal is
    # visible in the receipts instead of vanishing.
    mixed = [{"points_total": 1, "points_embedded": 1},
             {"points_total": 3, "points_embedded": 7}]
    census = sg._points_census(mixed)
    assert census == {"points_total": 1, "points_embedded": 1,
                      "records_refused": 1}
    row = _sweep_cell(embedding_coverage=sg._aggregate_embedding_coverage(mixed),
                      **census)
    assert row["embedding_coverage"] == 1.0
    assert sg._dense_leg_verified([row]) is False

    # (2b) The direction of an exclusion is NOT determined, and this is the
    # shape that refutes the "an exclusion can only INFLATE coverage" story
    # (#10356 review P2): an admitted (10, 0) beside a refused (3, 7)
    # publishes 0.0, where INCLUDING the refused record moves the same pair
    # UP to 7/13. Pinned so the corrected prose cannot drift back.
    deflating = [{"points_total": 10, "points_embedded": 0},
                 {"points_total": 3, "points_embedded": 7}]
    census = sg._points_census(deflating)
    assert census == {"points_total": 10, "points_embedded": 0,
                      "records_refused": 1}
    published = sg._aggregate_embedding_coverage(deflating)
    assert published == 0.0, published
    assert round(7 / 13, 4) > published, (
        "the refused record's own ratio is > 1, so excluding it DEFLATES the "
        "published coverage — the direction claim must not say 'only up'")
    assert sg._dense_leg_verified([_sweep_cell(**census)]) is False

    # ... and the operator sees WHY, in the line that carries the verdict.
    capsys.readouterr()
    sg._print_table([row], ingest_mode="v2", context_cap=8000,
                    max_chunks_per_session=2)
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("dense leg:")]
    assert line, "the table must carry the dense-leg verdict"
    assert "NOT MEASURED" in line[0], line[0]
    assert "records_refused=[1]" in line[0], line[0]

    # (3) An ABSENCE is not a lie: a half-known pair and a pre-R3 resume are
    # unknown, never refused, and the cell is not refuted on their account
    # (the vector_strategy arm still governs it). This is the split that keeps
    # the fail-closed rule from turning every resumed sweep red.
    for absent in ({"points_total": 3, "points_embedded": None},
                   {"points_total": 3}, {}):
        assert sg._points_census([absent])["records_refused"] == 0, absent
    unknown_cell = _sweep_cell(embedding_coverage=None, points_total=None,
                               points_embedded=None)
    assert sg._dense_leg_verified([unknown_cell]) is True
    # ... and a clean cell's line carries no refusal note at all, so the note
    # stays a signal rather than noise on every sweep.
    capsys.readouterr()
    sg._print_table([_sweep_cell()], ingest_mode="v2", context_cap=8000,
                    max_chunks_per_session=2)
    clean = [ln for ln in capsys.readouterr().out.splitlines()
             if ln.startswith("dense leg:")]
    assert clean and "records_refused" not in clean[0], clean


def test_embedding_coverage_is_never_on_the_retrieval_aggregate(
        tmp_path, monkeypatch):
    """#4821 review P1 root cause, pinned against the REAL report: the sweep's
    coverage witness lives per question (D3), and the aggregate
    ``report["retrieval"]`` does not carry it — its dense-adjacent key is
    ``evidence_coverage``, a different (M6/D6 ingest) metric. A future
    reader of the aggregate is reading a key that does not exist."""
    _pin_no_embedder(monkeypatch)
    _outcomes, report = run_evaluation(
        _mini()[:1], reader=MockReader(), judge=MockJudge(), ks=(5,),
        top_k=5, split="s", work_dir=str(tmp_path),
        ingest_mode="deterministic", chunk_turns=2)
    assert "embedding_coverage" not in report["retrieval"]
    assert "evidence_coverage" in report["retrieval"]  # the key that IS there
    per_q = [o.get("embedding_coverage") for o in report["outcomes"]]
    assert per_q and all(c is not None for c in per_q), per_q
    # ... and the sweep's roll-up reads exactly that per-question list
    from tools.longmem_eval.sweep_granularity import (
        _aggregate_embedding_coverage,
    )
    assert _aggregate_embedding_coverage(report["outcomes"]) == 0.0


def _sweep_cell(**over):
    """One ``run_sweep`` result row, complete enough for ``_print_table``."""
    row = {
        "chunk_turns": 1,
        "evidence_recall@10": 0.9,
        "chunk_evidence_recall@10": 0.9,
        "session_recall@10": 0.9,
        "turn_recall@10": 0.9,
        "context_tokens_mean": 100.0,
        "context_point_count_mean": 4.0,
        "n_completed": 1,
        "vector_strategy": "enabled",
        "embedding_coverage": 1.0,
        "points_total": 40,
        "points_embedded": 40,
        "records_refused": 0,
    }
    row.update(over)
    return row


def test_dense_leg_verified_consumes_the_write_time_witness(capsys):
    """#4821 review P1: ``vector_strategy`` alone is NOT a measurement
    verdict — it is a PRE-FLIGHT answer (``report.py`` derives it as
    ``"enabled" if embedder_status.get("available")``), so an embedder that
    loads and then writes NOTHING still reads ``enabled``. The write-time
    ``embedding_coverage`` is the witness that catches it, and the predicate
    must consume it: otherwise the table prints
    ``vector_strategy=enabled  embedding_coverage=[0.0]  (MEASURED)`` and the
    winner is handed on as SELECTED — #4821's exact failure mode re-entering
    through the field added to prevent it.

    RED when the witness is dropped from the predicate: the zero-of-N cell
    reads measured, the table says MEASURED, and ``_print_winner`` selects."""
    import tools.longmem_eval.sweep_granularity as sg

    # Positive control: a real hybrid cell is MEASURED (so the new arm is not
    # a blanket refusal).
    assert sg._dense_leg_verified([_sweep_cell()]) is True
    # Partial coverage is still a real hybrid run — MEASURED, number shown.
    assert sg._dense_leg_verified(
        [_sweep_cell(embedding_coverage=0.5, points_embedded=20)]) is True

    # The arm under test: the pre-flight succeeded, the write wrote nothing.
    zero = [_sweep_cell(embedding_coverage=0.0, points_embedded=0)]
    assert sg._dense_leg_verified(zero) is False

    capsys.readouterr()
    sg._print_table(zero, ingest_mode="v2", context_cap=8000,
                    max_chunks_per_session=2)
    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if ln.startswith("dense leg:")]
    assert line, out
    assert "NOT MEASURED" in line[0], line[0]
    assert "MEASURED" not in line[0].replace("NOT MEASURED", ""), line[0]

    # ... and the winner line cannot reach the SELECTED vocabulary.
    sg._print_winner({"chunk_turns": 1, "evidence_recall@10": 0.9,
                      "context_tokens_mean": 100.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(zero), results=zero)
    assert "SELECTED granularity" not in capsys.readouterr().out

    # An UNKNOWN point population is not a miss — the coverage arm must not
    # refuse a pre-R3 resume (the vector_strategy arm still governs it).
    assert sg._dense_leg_verified(
        [_sweep_cell(embedding_coverage=None, points_total=None,
                     points_embedded=None)]) is True


def test_print_winner_names_the_refused_census_cause(capsys):
    """#10355 review P3: ``measured=False`` gained a THIRD cause, and the
    winner line still asserted the two-cause story as fact.

    ``_print_winner``'s own docstring calls its output the ONLY artifact an
    operator sees (per-cell reports are not saved). The refused-census arm
    makes ``measured`` False for a cell whose embedder RAN —
    ``vector_strategy == "enabled"``, coverage numeric — so the unconditional
    "keyword-only … not comparable to a hybrid run" sentence and the "Install
    the pinned embedder … re-run without --skip-preflight" remedy were both
    false of that run, and the one instruction the operator was given could
    not move the verdict.

    RED on the pre-fix code: it prints ``keyword-only`` and ``Install the
    pinned embedder`` for the refused cell below and never names the refused
    census at all. The second half is the contrast that keeps the fix from
    degenerating into "never say it": a cell whose vector leg wrote nothing
    still gets both clauses."""
    import tools.longmem_eval.sweep_granularity as sg

    # The reviewer's exact shape: an impossible pair refused, embedder fine —
    # so the census arm is the ONLY arm that fires.
    refused = [_sweep_cell(points_total=3, points_embedded=0,
                           records_refused=1)]
    assert refused[0]["vector_strategy"] == "enabled"
    assert refused[0]["embedding_coverage"] == 1.0
    assert sg._dense_leg_verified(refused) is False
    assert sg._unmeasured_causes(refused) == {sg.UNMEASURED_CENSUS}

    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(refused),
                     results=refused)
    out = capsys.readouterr()
    # The vocabulary the module already pins is unchanged.
    assert "NOT A MEASUREMENT" in out.err
    assert "UNMEASURED candidate granularity" in out.out
    assert "SELECTED granularity" not in out.out
    # ... the cause that ACTUALLY fired is named, with a remedy that can move
    # the verdict, and the two that did not are not asserted about this run.
    assert "REFUSED a census record" in out.err
    assert "records_refused" in out.err
    assert "Fix the census producer" in out.err
    assert "keyword-only" not in out.err
    assert "Install the pinned embedder" not in out.err

    # Contrast: a cell whose vector leg wrote nothing keeps the keyword-only
    # story and the install remedy — the gate must not delete them.
    no_vectors = [_sweep_cell(embedding_coverage=0.0, points_embedded=0,
                              records_refused=0)]
    assert sg._dense_leg_verified(no_vectors) is False
    assert sg._unmeasured_causes(no_vectors) == {sg.UNMEASURED_ZERO_COVERAGE}
    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(no_vectors),
                     results=no_vectors)
    out = capsys.readouterr()
    assert "keyword-only" in out.err
    assert "Install the pinned embedder" in out.err
    assert "REFUSED a census record" not in out.err
    # The cause helper mirrors the predicate's arms, including the pair that
    # fires together when the embedder never loaded (so the two can never
    # disagree about what refuted a cell).
    assert sg._unmeasured_causes(
        [_sweep_cell(vector_strategy="unavailable", embedding_coverage=0.0,
                     points_embedded=0, records_refused=0)]
    ) == {sg.UNMEASURED_EMBEDDER, sg.UNMEASURED_ZERO_COVERAGE}
    # ... and a sweep with no rows names no cause rather than inventing one.
    assert sg._unmeasured_causes([]) == set()


def test_print_winner_claims_numeric_coverage_only_when_it_is(capsys):
    """#10355 review P3 (optional): the census-only branch told the operator
    "its coverage is numeric" as fact, and that is FALSE of a cell whose only
    record was refused.

    The cause set cannot tell the two shapes apart: a mixed cell that dropped
    one bad record still publishes a numeric ratio, and a cell whose ONLY
    record was impossible publishes ``None/None`` — both have
    ``_unmeasured_causes(...) == {UNMEASURED_CENSUS}``, because the predicate
    refuses the cell on ``records_refused`` without looking at coverage. So
    the number is the operator's one cue for "look at the census producer"
    vs "this cell has no ratio at all", and the sentence must not assert it.

    RED on the pre-fix line: it prints "its coverage is numeric" for the
    refused-only cell below, whose coverage is ``None``."""
    import tools.longmem_eval.sweep_granularity as sg

    refused_only = [_sweep_cell(points_total=None, points_embedded=None,
                                embedding_coverage=None, records_refused=1)]
    assert refused_only[0]["vector_strategy"] == "enabled"
    assert sg._dense_leg_verified(refused_only) is False
    assert sg._unmeasured_causes(refused_only) == {sg.UNMEASURED_CENSUS}
    assert sg._census_refusal_coverage(refused_only) == (0, 1)

    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(refused_only),
                     results=refused_only)
    out = capsys.readouterr()
    flat = " ".join(out.err.split())
    # The census cause is still named, and the remedy is still the producer.
    assert "REFUSED a census record" in flat
    assert "Fix the census producer" in flat
    assert "coverage is numeric" not in flat, flat
    assert "NO ratio at all" in flat, flat

    # Contrast — the shape the sentence IS true of keeps it (a mixed cell that
    # dropped one bad record and still publishes a real ratio).
    mixed = [_sweep_cell(points_total=3, points_embedded=0,
                         records_refused=1)]
    assert sg._census_refusal_coverage(mixed) == (1, 0)
    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(mixed), results=mixed)
    flat = " ".join(capsys.readouterr().err.split())
    assert "coverage is numeric" in flat, flat
    assert "NO ratio at all" not in flat, flat
    # #10356 review P3 (second pass): the numeric branch said "what is
    # contradicted is the census, never the leg" — but a numeric coverage is
    # computed over the population the refused record was REMOVED from, so it
    # cannot witness what that record wrote either. RED on the pre-fix line.
    assert "never the leg" not in flat, flat
    assert "does not witness what the refused record wrote" in flat, flat


def test_census_refusal_coverage_attributes_the_refusal_per_cell(capsys):
    """#10355 review P3: the gate for the "publishes NO ratio at all"
    sentence was a SWEEP-WIDE ``all(...)`` (``_published_coverage_is_numeric``)
    while the sentence makes a PER-CELL claim.

    The two questions come apart on the shape below — an ABSENT census
    (pre-R3 resume: ``None`` coverage, ``records_refused=0``) beside a REFUSED
    one (numeric coverage, ``records_refused=1``). The cause set is
    ``{UNMEASURED_CENSUS}`` alone, so the census paragraph prints; the
    sweep-wide gate then answers ``False`` because the ABSENT cell has no
    ratio, and printed "a cell whose only record was refused publishes NO
    ratio at all" — of a run with no such cell, pointing the operator at
    ``records_refused`` for the cell whose ``records_refused`` is ``0``, while
    telling them to distrust the wrong cell's coverage.

    RED on the pre-fix code: it prints ``NO ratio at all`` for this sweep and
    never says that the refusing cell's coverage IS numeric. The contrast
    arms below red the OPPOSITE way on a sweep-wide gate, so the fix cannot
    degenerate into "always say numeric" either."""
    import tools.longmem_eval.sweep_granularity as sg

    absent = _sweep_cell(embedding_coverage=None, points_total=None,
                         points_embedded=None, records_refused=0)
    refused = _sweep_cell(points_total=1, points_embedded=1,
                          records_refused=1)
    mixed_shapes = [absent, refused]
    assert sg._dense_leg_verified(mixed_shapes) is False
    assert sg._unmeasured_causes(mixed_shapes) == {sg.UNMEASURED_CENSUS}
    # Only the REFUSING cell is in scope — the absence is not a refusal.
    assert sg._census_refusal_coverage(mixed_shapes) == (1, 0)

    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(mixed_shapes),
                     results=mixed_shapes)
    flat = " ".join(capsys.readouterr().err.split())
    assert "NOT A MEASUREMENT" in flat
    assert "REFUSED a census record" in flat
    assert "NO ratio at all" not in flat, flat
    assert "coverage is numeric" in flat, flat

    # Both shapes in ONE sweep: neither sweep-wide answer is true, so the
    # sentence must name both populations rather than pick one.
    both = [refused,
            _sweep_cell(points_total=None, points_embedded=None,
                        embedding_coverage=None, records_refused=1)]
    assert sg._census_refusal_coverage(both) == (1, 1)
    assert sg._unmeasured_causes(both) == {sg.UNMEASURED_CENSUS}
    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified(both), results=both)
    flat = " ".join(capsys.readouterr().err.split())
    assert "are MIXED: some still publish a numeric coverage" in flat, flat
    assert "others publish NO ratio at all" in flat, flat
    # Neither sweep-wide answer is asserted here: the sweep has BOTH
    # populations, so the sentence names both rather than picking one.
    assert "Each cell that refused a record" not in flat, flat

    # A sweep whose census cause cannot be attributed to a row names no
    # population rather than inventing one (the census arm is absent, so this
    # is the defensive last arm — reachable only if the two helpers drift).
    assert sg._census_refusal_coverage([_sweep_cell()]) == (0, 0)


def test_print_winner_never_asserts_a_zero_vector_count_it_cannot_prove(
        capsys):
    """#10356 review P3: the census-only branch told the operator "the
    embedder ran for every cell and no cell wrote zero vectors" as fact, and
    the gate above it does not prove the second half.

    The gate is ``UNMEASURED_EMBEDDER not in causes and
    UNMEASURED_ZERO_COVERAGE not in causes``, and those arms prove exactly two
    things: every cell reported ``vector_strategy == "enabled"``, and no cell
    PUBLISHED a numeric zero-coverage receipt. They do not prove how many
    vectors any refused record wrote — a REFUSED census returns ``None/None``,
    so the zero-coverage arm cannot fire even when the record itself reports
    ``points_embedded: 0``. The row below is that shape, built through the real
    ``_points_census`` / ``_aggregate_embedding_coverage`` rather than
    asserted: a lone impossible half (``points_total: -5``) reporting zero
    embedded points.

    RED on the pre-fix line: it prints "no cell wrote zero vectors" about a
    run whose only record reports ``points_embedded: 0``."""
    import tools.longmem_eval.sweep_granularity as sg

    outcomes = [{"points_total": -5, "points_embedded": 0}]
    census = sg._points_census(outcomes)
    assert census == {"points_total": None, "points_embedded": None,
                      "records_refused": 1}
    coverage = sg._aggregate_embedding_coverage(outcomes)
    assert coverage is None
    row = _sweep_cell(embedding_coverage=coverage, **census)
    assert sg._dense_leg_verified([row]) is False
    # The census arm is the ONLY one that fires, so the census-only paragraph
    # is the paragraph that prints.
    assert sg._unmeasured_causes([row]) == {sg.UNMEASURED_CENSUS}
    assert row["vector_strategy"] == "enabled"

    capsys.readouterr()
    sg._print_winner({"chunk_turns": 2, "evidence_recall@10": 0.5,
                      "context_tokens_mean": 10.0},
                     ingest_mode="v2", context_cap=8000,
                     measured=sg._dense_leg_verified([row]), results=[row])
    flat = " ".join(capsys.readouterr().err.split())
    assert "REFUSED a census record" in flat, flat
    # Claim what the cause set proves ...
    assert "reported available for every cell" in flat, flat
    assert "no cell published a zero-coverage receipt" in flat, flat
    # ... and not the zero-write count, which THIS run refutes: the sentence's
    # own subject reported ``points_embedded: 0``.
    assert "wrote zero vectors" not in flat, flat
    assert "no cell wrote zero" not in flat, flat

    # #10356 review P3 (second pass): the CONCLUSION over-claimed too. The
    # gate is two ABSENCES, and a refused census makes the zero-coverage arm
    # unfireable (``None``, not ``0.0``), so the sentence cannot conclude that
    # these recall values are a hybrid run's — that is the very cell whose
    # write is unwitnessed, and the other cause's story with the other
    # remedy. RED on the pre-fix line, which printed "ARE a hybrid run's".
    assert "ARE a hybrid run's" not in flat, flat
    assert "not because the leg was missing" not in flat, flat
    assert "do NOT witness a vector write" in flat, flat
    assert "treat these recall values as UNMEASURED" in flat, flat
    assert "read the census producer" in flat, flat

    # The REMEDY is unaffected — the verdict is still the producer's to fix.
    assert "Fix the census producer" in flat, flat


def test_sweep_readme_enumerates_the_census_refusal_case():
    """#10355 review P3: the README is the surface a producer's author reads
    first, and its "why did my sweep say NOT MEASURED?" enumeration stopped at
    three cases — so a healthy host with numeric coverage could not produce
    NOT MEASURED, by that text, and the reader was pointed back at the
    embedder. It also never named the operator-visible ``records_refused``
    token that the ``dense leg:`` line now prints.

    The census-refusal arm (``UNMEASURED_CENSUS``) is a FOURTH case with the
    opposite remedy — "a third surface nobody pinned" is the same class as the
    ``--mock`` contract this PR already pins. RED on the pre-fix README: it has
    no fourth bullet and no mention of ``records_refused`` anywhere."""
    readme = (Path(__file__).resolve().parent.parent / "tools"
              / "longmem_eval" / "README.md").read_text(encoding="utf-8")
    flat = " ".join(readme.split())
    assert "records_refused" in flat, (
        "the operator reference never names the records_refused token the "
        "dense leg: line prints")
    assert "fourth case" in flat, (
        "the NOT-MEASURED enumeration still stops at the three cases that "
        "predate the census-refusal arm")
    # The fourth case must be scoped to the census producer, not the embedder:
    # that inversion is the defect the winner line fix removed.
    # The window is 900 chars (was 700 before #10356's second-pass rewrite of
    # this bullet): the case grew by the "PRE-FLIGHT answer, not a write-time
    # witness" clarification, which is inside the window rather than beyond it.
    fourth = flat.split("fourth case", 1)[1][:900]
    assert "CENSUS refused a record" in fourth, fourth
    assert "census PRODUCER" in fourth, fourth
    # The case describes a run whose EMBEDDER was fine, so it must not claim
    # what the gate cannot prove about the refused cell's vector writes — the
    # same over-claim the winner line carried (#10356 review P3). It claims
    # the two things the cause set actually proves instead.
    assert "wrote zero vectors" not in fourth, fourth
    assert "reported available for every cell" in fourth, fourth
    assert "zero-coverage receipt" in fourth, fourth
    # #10356 review P3 (second pass): "the leg ran" was the same over-claim in
    # the reader-facing surface — the two absences above are a PRE-FLIGHT
    # answer, and a refused cell's own ratio is absent or computed over the
    # population its record was removed from, so neither witnesses a write.
    assert "the leg ran" not in fourth, fourth
    assert "PRE-FLIGHT answer" in fourth, fourth
    assert "treat that cell's recall as" in fourth, fourth


def test_sweep_granularity_v2_waived_sweep_never_exits_zero(
        monkeypatch, tmp_path):
    """#4821 review P2: ``main``'s step-2 gate is
    ``ingest_mode == "v2" and (winner is None or not measured)``, and the
    ``or not measured`` half is the ENTIRE "no script may land a waived sweep
    as a result" enforcement — with no test. Every existing ``main()`` case
    passes ``--mock``, which forces deterministic ingest, so the branch never
    executed and deleting ``or not measured`` left the suite green.

    RED when that clause is deleted: the waived v2 sweep returns 0."""
    import tools.longmem_eval.sweep_granularity as sg
    from tests import model_adapters

    monkeypatch.setattr(model_adapters, "build_extractor_model",
                        lambda *a, **k: None)
    monkeypatch.setattr(sg, "build_reader", lambda *a, **k: MockReader())
    monkeypatch.setattr(sg, "build_judge", lambda *a, **k: MockJudge())
    _pin_no_embedder(monkeypatch)

    winner = {"chunk_turns": 1, "evidence_recall@10": 0.9,
              "context_tokens_mean": 100.0}
    unmeasured = [_sweep_cell(vector_strategy="unavailable",
                              embedding_coverage=0.0, points_embedded=0)]
    monkeypatch.setattr(sg, "run_sweep",
                        lambda *a, **k: (unmeasured, winner))

    out = tmp_path / "waived-v2.json"
    argv = ["--data", str(MINI), "--ingest-mode", "v2", "--skip-preflight",
            "--limit", "1", "--chunk-turns", "1", "--output", str(out)]
    assert sg.main(argv) == 1, (
        "a v2 sweep whose dense leg was NOT measured returned 0 — a script "
        "could land a keyword-only sweep as a step-2 result")
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["dense_leg"]["measured"] is False
    # #4821 review P3: the MACHINE-readable artifact must not hand out a knob
    # for a run it labels not-a-measurement. `payload.winner.chunk_turns` is
    # the machine equivalent of an operator reading SELECTED.
    assert payload["winner"] is None
    assert payload["unmeasured_candidate"]["chunk_turns"] == 1

    # NON-VACUITY: the same argv with a MEASURED cell returns 0, so the 1
    # above is caused by `not measured` and by nothing else on the path.
    monkeypatch.setattr(sg, "run_sweep",
                        lambda *a, **k: ([_sweep_cell()], winner))
    assert sg.main(argv) == 0
    measured_payload = json.loads(out.read_text(encoding="utf-8"))
    assert measured_payload["winner"] == winner
    assert "unmeasured_candidate" not in measured_payload


def test_no_entry_point_bypasses_the_dense_leg_gate():
    """#4821 structural guard: within the LongMemEval package, a reference to
    ``run_evaluation`` is allowed ONLY in ``run.py``, where the gate lives and
    where ``run_measured_evaluation`` is defined.

    This is what makes the fix hold for entry points that do not exist yet:
    a third CLI module that reaches ``run_evaluation`` turns this RED instead
    of landing a second silent bypass. The fix is to route it through
    ``run_measured_evaluation(..., embedder_status=gate_dense_leg(...))``
    (as ``sweep_granularity.run_sweep`` now does), not to add a name here.

    ⛔ THE GUARD MATCHES *REFERENCES*, NOT CALLS (#4821 review P2). It used to
    look only at ``ast.Call`` func names and ``ImportFrom`` — so
    ``import tools.longmem_eval.run as R`` + ``_EVALUATE = R.run_evaluation`` +
    ``fn = _EVALUATE`` + ``fn(...)`` stayed green: the ``Attribute`` sat in an
    ``Assign`` value, where no call-shaped rule looks. A guard that is "one
    alias away from green" is one alias away whichever alias has not been
    thought of yet, so the rule is now the NAME: any ``ast.Name`` whose id is
    ``run_evaluation``, any ``ast.Attribute`` whose attr is, any ``import``
    that binds it, and ``getattr(<anything>, "run_evaluation")``.

    ⛔ AND IT WALKS SUBPACKAGES. ``pkg.glob("*.py")`` made a future
    ``tools/longmem_eval/<sub>/entry.py`` invisible to the guard while still
    letting it reach the measurement.

    SCOPE AND RESIDUAL, stated so the promise is not read wider than it is
    (#4821 review P3). The rule is "the NAME" only for a STATICALLY SPELLED
    name: a dynamic reach such as ``operator.attrgetter("run_evaluation")``,
    ``vars(R)["run_evaluation"]``, or ``getattr`` bound to a local first
    (``g = getattr; g(R, ...)``) is not seen. None of those is reachable by
    accident — the plain alias/import/call forms the guard exists for ARE
    caught — so this is a deliberate bound, not a hole in the covered class.
    The walk is also bounded to ``tools/longmem_eval``: an entry point added
    under ``tools/*.py`` or ``graph-scripts/`` is out of scope (no such caller
    of ``run_evaluation`` exists today).
    """
    import ast

    pkg = Path(__file__).resolve().parent.parent / "tools/longmem_eval"
    offenders: dict[str, int] = {}
    for path in sorted(pkg.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits = 0
        for node in ast.walk(tree):
            # A reference is as good as a call: `R.run_evaluation` assigned to
            # a local, then called through that local, is the same bypass.
            if ((isinstance(node, ast.Name) and node.id == "run_evaluation")
                    or (isinstance(node, ast.Attribute)
                        and node.attr == "run_evaluation")):
                hits += 1
            # An import is as good as a call: `from .run import run_evaluation
            # as _x` is the same bypass under a different name.
            elif isinstance(node, ast.ImportFrom) and (
                    (node.module or "").endswith("run")):
                hits += sum(1 for a in node.names
                            if a.name == "run_evaluation")
            # A dynamic reach for the name, which no static name match sees.
            elif isinstance(node, ast.Call) and (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"):
                hits += sum(
                    1 for a in node.args
                    if isinstance(a, ast.Constant)
                    and a.value == "run_evaluation")
        if hits:
            offenders[str(path.relative_to(pkg))] = hits
    assert set(offenders) == {"run.py"}, (
        "an entry point reaches run_evaluation() directly, bypassing the "
        f"dense-leg gate (#4821): {offenders!r} — route it through "
        "run_measured_evaluation(embedder_status=gate_dense_leg(...))")


# ── R1 #1540: E2E-1/E2E-10 integration scenarios + robustness ─────────────

def test_e2e1_dedup_cap_assertion(tmp_path):
    """E2E-1 (R1 #1540): an 8-turn single session cannot monopolize the
    pool or the context — per-session chunk count ≤ max_chunks_per_session
    in BOTH ret["hits"] (the pool) and context_points, while the answer
    session's recall is preserved (crowd-out guard)."""
    q = {
        "question_id": "monopoly_q",
        "question_type": "single-session-user",
        "question": "What is the name of the cat?",
        "answer": "Whiskers",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["mono-s0", "mono-s1"],
        "haystack_dates": ["2025-06-10", "2025-06-12"],
        "answer_session_ids": ["mono-s1"],
        "haystack_sessions": [
            [{"role": "user", "content": f"filler topic {i} details",
              "has_answer": False} for i in range(8)],
            [{"role": "user", "content": "the cat is named Whiskers",
              "has_answer": True}],
        ],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)  # s0 → 4 chunks
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    max_chunks_per_session=2)

        def _chunks_of(hits, sid):
            return [h for h in hits
                    if _is_raw_chunk(h) and h["session_id"] == sid]

        assert len(_chunks_of(ret["hits"], "mono-s0")) <= 2
        assert len(_chunks_of(ret["context_points"], "mono-s0")) <= 2
        # the answer session still surfaces (pool depth + dedup)
        assert ret["session_recall@k"]["20"] == 1.0
        assert ret["session_recall@k"]["5"] >= 0.5
    finally:
        sdk.close()


def test_e2e10_budget_capped_context_v3_part(tmp_path):
    """E2E-10 V3 part (R1 #1540 + C1 #1745): many near-duplicate raw
    chunks from one session cannot blow the reader's context budget — the
    context stays <= cap, ordering follows RANK (points and chunks
    interleaved — the R1 points-first partition is deliberately reversed),
    and context_tokens is honest."""
    # The filler shares the query's content word ("destination") ON PURPOSE.
    # This test's subject is the per-session CHUNK CAP, so the near-duplicate
    # chunks have to actually be RETRIEVED — otherwise the cap is handed a
    # one-chunk set, never fires, and `chunks_capped == 0` reads as a dedup
    # regression when the dedup pass simply had nothing to cap (#10277).
    # Lexical reachability is what makes the assertion arm-independent: before
    # #10240 the shipped graph scorer's TF-IDF *fallback* leg returned all 15
    # documents regardless of relevance (it runs only when every primary leg is
    # empty), so a filler with zero token overlap still reached the pool. #10240
    # turned the BM25 arm ON by default, the lexical leg now SUCCEEDS on the
    # real question, the fallback stops running, and the irrelevant duplicates
    # correctly drop out — measured `chunks_retrieved: 1` vs `5`. Overlapping
    # the filler with the query keeps the fixture's premise true under EITHER
    # arm state (measured 5/2 with the arm ON and with TORTOISE_BM25_LEXICAL=0),
    # so a future default flip cannot silently zero this counter.
    filler = [{"role": "user", "content": f"planning detail number {i} "
               "about the destination for the upcoming trip itinerary",
               "has_answer": False}
              for i in range(9)] + [
        {"role": "user", "content": "the destination is Kyoto",
         "has_answer": True}]
    q = {
        "question_id": "dupe_q",
        "question_type": "single-session-user",
        "question": "what is the destination",
        "answer": "Kyoto",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["dupe-s0"],
        "haystack_dates": ["2025-06-10"],
        "answer_session_ids": ["dupe-s0"],
        "haystack_sessions": [filler],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)  # 5 near-duplicate chunks
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20,
                                    max_context_tokens=2000)
        assert ret["context_tokens"] <= 2000
        # rank-interleaved ordering: the context is a RANK-ORDER prefix of
        # the pool (chunks interleave at their RRF rank — no points-first
        # tiering)
        pool_ids = [h["id"] for h in ret["hits"]]
        ctx_ids = [h["id"] for h in ret["context_points"]]
        pool_rank = {pid: i for i, pid in enumerate(pool_ids)}
        assert all(pool_rank[a] < pool_rank[b]
                   for a, b in itertools.pairwise(ctx_ids))
        # honest token accounting
        assert ret["context_tokens"] == _estimate_tokens(
            render_context(ret["context_points"],
                           question_date=q.get("question_date") or None))
        # per-session dedup holds even with 5 near-duplicate chunks
        dupe_chunks = [h for h in ret["hits"] if _is_raw_chunk(h)]
        assert len(dupe_chunks) <= 3
        assert ret["dedup_stats"]["chunks_capped"] >= 2
    finally:
        sdk.close()


def test_context_cap_holds_under_pathological_content(tmp_path):
    """Estimator-limitation guard (R1 #1540): a long whitespace-free turn
    (URL/base64 — undercounted by the word-split estimator) cannot silently
    reproduce the whole-session flood: the estimate-space cap holds, the
    rendered context is strictly smaller than the full transcript, and the
    estimator limitation is recorded in the methodology."""
    # one 8000-char no-whitespace token (ONE estimate "word") + 100 wordy
    # filler turns (4000 estimate words — the cap would trim them)
    pathological = "x" * 8000
    filler = [{"role": "user",
               "content": " ".join(f"word{i}" for i in range(40)),
               "has_answer": False} for _ in range(100)]
    session = [{"role": "user", "content": pathological}, *filler]
    q = {
        "question_id": "patho_q",
        "question_type": "single-session-user",
        "question": "what is the key fact",
        "answer": "x",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["patho-s0"],
        "haystack_dates": ["2025-06-10"],
        "answer_session_ids": ["patho-s0"],
        "haystack_sessions": [session],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20,
                                    max_context_tokens=2000)
        text = render_context(ret["context_points"],
                              question_date=q.get("question_date") or None)
        assert ret["context_tokens"] <= 2000  # estimate-space cap holds
        full = _session_transcript(session)
        # the whole-session flood is NOT reproduced (the estimator
        # undercounts the no-whitespace token — one chunk slips in — but the
        # wordy tail is trimmed; real length stays bounded)
        assert len(text) < len(full)
        assert len(text) < 50_000
        assert ret["context_point_count"] > 0  # not starved
        # the estimator limitation is documented in the report methodology
        report = outcomes_to_report(
            [{
                "question_id": "q-p", "question_type": "single-session-user",
                "question_date": "2025-06-15", "label": True,
                "hypothesis": "h",
                "session_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
                "turn_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
                "evidence_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
                "chunk_evidence_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
                "n_ingest_errors": 0, "context_tokens": 100,
                "context_point_count": 1, "retrieval_latency_ms": 1.0,
                "reader_latency_ms": 1.0, "judge_latency_ms": 1.0,
                "total_ms": 1.0,
            }],
            reader_model="r", judge_model="j", ks=(5,), top_k=20, split="s",
            dataset_semantics_audit=_trusted_audit())
        assert "whitespace" in report["methodology"]["token_estimator"]
    finally:
        sdk.close()


def test_ingest_over_mixed_blob_chunk_graph(tmp_path):
    """Defensive (R1 #1540): a stale :raw blob under a session is treated
    as a raw chunk by retrieval (kind-based _is_raw_chunk) — no double
    representation of the verbatim leg beyond the cap — and new ingest
    writes chunks without touching it (fresh per-question graphs make this
    unreachable in production, but stats must reflect written chunks)."""
    sdk = _fresh_sdk(tmp_path)
    try:
        q = next(x for x in _mini() if x["question_id"] == "mini_ie_user_001")
        proj = sdk._get_proj()
        # simulate a pre-R1 graph: a stale :raw blob under session s0
        proj.g.query(
            "MERGE (s:Session {id:'lme:mini_ie_user_001:s0'}) "
            "SET s.lme_question_id='mini_ie_user_001', s.lme_session_index=0",
            params={})
        sdk._create_point("session-transcript", "stale whole-session blob",
                         id="lme:mini_ie_user_001:s0:raw",
                         session_id="mini-s0", lme_question_id="mini_ie_user_001",
                         lme_session_index=0, is_episodic=True, status="draft")
        stats = ingest_haystack(sdk, q, chunk_turns=2)
        assert stats["chunks"] == 4  # fresh chunks written, stats honest
        rows = proj.g.query(
            "MATCH (p:Point {id:$id}) RETURN count(*)",
            params={"id": "lme:mini_ie_user_001:s0:raw"}).result_set
        assert rows[0][0] == 1  # stale blob untouched (defensive)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        # the stale blob is deduped WITH the fresh chunks (same session —
        # kind-based detection, no double representation beyond the cap).
        # C5 (#1745): the default per-session cap is 3 (was 2) — the
        # assertion tracks the DEFAULT, not a hardcoded legacy value.
        s0_chunks = [h for h in ret["hits"]
                     if _is_raw_chunk(h) and h["session_id"] == "mini-s0"]
        assert len(s0_chunks) <= 3
    finally:
        sdk.close()


# ── M7 #1527: run hygiene — python guard, fingerprint, flock, instrumentation ─

def test_python_guard_refuses_lt_312(monkeypatch):
    """D9 (M7 #1527): run entry refuses Python < 3.12 with a clear message
    (pyproject requires-python >=3.12; the eval graph write path is
    3.12-only) and accepts 3.12+."""
    import tools.longmem_eval.run as run_mod
    monkeypatch.setattr(run_mod.sys, "version_info", (3, 11, 9))
    with pytest.raises(SystemExit, match=r"3\.12"):
        _assert_python_version()
    monkeypatch.setattr(run_mod.sys, "version_info", (3, 12, 0))
    _assert_python_version()  # passes
    monkeypatch.setattr(run_mod.sys, "version_info", (3, 13, 1))
    _assert_python_version()


def test_report_methodology_env_fields(tmp_path):
    """D7/D9 (M7 #1527): methodology records python_version / workers /
    dataset_fingerprint — a report always says what code produced it."""
    _, report = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), workers=4,
        dataset_fingerprint="abc123def4567890")
    m = report["methodology"]
    assert m["python_version"].startswith("3.12")
    assert m["workers"] == 4
    assert m["dataset_fingerprint"] == "abc123def4567890"
    # programmatic default is "unknown" (stable within a run)
    _, report2 = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path))
    assert report2["methodology"]["dataset_fingerprint"] == "unknown"
    assert report2["methodology"]["workers"] == 1


def test_checkpoint_fingerprint_refuses_stale_resume(tmp_path):
    """D7 (M7 #1527, E2E-2 owned negative): a resume with a different
    effective config raises CheckpointStaleError naming the differing
    fields — stale results are never silently reused."""
    cp = tmp_path / "lme-state.json"
    base = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                split="s", work_dir=str(tmp_path), checkpoint=str(cp))
    run_evaluation(_mini()[:2], **base)

    class _OtherReader(MockReader):
        model_id = "other-reader"

    with pytest.raises(CheckpointStaleError, match="reader_model"):
        run_evaluation(_mini()[:2], **dict(base, reader=_OtherReader()))
    with pytest.raises(CheckpointStaleError, match="top_k"):
        run_evaluation(_mini()[:2], **dict(base, top_k=10))
    with pytest.raises(CheckpointStaleError, match="max_retries"):
        run_evaluation(_mini()[:2], **dict(base, max_retries=1))
    with pytest.raises(CheckpointStaleError, match="ks"):
        run_evaluation(_mini()[:2], **dict(base, ks=(5, 10)))
    with pytest.raises(CheckpointStaleError, match="dataset_fingerprint"):
        run_evaluation(_mini()[:2], **dict(
            base, dataset_fingerprint="deadbeefcafe1234"))


def test_checkpoint_fingerprint_legacy_refused(tmp_path):
    """D7 (M7 #1527): a legacy v1 checkpoint (no fingerprint key) is refused
    with a clear message — the file predates the fingerprint contract."""
    cp = tmp_path / "legacy.json"
    cp.write_text(json.dumps({"outcomes": [], "failures": []}),
                  encoding="utf-8")
    with pytest.raises(CheckpointStaleError, match="fingerprint"):
        run_evaluation(_mini()[:2], reader=MockReader(), judge=MockJudge(),
                       ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
                       checkpoint=str(cp))


def test_checkpoint_fingerprint_matching_resumes(tmp_path):
    """D7 (M7 #1527): identical kwargs (incl. dataset_fingerprint) resume
    cleanly — the fingerprint is part of the checkpoint file itself."""
    cp = tmp_path / "lme-state.json"
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path), checkpoint=str(cp),
                  dataset_fingerprint="samehash0000000000")
    outcomes, _ = run_evaluation(_mini()[:2], **kwargs)
    assert len(outcomes) == 2
    outcomes2, report2 = run_evaluation(_mini()[:2], **kwargs)
    assert {o["question_id"] for o in outcomes2} == \
        {o["question_id"] for o in outcomes}
    assert report2["n_failed"] == 0
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert saved["fingerprint"]["dataset_fingerprint"] == "samehash0000000000"


def test_checkpoint_fingerprint_tr_top_k_mismatch_refused(tmp_path):
    """#2578 (Task 1, D1): tr_top_k rides the checkpoint fingerprint with
    conditional presence (present iff != the 12 default) — a 12-resume of a
    16-checkpoint is refused by the fingerprint gate (the silent cross-arm
    denominator blend the plan pins) and a same-config resume is clean."""
    cp = tmp_path / "lme-state.json"
    base = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                split="s", work_dir=str(tmp_path), checkpoint=str(cp),
                tr_top_k=16)
    outcomes, _ = run_evaluation(_mini()[:2], **base)
    assert len(outcomes) == 2
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert saved["fingerprint"]["tr_top_k"] == 16
    # same-config resume clean
    outcomes2, report2 = run_evaluation(_mini()[:2], **base)
    assert len(outcomes2) == 2 and report2["n_failed"] == 0
    # 12-resume (absent key == None) refuses naming the field
    with pytest.raises(CheckpointStaleError, match="tr_top_k"):
        run_evaluation(_mini()[:2], **dict(base, tr_top_k=12))


def test_checkpoint_fingerprint_default_tr_top_k_absent(tmp_path):
    """#2578 (Task 1, D1): a default-tr_top_k (12) run fingerprints WITHOUT
    the tr_top_k key — the pre-feature checkpoint contract stays byte-
    identical (a default resume is never refused by this feature)."""
    cp = tmp_path / "lme-state.json"
    run_evaluation(_mini()[:2], reader=MockReader(), judge=MockJudge(),
                   ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
                   checkpoint=str(cp))
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert "tr_top_k" not in saved["fingerprint"]


def test_measure_facts_gate_off_outcomes_byte_identical(tmp_path, monkeypatch):
    """#2578 (Task 1, D2): with the measurement gate OFF (default) no
    outcome carries measure_facts and the Layer-1 projection adds no
    measure_facts key — the published report stays byte-compatible with
    pre-feature consumers."""
    monkeypatch.delenv("TORTOISE_LME_MEASURE_FACTS", raising=False)
    cp = tmp_path / "lme-state.json"
    outcomes, _report = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        checkpoint=str(cp))
    for o in outcomes:
        assert "measure_facts" not in o
    proj = outcomes_to_report(outcomes, reader_model="mock",
                              judge_model="mock", ks=(5,), top_k=5,
                              split="s", dataset_semantics_audit=_trusted_audit())
    for p in proj["outcomes"]:
        assert "measure_facts" not in p


def test_measure_facts_gate_on_records_three_facts(tmp_path):
    """#2578 (Task 1, D3): with the gate ON (kwarg or env) every outcome
    carries measure_facts {gold_admitted_ids, pool_depth, reader_refusal}
    computed at the effective reader context, and the projection forwards
    them (conditional rerank_pass pattern)."""
    cp = tmp_path / "lme-state.json"
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path), checkpoint=str(cp),
                  measure_facts=True)
    outcomes, _ = run_evaluation(_mini()[:2], **kwargs)
    assert outcomes
    for o in outcomes:
        mf = o.get("measure_facts")
        assert isinstance(mf, dict)
        assert isinstance(mf["gold_admitted_ids"], list)
        assert isinstance(mf["reader_refusal"], bool)
        pd_ = mf["pool_depth"]
        assert isinstance(pd_, dict) and "marked_points_in_pool" in pd_
    proj = outcomes_to_report(
        outcomes, reader_model="mock", judge_model="mock",
        ks=(5,), top_k=5, split="s",
        dataset_semantics_audit=_trusted_audit())
    for p in proj["outcomes"]:
        assert "measure_facts" in p


def test_measure_facts_env_opt_in(tmp_path, monkeypatch):
    """#2578 (Task 1): the tri-state env opt-in enables the gate when the
    kwarg is unset (fail-safe OFF — only 1/true/yes/on enables)."""
    monkeypatch.setenv("TORTOISE_LME_MEASURE_FACTS", "1")
    cp = tmp_path / "lme-state.json"
    outcomes, _ = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        checkpoint=str(cp))
    assert all("measure_facts" in o for o in outcomes)


def test_checkpoint_two_processes_no_lost_updates(tmp_path, monkeypatch):
    """D8 (M7 #1527, surface 20): two run PROCESSES sharing one checkpoint
    merge their results under the flock — no lost updates (each process runs
    a disjoint half of the mini set; the final checkpoint holds all 5 qids).
    POSIX-only (flock); uses fork so the child inherits the module state.

    R3 (#1542) Task 5: the children pin EmbeddingModel.get → None BEFORE
    forking (fork inherits the monkeypatch) — the vector-enabled eval env
    has torch installed (sentence-transformers), and forking a process that
    imports torch/MPSGraph on macOS crashes (objc_initializeAfterForkError).
    This test exercises checkpoint merging, not retrieval — the dense leg
    is out of scope by construction.
    """
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    _no_embedder(monkeypatch)  # children inherit — no torch load in fork
    cp = str(tmp_path / "shared-state.json")
    instances = _mini()
    half = len(instances) // 2  # 2 (split 2/3)
    split_a, split_b = instances[:half], instances[half:]

    def _worker(slice_instances, out_q):
        try:
            outs, _ = run_evaluation(
                slice_instances, reader=MockReader(), judge=MockJudge(),
                ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
                checkpoint=cp)
            out_q.put([o["question_id"] for o in outs])
        except Exception as e:
            out_q.put(f"ERR:{e!r}")

    qa, qb = ctx.Queue(), ctx.Queue()
    pa = ctx.Process(target=_worker, args=(split_a, qa))
    pb = ctx.Process(target=_worker, args=(split_b, qb))
    pa.start()
    pb.start()
    pa.join(180)
    pb.join(180)
    assert pa.exitcode == 0 and pb.exitcode == 0
    got_a, got_b = qa.get(timeout=30), qb.get(timeout=30)
    assert not str(got_a).startswith("ERR"), got_a
    assert not str(got_b).startswith("ERR"), got_b
    assert len(got_a) + len(got_b) == 5
    final = json.loads(Path(cp).read_text(encoding="utf-8"))
    assert len(final["outcomes"]) == 5, \
        f"lost updates: {sorted(o['question_id'] for o in final['outcomes'])}"
    assert {o["question_id"] for o in final["outcomes"]} == \
        {q["question_id"] for q in instances}


def test_retrieval_leg_mix_and_evidence_counts(tmp_path, monkeypatch):
    """D2/D4 (M7 #1527, surface 11): retrieve_for_question reports the
    per-hit match_source aggregation (leg-mix) and the evidence_retrieved@k
    counts (the turn_recall numerator, persisted). R3 (#1542) Task 5: pinned
    to the sparse leg (EmbeddingModel.get → None) so the TF-IDF leg-mix
    assertion is deterministic in the vector-enabled eval env."""
    q = _mini()[0]  # mini_ie_user_001 — 1 evidence turn in session s1
    sdk = _fresh_sdk(tmp_path)
    try:
        _no_embedder(monkeypatch)
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5, 10, 20), top_k=20)
        lm = ret["match_source_counts"]
        assert sum(lm.values()) == len(ret["context_points"])
        # #1626: with the embedder pinned off, the sparse FTS leg matches the
        # evidence turn directly (the R2 multi-field index) — the leg-mix is
        # {"fts": n}, not TF-IDF. TF-IDF only fires when FTS ALSO misses (an
        # out-of-corpus query); this question's terms overlap the corpus.
        assert "fts" in lm  # the sparse FTS leg ran
        assert "unknown" not in lm  # match_source is never "" on hits
        for k in (5, 10, 20):
            at_k = ret["match_source_counts@k"][str(k)]
            assert sum(at_k.values()) == min(k, len(ret["hits"]))
        er = ret["evidence_retrieved@k"]
        assert er["5"] >= 1  # the evidence turn surfaces in top-5
        assert er["5"] <= er["20"]
        assert er["20"] <= sum(1 for t in q["haystack_sessions"][1]
                               if t.get("has_answer"))  # 1 evidence turn
    finally:
        sdk.close()


def test_outcome_instrumentation_fields(tmp_path):
    """D2–D5 (M7 #1527): every outcome carries the six instrumentation keys;
    pool_size is the authoritative live graph point count (turns + chunks);
    evidence_written == ingest's evidence_turns (deterministic leg);
    ingest_latency_ms isolates the write-path cost."""
    outcomes, report = run_evaluation(
        _mini(), reader=MockReader(), judge=MockJudge(),
        ks=(5, 10, 20), top_k=20, split="s", work_dir=str(tmp_path))
    assert len(outcomes) == 5
    for o in outcomes:
        for key in ("valid", "error_classes", "leg_mix", "leg_mix@k",
                    "pool_size", "evidence_written", "evidence_retrieved@k",
                    "ingest_latency_ms"):
            assert key in o, f"outcome {o['question_id']} missing {key}"
        # pool_size == turns + chunks written for THIS question (authoritative)
        assert o["pool_size"] == o["ingest"]["turns"] + o["ingest"]["chunks"]
        assert o["evidence_written"] == o["ingest"]["evidence_turns"]
        assert o["ingest_latency_ms"] > 0
        assert o["valid"] is True
        assert o["error_classes"] == {}  # M4 #1524: census dict (deterministic → empty)
    # the 2-session mini question: 6 turn points + 4 raw chunks (chunk_turns
    # default 2 → ceil(3/2)=2 windows per 3-turn session)
    by_qid = {o["question_id"]: o for o in outcomes}
    assert by_qid["mini_ie_user_001"]["pool_size"] == 10
    # report aggregates exist
    assert report["leg_mix"]["n_questions"] == 5
    assert report["pool_size"]["mean"] > 0
    assert report["evidence"]["evidence_bearing_n"] == 4
    assert report["evidence"]["evidence_absent_n"] == 1  # mini_abs
    assert report["latency_ms"]["ingest"]["mean_ms"] > 0


def test_integrity_block_and_error_census(tmp_path):
    """D1/D6 (M7 #1527, E2E-2): a run with failing questions is
    integrity.valid=false with the real numbers (invalid_rate, per-question
    error census) recorded — no degraded run can masquerade as clean."""
    class _ExplodingReader(MockReader):
        def answer(self, **kw):
            raise RuntimeError("transient provider boom")

    _, report = run_evaluation(
        _mini()[:2], reader=_ExplodingReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=0)
    integ = report["integrity"]
    assert integ["valid"] is False
    assert integ["threshold"] == 0.0
    assert integ["n_attempted"] == 2
    assert integ["n_valid"] == 0
    assert integ["n_invalid"] == 2
    assert integ["invalid_rate"] == 1.0
    # RuntimeError at the reader with 0 retries → reader:retries_exhausted
    assert integ["error_census"] == {"reader:retries_exhausted": 2}
    assert any("error census" in c for c in integ["checks"])


def test_integrity_threshold_override_recorded(tmp_path):
    """D1 (M7 #1527): a justified threshold override is recorded with its
    free text; a VIOLATED override still yields valid=false (numbers + reason
    always published)."""
    class _ExplodingReader(MockReader):
        def answer(self, **kw):
            raise RuntimeError("boom")

    _, report = run_evaluation(
        _mini()[:2], reader=_ExplodingReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=0,
        integrity_threshold=0.5,
        integrity_justification="known provider incident, will re-run")
    integ = report["integrity"]
    assert integ["threshold"] == 0.5
    assert integ["valid"] is False  # 1.0 > 0.5 — violated override is honest
    assert integ["justified"] is True
    assert "provider incident" in integ["threshold_violation_justification"]
    assert report["methodology"]["integrity_threshold"] == 0.5


def test_integrity_prints_before_score(tmp_path, capsys):
    """M4/M7 (D1): _print_summary prints the integrity block + error census
    BEFORE the accuracy score — a run's validity is asserted before its
    numbers are read."""
    class _ExplodingReader(MockReader):
        def answer(self, **kw):
            raise RuntimeError("boom")

    _, report = run_evaluation(
        _mini()[:2], reader=_ExplodingReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=0)
    _print_summary(report)
    out = capsys.readouterr().out
    assert "── integrity ──" in out
    assert "error census" in out
    assert out.index("── integrity ──") < out.index("overall accuracy")


# ── M4 (#1524): per-question valid flag + error census ─────────────────────

class _HTTPError429(Exception):
    """Duck-typed 429 (no hard requests import in tests)."""

    def __init__(self):
        super().__init__("rate limited")
        self.response = type("R", (), {"status_code": 429})()


class _FlakyExtractor:
    """A v2 extractor model whose S2/S4 always transient-fail (429) — S1
    narrative is fine, so the session pipeline completes with errors."""

    def __init__(self):
        self.last_finish_reason = None

    def complete(self, *, system, user, max_tokens=None):
        if "STORY SUMMARIZER" in system:
            return "The session revealed a new strategy."
        raise _HTTPError429()


def _no_extractor_sleep(monkeypatch):
    """Patch ONLY extractor_v2's ``time`` reference (its retry-loop sleep) —
    never the global time module: redislite's embedded server-start readiness
    poll needs real ``time.sleep`` (a global patch breaks the graph startup)."""
    import contextlib
    import types

    real = v2.time
    shim = types.ModuleType("extractor_time")
    for _name in dir(real):
        if _name.startswith("__"):
            continue
        with contextlib.suppress(Exception):  # skip un-copyable attrs
            setattr(shim, _name, getattr(real, _name))
    shim.sleep = lambda _seconds: None
    monkeypatch.setattr(v2, "time", shim)


def test_ingest_v2_rolls_census_and_valid(tmp_path, monkeypatch):
    """M4 (D4): ingest_haystack_v2 rolls each session's extractor
    error_census into stats['error_census'] and CLASSIFIES session-level
    exceptions into the same granular vocabulary."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    def _fake_extract(model, conversation, **kw):
        if conversation and conversation[0].get("content") == "boom":
            raise RuntimeError("session boom")
        return {"payload": {}, "minted_kinds": [], "supersessions": [],
                "errors": ["S2 failed: HTTP 429"], "warnings": [],
                "error_census": {"transient_429_rate_limit": 2}}

    monkeypatch.setattr(ev2, "extract_session_v2", _fake_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "census_q",
            "haystack_session_ids": ["s0", "s1"],
            "haystack_dates": ["", ""],
            "haystack_sessions": [
                [{"role": "user", "content": "boom"}],
                [{"role": "user", "content": "fine"}],
            ],
        }
        stats = ingest_haystack_v2(sdk, question, model=object(), chunk_turns=2)
        # session-level exception → granular class; extractor census rolled up
        assert stats["error_census"]["transient_unknown"] == 1
        assert stats["error_census"]["transient_429_rate_limit"] == 2
        assert len(stats["errors"]) == 2  # boom + S2-failed string
    finally:
        sdk.close()


def test_outcome_valid_and_error_classes(tmp_path, monkeypatch):
    """M4 (D4): the per-question outcome carries valid + the granular error
    census; an extraction-invalid run reports valid=false with the census
    before the score (E2E-2 offline analog)."""
    _no_extractor_sleep(monkeypatch)
    outcomes, report = run_evaluation(
        _mini()[:1], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        ingest_mode="v2", extractor_model=_FlakyExtractor(),
    )
    assert len(outcomes) == 1
    o = outcomes[0]
    assert o["valid"] is False
    assert o["error_classes"]["transient_429_rate_limit"] >= 1
    integ = report["integrity"]
    assert integ["valid"] is False
    assert integ["invalid_rate"] == 1.0
    assert integ["error_census"]["transient_429_rate_limit"] >= 1
    assert integ["n_failed"] == 0  # completed-but-invalid ≠ question failure


def test_checkpoint_roundtrip_preserves_valid(tmp_path, monkeypatch):
    """M4 (D4): valid + error_classes survive the checkpoint round-trip
    (JSON-generic save/load — a resumed run reuses them)."""
    _no_extractor_sleep(monkeypatch)
    cp = tmp_path / "lme-census.json"
    run_evaluation(
        _mini()[:1], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        checkpoint=str(cp), ingest_mode="v2",
        extractor_model=_FlakyExtractor(),
    )
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert saved["outcomes"][0]["valid"] is False
    assert saved["outcomes"][0]["error_classes"]["transient_429_rate_limit"] >= 1


# ── Task 7 (#1524): _call_with_backoff fatal-class awareness (M2 pin) ──────

def test_backoff_skips_fatal_4xx(monkeypatch):
    """A fatal-class error (401/402/403 per the P2 taxonomy) is raised
    immediately by _call_with_backoff — no retry, no backoff sleep. Pinned
    so the harness's fatal-class awareness cannot regress."""
    from tools.longmem_eval.run import _call_with_backoff

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

    class _HTTPError(Exception):
        def __init__(self, status):
            super().__init__(f"HTTP {status}")
            self.response = type("R", (), {"status_code": status})()

    calls = {"n": 0}

    def _boom():
        calls["n"] += 1
        raise _HTTPError(401)

    with pytest.raises(_HTTPError):
        _call_with_backoff(_boom, what="test", retries=3)
    assert calls["n"] == 1
    assert sleeps == []


def test_backoff_still_retries_transient(monkeypatch):
    """Transient classes keep the backoff path (existing behavior pinned)."""
    from tools.longmem_eval.run import _call_with_backoff

    monkeypatch.setattr("time.sleep", lambda _: None)
    calls = {"n": 0}

    def _flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise _HTTPError429()
        return "ok"

    assert _call_with_backoff(_flaky, what="test", retries=2) == "ok"
    assert calls["n"] == 3
# ═══════════════════════════════════════════════════════════════════════════
# R3 #1542 — dense leg enabled: embedder pre-flight (D2), write-time
# embedding coverage (D3), vector-leg trace + "legs" (D4), methodology keys
# (D5), vector-strategy verification in the eval path (Task 5).
# ═══════════════════════════════════════════════════════════════════════════

# ── D2: embedder pre-flight (never silent None) ───────────────────────────

class _BrokenEncodeModel:
    """An embedder that loads but fails at encode time (present-but-broken —
    distinct from a missing embedder)."""
    model_id = "all-MiniLM-L6-v2"

    def encode(self, texts, batch_size=32, show_progress_bar=False):
        raise RuntimeError("encode boom")


class _WrongDimModel:
    """An embedder that returns a non-384-dim vector (a swap must be
    caught, not silently used — #399 calibration is model-specific)."""
    model_id = "all-MiniLM-L6-v2"

    def encode(self, texts, batch_size=32, show_progress_bar=False):
        import numpy as np
        return np.zeros((len(texts), 512))


def test_preflight_embedder_missing_required_run_exits(monkeypatch, capsys):
    """D2 (R3) + #4718: EmbeddingModel.get() → None on a run that REQUIRES
    the dense leg → SystemExit(1) with the exact remediation commands on
    stderr — the dense leg can never silently degrade (#1626: numeric exit
    code; the message goes to stderr, consistent with the PreflightError
    path). #4718: the failure is attributable — it names the reason, the
    load budget used, and that no measurement was produced."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))
    with pytest.raises(SystemExit) as ei:
        _preflight_embedder(dense_leg_required=True)
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "no_embedder" in err
    assert "load_timeout=600s" in err
    assert "NO measurement" in err
    assert "--extra embeddings" in err
    assert "bge-small-en-v1.5" in err  # #1349 swap: the remediation names the new default


def test_preflight_embedder_get_raising_fails_closed(monkeypatch, capsys):
    """#4718 (declared threat class 3): a ``get()`` that RAISES — e.g. an
    import error inside the loader — must be treated exactly like a ``None``
    return. The gate must not leak the exception past the fail-closed path and
    must not let a required run proceed."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel

    def _boom(*, load_timeout=None):
        raise RuntimeError("import error inside the loader")

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(_boom))
    with pytest.raises(SystemExit) as ei:
        _preflight_embedder(dense_leg_required=True)
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "no_embedder" in err
    assert "NO measurement" in err
    # the waiver path must swallow it too (record + continue, never raise)
    status = _preflight_embedder(dense_leg_required=False)
    assert status["available"] is False
    assert status["reason"] == "no_embedder"


def test_preflight_embedder_waived_warns_and_continues(monkeypatch, capsys):
    """#4718: --skip-preflight is the ONE explicit dense-leg waiver. It
    records the unavailable status and continues (the escape hatch that
    keeps debugging/offline runs possible), and the line uses WAIVED
    vocabulary so it can never be mistaken for a measurement's warning."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))
    status = _preflight_embedder(dense_leg_required=False)  # must not raise
    assert status["available"] is False
    assert status["reason"] == "no_embedder"
    assert "WAIVED by --skip-preflight" in capsys.readouterr().err
    # the version field is well-formed — str when the extra is installed
    # (this env), null when absent — never an exception
    assert isinstance(status["sentence_transformers_version"],
                      (str, type(None)))


def test_preflight_embedder_present_probe_ok():
    """D2 (R3): embedder present + probe encode OK → the status dict carries
    model identity, the resolved sentence-transformers version and
    available=True / reason=None."""
    from tools.longmem_eval.run import _preflight_embedder
    _require_embedder()
    status = _preflight_embedder(dense_leg_required=True)
    assert status["available"] is True
    assert status["reason"] is None
    # #1349 swap: the model identity is the PINNED production default (bge),
    # not the pre-swap all-MiniLM — compare against the live constant so a
    # future swap can't strand this assert again (it was dormant behind the
    # no-embedder skip during the #2573 HF-cache eviction and red'd on the
    # restored bge cache).
    from tortoise.embeddings import EMBEDDING_MODEL
    assert status["model"] == EMBEDDING_MODEL
    assert isinstance(status["sentence_transformers_version"], str)


def test_preflight_embedder_encode_raises(monkeypatch, capsys):
    """D2 (R3) + #4718: a present-but-broken embedder (encode raises) →
    reason='encode_failed'; a required run exits, a waived run continues.
    #1626: exit code is numeric (1); the reason is on stderr."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(
        lambda load_timeout=None: _BrokenEncodeModel()))
    with pytest.raises(SystemExit) as ei:
        _preflight_embedder(dense_leg_required=True)
    assert ei.value.code == 1
    assert "encode_failed" in capsys.readouterr().err
    status = _preflight_embedder(dense_leg_required=False)
    assert status["available"] is False
    assert status["reason"] == "encode_failed"


def test_preflight_embedder_wrong_dim(monkeypatch, capsys):
    """D2 (R3) + #4718: a swapped/wrong-dimension model → reason=
    'dim_mismatch' (a run can never publish vector_strategy=enabled with a
    broken dim). It is fatal for a required run and recorded for a waived
    one."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(
        lambda load_timeout=None: _WrongDimModel()))
    with pytest.raises(SystemExit) as ei:
        _preflight_embedder(dense_leg_required=True)
    assert ei.value.code == 1
    assert "dim_mismatch" in capsys.readouterr().err
    status = _preflight_embedder(dense_leg_required=False)
    assert status["available"] is False
    assert status["reason"] == "dim_mismatch"


def test_preflight_embedder_load_budget_follows_requirement(monkeypatch):
    """#4718: the load budget follows the SAME predicate as the gate. A
    required leg gets the real cold-load window (600s — #1349 raised the
    product default off 30s for exactly this reason); an explicitly waived
    leg gets the short 30s probe so a debugging run does not stall ten
    minutes before continuing."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    seen: dict[str, float | None] = {}

    def _fake_get(*, load_timeout=None):
        seen["load_timeout"] = load_timeout
        return None

    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(_fake_get))
    with pytest.raises(SystemExit):
        _preflight_embedder(dense_leg_required=True)
    assert seen["load_timeout"] == 600.0
    _preflight_embedder(dense_leg_required=False)
    assert seen["load_timeout"] == 30.0


# ── #4718: the dense leg fails CLOSED for every run that requires it ────────
#
# The gate used to key on `--mock`, which is a reader/judge flag. That made
# `--retrieval-only --mock` — the sealed retrieval-measurement command, real
# retriever against a real graph with only reader/judge mocked out — inherit
# the offline harness's warn-and-continue, so a loaded host emitted a
# keyword-only report that read as a measurement. The receipt this bug
# produced is self-titled "BLOCKER EVIDENCE — NOT A MEASUREMENT" because a
# human refused to record it by hand (docs/scoping/receipts/
# 2026-09-22-2513-embedder-preflight-blocker.json). The code must enforce
# what that human had to notice: an unavailable dense leg is fatal unless the
# operator EXPLICITLY waives it with --skip-preflight.


def test_retrieval_only_mock_dense_leg_failure_fails_closed(
        monkeypatch, tmp_path, capsys):
    """#4718: --retrieval-only --mock is a MEASUREMENT, so an embedder that
    cannot load must abort with a non-zero exit BEFORE any report exists.

    RED before the fix: the gate keyed on ``--mock`` and warned-and-continued,
    so no SystemExit happened at the gate — the run went on to fail only
    incidentally, far downstream, after the keyword-only report had already
    been WRITTEN (the retrieval-only summary crash, #4803). That is exactly
    the indistinguishable-from-a-result receipt this gate now prevents:
    the assertion below on the gate's own message is what makes the RED
    attributable to the dense leg rather than to that crash."""
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))
    out = tmp_path / "report.json"
    with pytest.raises(SystemExit) as ei:
        run_mod.run_main([
            "--data", str(MINI), "--limit", "1", "--split", "s",
            "--retrieval-only", "--mock", "--output", str(out)])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "no_embedder" in err          # attributable: the reason
    assert "no measurement" in err.lower()
    assert not out.exists()              # no receipt to mistake for a result


def test_mock_smoke_dense_leg_failure_fails_closed(
        monkeypatch, tmp_path, capsys):
    """#4718: ``--mock`` selects the reader/judge, NOT an authorisation to
    run without the dense leg — so the offline harness smoke fails closed
    too. `--mock` is therefore structurally not a route to a degraded
    number; the explicit escape hatch is ``--skip-preflight`` (pinned by the
    companion test below).

    RED before the fix: --mock warns-and-continues and the run completes."""
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))
    out = tmp_path / "report.json"
    with pytest.raises(SystemExit) as ei:
        run_mod.run_main([
            "--data", str(MINI), "--limit", "1", "--split", "s",
            "--mock", "--output", str(out)])
    assert ei.value.code == 1
    assert "no measurement" in capsys.readouterr().err.lower()
    assert not out.exists()


def test_skip_preflight_waives_dense_leg_and_still_runs(monkeypatch, tmp_path):
    """#4718 companion: --skip-preflight is the ONE explicit waiver of the
    dense-leg gate (documented as debugging/offline only). With the embedder
    pinned out the run must still reach the question loop and record the
    dense leg as unavailable — the fail-closed change must not remove the
    escape hatch.

    Passes before AND after the fix: this is the guard against the fix
    over-reaching into a total removal of the offline path."""
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: None))
    out = tmp_path / "report.json"
    report = run_mod.run_main([
        "--data", str(MINI), "--limit", "1", "--split", "s", "--mock",
        "--skip-preflight", "--output", str(out)])
    assert report["methodology"]["vector_strategy"] == "unavailable"
    assert out.is_file()


def test_required_dense_leg_end_to_end_completes_with_leg_enabled(
        monkeypatch, tmp_path):
    """#4718: the REQUIRED-leg happy path, end to end through ``run_main``.

    The fail-closed tests above pin the failure side; nothing else exercises
    ``run_main`` with a dense leg that is required AND available — the
    unit-level ``test_preflight_embedder_present_probe_ok`` skips on a host
    without the real embedder, so the wiring from the gate through to
    ``methodology.vector_strategy`` had no end-to-end coverage.

    No ``--mock`` waiver and no ``--skip-preflight``: the gate must pass on
    its own, the question loop must run, and the report must record the leg
    as ENABLED (the mirror image of the two fail-closed tests, which assert
    no report is written at all).
    """
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel

    class _FakeEmbedder:
        def encode(self, texts):
            return [[0.0] * 384 for _ in texts]

    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: _FakeEmbedder()))
    out = tmp_path / "report.json"
    report = run_mod.run_main([
        "--data", str(MINI), "--limit", "1", "--split", "s",
        "--mock", "--output", str(out)])
    m = report["methodology"]
    assert m["vector_strategy"] == "enabled"
    assert m["embedder"]["available"] is True
    assert out.is_file()


def test_report_methodology_embedder_keys_always_emitted():
    """D5 (R3): build_report ALWAYS emits methodology.embedder +
    methodology.vector_strategy — without embedder_status the not_checked
    default (a report is never keyless about the dense leg), with it the
    status flows through and vector_strategy flips to enabled."""
    from tools.longmem_eval.report import DEFAULT_EMBEDDER_STATUS

    def _outcome(qid):
        return {
            "question_id": qid, "question_type": "single-session-user",
            "label": True, "session_recall@k": {"5": 1.0},
            "turn_recall@k": {"5": 0.5}, "evidence_recall@k": {"5": 1.0},
            "chunk_evidence_recall@k": {"5": 0.5}, "n_ingest_errors": 0,
            "context_tokens": 10, "context_point_count": 1,
            "retrieval_latency_ms": 1.0, "reader_latency_ms": 1.0,
            "judge_latency_ms": 1.0, "total_ms": 3.0,
        }

    base = dict(reader_model="r", judge_model="j", ks=(5,), top_k=5,
                split="s", dataset_semantics_audit=_trusted_audit())
    m = outcomes_to_report([_outcome("q-e1")], **base)["methodology"]
    assert m["embedder"] == DEFAULT_EMBEDDER_STATUS
    assert m["vector_strategy"] == "unavailable"
    m2 = outcomes_to_report(
        [_outcome("q-e2")], **base,
        embedder_status={"model": "all-MiniLM-L6-v2",
                         "sentence_transformers_version": "5.7.0",
                         "available": True, "reason": None})["methodology"]
    assert m2["embedder"]["available"] is True
    assert m2["embedder"]["reason"] is None
    assert m2["vector_strategy"] == "enabled"


# ── D3: write-time embedding coverage (observable) ────────────────────────

def test_write_time_embeddings_land_on_points_and_chunks(tmp_path):
    """D3 (R3): write-time embeddings land on every point + chunk for the
    question — coverage == 1.0 and min embedding dim == 384 in the fresh
    graph protocol (the dense leg is observed, not assumed)."""
    _require_embedder()
    q = _mini()[0]  # mini_ie_user_001: 6 turn points + 4 raw chunks
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["points_total"] == 10
        assert ret["points_embedded"] == 10
        assert ret["embedding_coverage"] == 1.0
        # dim check via get_point (size() is unsupported on vecf32 in
        # FalkorDBLite — the read-back property is a plain 384-list)
        dims = [len(p["embedding"]) for p in
                (sdk._get_point(f"lme:{q['question_id']}:s0:t0"),
                 sdk._get_point(f"lme:{q['question_id']}:s1:c1"))]
        assert all(d == 384 for d in dims)
    finally:
        sdk.close()


def test_write_time_embeddings_absent_without_embedder(tmp_path, monkeypatch):
    """D3 (R3): without the embedder coverage is 0.0 — observable, never
    silent — and the trace records the vector leg as no_embedder."""
    _no_embedder(monkeypatch)
    q = _mini()[0]
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q, chunk_turns=2)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["points_total"] == 10
        assert ret["points_embedded"] == 0
        assert ret["embedding_coverage"] == 0.0
        vec = next(e for e in ret["legs"] if e["leg"] == "vector")
        assert vec["ran"] is False
        assert vec["reason"] == "no_embedder"
    finally:
        sdk.close()


def test_truncated_chunk_still_embedded(tmp_path):
    """D3 (R3): a >512-word point (compute_embedding truncates to 512 words)
    still embeds — embedding non-null, coverage stays 1.0 (pins the
    truncation branch)."""
    _require_embedder()
    long_text = " ".join(f"word{i}" for i in range(700))
    q = {
        "question_id": "mini_long_001",
        "question_type": "single-session-user",
        "question": "what is the fact?",
        "answer": "word0",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["long-s0"],
        "haystack_dates": ["2025-06-10"],
        "haystack_sessions": [[
            {"role": "user", "content": long_text, "has_answer": True}]],
        "answer_session_ids": ["long-s0"],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["points_total"] == 2  # turn point + 1 raw chunk
        assert ret["points_embedded"] == 2
        assert ret["embedding_coverage"] == 1.0
    finally:
        sdk.close()


def test_empty_graph_question_shape(tmp_path):
    """D3/D4 (R3): a question with zero haystack sessions → zero Points →
    embedding_coverage is None (pinned shape, no crash) and the vector leg
    records {ran: True, count: 0, reason: 'no_embeddings'} (0-row + zero
    embedded points per the D4 pinned mapping — NOT empty_results, which is
    reserved for embedded-points-present-but-no-matches)."""
    _require_embedder()
    q = {
        "question_id": "mini_empty_001",
        "question_type": "single-session-user",
        "question": "nothing here",
        "answer": "",
        "question_date": "2025-06-15",
        "haystack_session_ids": [],
        "haystack_dates": [],
        "haystack_sessions": [],
        "answer_session_ids": [],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["points_total"] == 0
        assert ret["embedding_coverage"] is None
        vec = next(e for e in ret["legs"] if e["leg"] == "vector")
        assert vec["ran"] is True
        assert vec["count"] == 0
        assert vec["reason"] == "no_embeddings"
        assert ret["session_recall@k"]["5"] == 0.0  # recall path no crash
    finally:
        sdk.close()


def test_checkpoint_resume_old_shape(tmp_path):
    """D3 (R3): a pre-R3 checkpoint (outcomes WITHOUT the coverage/legs keys)
    resumes without KeyError — the final report carries embedding_coverage:
    None / legs: [] defaults (visible, never silent, never a crash)."""
    cp = tmp_path / "pre-r3-state.json"
    kwargs = dict(reader=MockReader(), judge=MockJudge(), ks=(5,), top_k=5,
                  split="s", work_dir=str(tmp_path))
    run_evaluation(_mini()[:1], checkpoint=str(cp), **kwargs)
    saved = json.loads(Path(cp).read_text(encoding="utf-8"))
    for o in saved["outcomes"]:
        for k in ("points_total", "points_embedded", "embedding_coverage",
                  "legs"):
            o.pop(k, None)
    Path(cp).write_text(json.dumps(saved), encoding="utf-8")
    outcomes, report = run_evaluation(_mini()[:1], checkpoint=str(cp),
                                      **kwargs)
    assert len(outcomes) == 1  # resumed from the pre-R3 checkpoint
    po = report["outcomes"][0]
    assert po["points_total"] is None
    assert po["points_embedded"] is None
    assert po["embedding_coverage"] is None
    assert po["legs"] == []
    # the current run's own pre-flight default is recorded (never keyless)
    assert report["methodology"]["embedder"]["reason"] == "not_checked"


# ── D4: vector-leg trace + "legs" surfacing (E2E-1 never-null) ────────────

def test_tortoise_fts_query_records_no_embedder_and_encode_failed(
        tmp_path, monkeypatch):
    """D4 (R3): tortoise_fts_query distinguishes no_embedder (get() → None)
    from encode_failed (get() returns a model whose encode raises) — the
    two failure modes were previously conflated into silent query_vec=None."""
    from tortoise.embeddings import EmbeddingModel
    q = _mini()[0]
    # (a) no_embedder
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        monkeypatch.setattr(EmbeddingModel, "get",
                            staticmethod(lambda load_timeout=None: None))
        trace: list[dict] = []
        sdk._tortoise_fts_query(q["question"], limit=5, leg_trace=trace)
        vec = next(e for e in trace if e["leg"] == "vector")
        assert vec["reason"] == "no_embedder"
        assert vec["ran"] is False
    finally:
        sdk.close()
    # (b) encode_failed
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        monkeypatch.setattr(EmbeddingModel, "get", staticmethod(
            lambda load_timeout=None: _BrokenEncodeModel()))
        trace = []
        sdk._tortoise_fts_query(q["question"], limit=5, leg_trace=trace)
        vec = next(e for e in trace if e["leg"] == "vector")
        assert vec["reason"] == "encode_failed"
        assert vec["ran"] is False
    finally:
        sdk.close()


def test_wrong_dim_node_fts_still_hits(tmp_path):
    """#8430: a wrong-DIMENSION node costs its own dense row, not the leg.

    The node is malformed by DIMENSION (`[0.1, 0.2]` against the 384-dim query)
    — #8430's root. #8430's read-seam fix drops that row, so the leg reason is
    `ok` (it answered from the rows it can read) and FTS still returns hits.
    Before #8430 one such node made the whole `MATCH` raise and the leg recorded
    `query_failed`; the degradation contract this file exists for — "a dead
    vector leg must never cost the FTS match" — is unchanged and still pinned by
    the FTS assertions below.
    """
    _require_embedder()
    q = {
        "question_id": "mini_poison_001",
        "question_type": "single-session-user",
        "question": "board game",
        "answer": "Catan",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["poison-s0"],
        "haystack_dates": ["2025-06-10"],
        "haystack_sessions": [[
            {"role": "user", "content": "My favorite board game is Catan.",
             "has_answer": True}]],
        "answer_session_ids": ["poison-s0"],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        sdk._get_proj().g.query(
            "CREATE (p:Point {id:'poisoned', content:'board game', "
            "pointKind:'statement', lme_question_id:$q, "
            "embedding:[0.1, 0.2]})",
            params={"q": q["question_id"]})
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        vec = next(e for e in ret["legs"] if e["leg"] == "vector")
        assert vec["reason"] == "ok", (
            f"the vector leg recorded {vec['reason']!r} — one wrong-width stored "
            "List is still aborting the whole MATCH (#8430)")
        assert vec["degraded"] is False
        fts = next(e for e in ret["legs"] if e["leg"] == "fts")
        assert fts["reason"] == "ok"
        assert any(h["id"] == "poisoned" for h in ret["hits"])
    finally:
        sdk.close()


def test_trace_timeout_on_overrun(tmp_path, monkeypatch):
    """D4 (R3): a strategy overrunning the 500ms collective deadline is
    self-recorded as reason='timeout' (never absent), the merge is
    non-blocking (no join past the deadline), and the outcome's legs are a
    snapshot — a late append to one outcome cannot rewrite another's."""
    import time
    _require_embedder()
    q = _mini()[0]
    sdk = _fresh_sdk(tmp_path / "timeout")
    try:
        ingest_haystack(sdk, q)
        proj = sdk._get_proj()
        real_query = proj.g._g.query  # the guarded wrapper is read-only; patch
        # the underlying graph handle (all queries funnel through it)

        def _slow_vector_query(*args, **kwargs):
            cypher = args[0]
            if "euclideanDistance" in cypher:
                time.sleep(0.8)
            return real_query(*args, **kwargs)

        monkeypatch.setattr(proj.g._g, "query", _slow_vector_query)
        t0 = time.monotonic()
        trace: list[dict] = []
        sdk._tortoise_fts_query(q["question"], limit=5, leg_trace=trace)
        elapsed = time.monotonic() - t0
        vec = next(e for e in trace if e["leg"] == "vector")
        assert vec["reason"] == "timeout"  # never absent
        assert vec["ran"] is True and vec["degraded"] is True
        # The MERGE is non-blocking — the timeout entry is synthesized at the
        # deadline, not after the overrunning worker finishes; the call is
        # bounded by the worker's own duration + overhead (the executor
        # shutdown joins workers to keep graph access serialized). A join-
        # past-the-deadline merge would add the full sleep on top.
        assert elapsed < 1.2, \
            f"call unacceptably blocked on the overrun worker ({elapsed:.2f}s)"
        # the retrieve-level legs are snapshotted per outcome
        ret1 = retrieve_for_question(sdk, q, ks=(5,), top_k=5)
        assert any(e["leg"] == "vector" for e in ret1["legs"])
        ret2 = retrieve_for_question(sdk, q, ks=(5,), top_k=5)
        assert ret2["legs"] is not ret1["legs"]
        ret1["legs"].append({"leg": "vector", "ran": True,
                             "degraded": False, "reason": "late", "count": 0})
        assert all(e["reason"] != "late" for e in ret2["legs"])
    finally:
        sdk.close()


def test_fallback_entry_all_early_returns(tmp_path, monkeypatch):
    """D4 (R3): the fallback entry is appended on EVERY early-return branch
    of tortoise_fts_query — snapshot path (tfidf_snapshot), legacy
    fallback_tfidf path (tfidf_legacy), and the non-point return []
    (no_fallback_applicable)."""
    import tortoise.fallback_snapshot as fb_snap
    q = _mini()[0]
    _no_embedder(monkeypatch)  # sparse-leg path: every strategy fails
    # #1626: use a FTS-miss query — the R2 multi-field index matches the
    # question's own terms directly (FTS returns hits → no fallback fires).
    # A token absent from the corpus makes FTS miss → the fallback runs.
    miss = "qqqzxwv nonexistent"
    # (a) snapshot path — the cached lean snapshot serves the fallback
    sdk = _fresh_sdk(tmp_path / "a")
    try:
        ingest_haystack(sdk, q)
        trace: list[dict] = []
        sdk._tortoise_fts_query(miss, limit=5, leg_trace=trace)
        fb = next(e for e in trace if e["leg"] == "fallback")
        assert fb["reason"] == "tfidf_snapshot"
        # Zero-score fallback rows are pruned (#15555), so an absent-term
        # query legitimately returns no hits.
        assert fb["count"] == 0
    finally:
        sdk.close()
    # (b) legacy path — build_snapshot → None forces fallback_tfidf
    # (distinct graph dir: _fresh_sdk reuses one path, and the snapshot
    # store is keyed by graph_name — a re-ingested same-path graph would
    # serve part (a)'s cached snapshot instead of rebuilding)
    monkeypatch.setattr(fb_snap, "build_snapshot", lambda proj: None)
    sdk = _fresh_sdk(tmp_path / "b")
    try:
        ingest_haystack(sdk, q)
        trace = []
        sdk._tortoise_fts_query(miss, limit=5, leg_trace=trace)
        fb = next(e for e in trace if e["leg"] == "fallback")
        assert fb["reason"] == "tfidf_legacy"
        assert fb["count"] == 0
    finally:
        sdk.close()
    # (c) non-point entity → no fallback runs → no_fallback_applicable,
    # appended LAST (never after the fallback entry can come another)
    sdk = _fresh_sdk(tmp_path / "c")
    try:
        trace = []
        sdk._tortoise_fts_query(miss, entity_type="event",
                               limit=5, leg_trace=trace)
        fb = next(e for e in trace if e["leg"] == "fallback")
        assert fb["reason"] == "no_fallback_applicable"
        assert trace[-1]["leg"] == "fallback"
    finally:
        sdk.close()


def test_encode_broken_no_contradiction(tmp_path, monkeypatch):
    """D2/D5 (R3): an embedder whose encode raises → embedding_coverage ==
    0.0 AND methodology.vector_strategy != 'enabled' — the report never
    contradicts itself; the trace records encode_failed, not no_embedder."""
    from tools.longmem_eval.run import _preflight_embedder
    from tortoise.embeddings import EmbeddingModel
    monkeypatch.setattr(EmbeddingModel, "get", staticmethod(
        lambda load_timeout=None: _BrokenEncodeModel()))
    q = _mini()[0]
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        assert ret["embedding_coverage"] == 0.0
        vec = next(e for e in ret["legs"] if e["leg"] == "vector")
        assert vec["reason"] == "encode_failed"
    finally:
        sdk.close()
    # #4718: obtain the degraded status through the explicit waiver — a
    # required pre-flight now raises instead of returning the status, and
    # this test is about the report never contradicting itself.
    status = _preflight_embedder(dense_leg_required=False)
    assert status["reason"] == "encode_failed"
    outcomes, report = run_evaluation(
        _mini()[:1], reader=MockReader(), judge=MockJudge(), ks=(5,),
        top_k=5, split="s", work_dir=str(tmp_path), embedder_status=status)
    assert len(outcomes) == 1
    assert report["methodology"]["vector_strategy"] != "enabled"


def test_legs_recorded_never_null(tmp_path):
    """D4 (R3, E2E-1): retrieve_for_question returns legs with a vector
    entry carrying a boolean ran — the leg-mix precondition is recorded per
    question, never null; the shape rule 'reason never null when degraded'
    holds for every entry."""
    _require_embedder()
    q = _mini()[0]
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        legs = ret["legs"]
        assert legs  # never null/empty
        vec = next(e for e in legs if e["leg"] == "vector")
        assert vec["ran"] is True
        for e in legs:
            assert set(e) >= {"leg", "ran", "degraded", "reason", "count"}
            if e["degraded"]:
                assert e["reason"] is not None  # shape rule
    finally:
        sdk.close()


def test_leg_trace_default_none_byte_identical(tmp_path):
    """D4 (R3): default leg_trace=None → no trace, byte-identical results
    (hit ids equal with and without the kwarg)."""
    q = _mini()[0]
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        base = sdk._tortoise_fts_query(q["question"], limit=5)
        trace: list[dict] = []
        traced = sdk._tortoise_fts_query(q["question"], limit=5,
                                        leg_trace=trace)
        assert [h["id"] for h in base] == [h["id"] for h in traced]
        assert trace  # tracing recorded entries
    finally:
        sdk.close()


# ── Task 5: sparse-leg tests pinned (env-independent) + vector verified ───

def test_vector_strategy_verified_in_eval_path(tmp_path):
    """E2E-1 alignment (R3 #1542, Task 5): a paraphrased query with ZERO
    token overlap with the fact surfaces it via the semantic (vector) leg in
    the ACTUAL eval path — the dense leg is verified end-to-end, not just
    unit-tested (skip-if-no-embedder)."""
    _require_embedder()
    q = {
        "question_id": "mini_semantic_elixir_001",
        "question_type": "single-session-user",
        "question": "Which programming language does this person prefer "
                    "for coding?",
        "answer": "Elixir",
        "question_date": "2025-06-15",
        "haystack_session_ids": ["sem-s0"],
        "haystack_dates": ["2025-06-10"],
        "haystack_sessions": [[
            {"role": "user",
             "content": "I really enjoy building side projects with Elixir "
                        "these days.",
             "has_answer": True}]],
        "answer_session_ids": ["sem-s0"],
    }
    sdk = _fresh_sdk(tmp_path)
    try:
        ingest_haystack(sdk, q)
        ret = retrieve_for_question(sdk, q, ks=(5,), top_k=20)
        # the zero-overlap fact surfaces in top-k via the semantic leg
        elixir_hits = [h for h in ret["hits"] if "Elixir" in h["content"]]
        assert elixir_hits, "the Elixir point must surface in top-k"
        vec = next(e for e in ret["legs"] if e["leg"] == "vector")
        assert vec["ran"] is True
        assert vec["count"] > 0
        # never null: every hit carries a non-empty match_source
        assert all(h.get("match_source") for h in ret["hits"])
        assert ret["embedding_coverage"] == 1.0
    finally:
        sdk.close()


# ── M8 (#1528): statistical discipline — Wilson CI + exact McNemar ──────

@pytest.mark.parametrize("w,l,expected", [
    (4, 1, 0.375),     # Abstention shared 28 — the v2 "win" that was NOT significant
    (11, 10, 1.0),     # MSR 121 shared
    (19, 18, 1.0),     # TR 130 shared
    (3, 15, 0.0075),   # IE — significant but 9/15 losses never ran extraction
    (1, 0, 1.0), (5, 0, 0.0625), (0, 0, 1.0),
])
def test_mcnemar_exact_fixtures(w, l, expected):  # noqa: E741 — w/l pairs
    """Two-sided exact binomial McNemar, pinned to /tmp/v3-synth/02-validity.md."""
    assert mcnemar_exact(w, l) == pytest.approx(expected, abs=1e-3)


@pytest.mark.parametrize("k,n,expected", [
    (20, 28, (0.529, 0.847)),   # Abstention baseline
    (63, 121, (0.432, 0.608)),  # MSR baseline
    (72, 133, (0.457, 0.624)),  # MSR v2
    (0, 10, (0.0, 0.278)),
    (0, 0, (0.0, 0.0)),         # empty denominator → (0,0), never nan
])
def test_wilson_ci_fixtures(k, n, expected):
    """95% Wilson, no continuity correction — recomputed for the validity synthesis."""
    lo, hi = wilson_ci(k, n)
    assert lo == pytest.approx(expected[0], abs=1e-3)
    assert hi == pytest.approx(expected[1], abs=1e-3)


# ── M8 (#1528): compare_reports — shared-qid deltas, McNemar, flip lists ──

def _cmp_report(outcomes, failures, tag, reader_model="reader-x"):
    """Minimal report dict for compare_reports (the comparison reads
    outcomes/failures/methodology only — no build_report gate needed)."""
    return {
        "benchmark": "LongMemEval",
        "dataset": "xiaowu0162/longmemeval-cleaned",
        "split": "s",
        "n_questions": len(outcomes),
        "outcomes": outcomes,
        "failures": failures,
        "n_failed": len(failures),
        "methodology": {
            "dataset_source": "xiaowu0162/longmemeval-cleaned",
            "split": "s",
            "reader_model": reader_model,
            "judge_model": "judge-gpt4o",
            "ingest_mode": "deterministic",
            "reader_prompt_hash": "deadbeefcafe1234",
            "git_sha": "c0ffee",
            "run_at_utc": "2026-08-20T00:00:00Z",
        },
    }


def _msr_outcome(qid, label, *, sp20=0.9, ctx=1000, errs=0, points=0):
    return {"question_id": qid, "question_type": "multi-session", "label": label,
            "session_recall@k": {"20": sp20}, "context_tokens": ctx,
            "n_ingest_errors": errs, "context_point_count": points}


def _msr_reports():
    """Validity-synthesis-verified MSR numbers (regression fixture, not a
    tuning target): 121 shared qids, baseline 63/121 correct, v2 64/121 on
    the shared set (11 b-wins / 10 a-wins), 12 qids failed-in-A with 8/12
    correct in B — all zero-point."""
    a_out, b_out = [], []
    for i in range(53):      # concordant correct
        a_out.append(_msr_outcome(f"msr_cc_{i:03d}", True))
        b_out.append(_msr_outcome(f"msr_cc_{i:03d}", True))
    for i in range(47):      # concordant wrong
        a_out.append(_msr_outcome(f"msr_cw_{i:03d}", False))
        b_out.append(_msr_outcome(f"msr_cw_{i:03d}", False))
    for i in range(11):      # b-wins (A wrong / B right)
        a_out.append(_msr_outcome(f"msr_bwin_{i:03d}", False))
        b_out.append(_msr_outcome(f"msr_bwin_{i:03d}", True))
    for i in range(10):      # a-wins (A right / B wrong)
        a_out.append(_msr_outcome(f"msr_awin_{i:03d}", True))
        b_out.append(_msr_outcome(f"msr_awin_{i:03d}", False))
    restored = [f"msr_failed_{i:03d}" for i in range(12)]
    correct_in_b = {f"msr_failed_{i:03d}" for i in range(8)}
    a_failures = [{"question_id": q, "question_type": "multi-session",
                   "error": "reader:retries_exhausted",
                   "failed_at_utc": "2026-08-20T00:00:00Z"} for q in restored]
    for q in restored:
        b_out.append(_msr_outcome(q, q in correct_in_b, sp20=0.8, ctx=900))
    return (_cmp_report(a_out, a_failures, "msr-a"),
            _cmp_report(b_out, [], "msr-b"))


def test_compare_reports_msr_verified():
    """The MSR numbers from the validity synthesis — the math is pinned so a
    future refactor cannot silently shift the decomposition."""
    a, b = _msr_reports()
    cmp = compare_reports(a, b)
    assert cmp["overall"]["shared_delta_pp"] == pytest.approx(0.83, abs=0.01)
    assert cmp["overall"]["headline_delta_pp"] == pytest.approx(2.07, abs=0.01)
    dec = cmp["overall"]["decomposition"]
    assert dec["shared_net_flips"] == 1 and dec["b_wins"] == 11
    assert dec["a_wins"] == 10
    assert dec["reliability_restored"]["count"] == 12
    assert dec["reliability_restored"]["correct"] == 8
    assert dec["reliability_restored"]["rate"] == pytest.approx(8 / 12, abs=0.001)
    assert dec["reliability_pp"] == pytest.approx(1.24, abs=0.05)
    assert dec["residual_pp"] == pytest.approx(0.0, abs=0.05)
    msr = cmp["per_category"]["Multi-Session Reasoning"]
    assert msr["mcnemar"]["p_value"] == pytest.approx(1.0, abs=1e-3)
    assert len(cmp["flip_lists"]["Multi-Session Reasoning"]) == 21


def _abs_outcome(qid, label):
    """An _abs qid with question_type "multi-session" (the MSR abstention
    variants) — must land in the Abstention category."""
    return {"question_id": qid, "question_type": "multi-session", "label": label,
            "session_recall@k": {"20": 0.9}, "context_tokens": 1000,
            "n_ingest_errors": 0, "context_point_count": 0}


def _abs_reports():
    """The VERIFIED v2 Abstention case (validity A7): A 71.4% n=28 -> B 83.3%
    n=30, shared 23/28 vs 20/28 (4W/1L) -> McNemar p=0.375 (NOT significant).
    gpt4_372c3eed_abs is a b-win, 6456829e_abs an a-win. Plus composition-only
    MSR qids on each side so the Multi-Session Reasoning category exists."""
    a_out, b_out = [], []
    # 19 concordant correct, 4 concordant wrong, 4 b-wins, 1 a-win (n=28)
    for i in range(19):
        a_out.append(_abs_outcome(f"abs_cc_{i:02d}_abs", True))
        b_out.append(_abs_outcome(f"abs_cc_{i:02d}_abs", True))
    for i in range(4):
        a_out.append(_abs_outcome(f"abs_cw_{i:02d}_abs", False))
        b_out.append(_abs_outcome(f"abs_cw_{i:02d}_abs", False))
    b_win_qids = [f"abs_bw_{i:02d}_abs" for i in range(3)] + ["gpt4_372c3eed_abs"]
    for q in b_win_qids:
        a_out.append(_abs_outcome(q, False))
        b_out.append(_abs_outcome(q, True))
    a_out.append(_abs_outcome("6456829e_abs", True))
    b_out.append(_abs_outcome("6456829e_abs", False))
    # B-only _abs qids (both correct) -> B n=30 with 25 correct.
    for q in ("abs_only_b_01_abs", "abs_only_b_02_abs"):
        b_out.append(_abs_outcome(q, True))
    # Composition-only MSR qids (ratios keep A/B accuracies at 71.4%/83.3%).
    for i in range(7):
        a_out.append(_msr_outcome(f"msr_only_a_{i:02d}", i < 5))
    for i in range(6):
        b_out.append(_msr_outcome(f"msr_only_b_{i:02d}", i < 5))
    return _cmp_report(a_out, [], "abs-a"), _cmp_report(b_out, [], "abs-b")


def test_compare_reports_abs_category_and_rule():
    """_abs qids carry question_type "multi-session" but must land in the
    "Abstention" category; the inclusion rule is stated in the header."""
    a, b = _abs_reports()
    cmp = compare_reports(a, b)
    assert cmp["overall"]["headline_delta_pp"] == pytest.approx(11.9, abs=0.05)
    assert cmp["overall"]["shared_delta_pp"] == pytest.approx(10.71, abs=0.01)
    ab = cmp["per_category"]["Abstention"]
    assert ab["mcnemar"]["p_value"] == pytest.approx(0.375, abs=1e-3)
    assert ab["mcnemar"]["significant_at_0_05"] is False
    assert "Abstention" in cmp["flip_lists"]
    flips = {f["question_id"]: f for f in cmp["flip_lists"]["Abstention"]}
    assert flips["gpt4_372c3eed_abs"]["direction"] == "b_win"
    assert flips["6456829e_abs"]["direction"] == "a_win"
    assert "gpt4_372c3eed_abs" not in cmp["flip_lists"]["Multi-Session Reasoning"]
    assert len(flips) == 5                                          # 4W/1L
    assert "_abs" in cmp["header"]["abs_inclusion_rule"]          # rule stated
    assert cmp["header"]["per_category_n"]["Abstention"] == \
        {"a": 28, "b": 30, "shared": 28}
    # _abs counted under the raw question_type too
    assert cmp["header"]["per_type_n"]["multi-session"]["a"] >= 28
    assert cmp["header"]["per_type_n"]["multi-session"]["b"] >= 28
    assert cmp["header"]["per_type_n"]["multi-session"]["shared"] == 28


def test_compare_reports_identical():
    r, _ = _msr_reports()
    cmp = compare_reports(r, r)
    assert cmp["overall"]["shared_delta_pp"] == 0.0
    assert cmp["overall"]["headline_delta_pp"] == 0.0
    assert all(not flips for flips in cmp["flip_lists"].values())
    assert all(v["mcnemar"]["p_value"] == 1.0
               for v in cmp["per_category"].values())


def test_compare_reports_stripped_outcomes_graceful():
    """Outcomes missing the aux columns (pre-M7 reports) -> honest None in
    the flip rows, no crash."""
    a = _cmp_report([
        {"question_id": "q1", "question_type": "single-session-user",
         "label": True},
        {"question_id": "q2", "question_type": "single-session-user",
         "label": False},
    ], [], "strip-a")
    b = _cmp_report([
        {"question_id": "q1", "question_type": "single-session-user",
         "label": False},
        {"question_id": "q2", "question_type": "single-session-user",
         "label": True},
    ], [], "strip-b")
    cmp = compare_reports(a, b)
    f = next(iter(cmp["flip_lists"].values()))[0]
    assert f["sr20_a"] is None and f["zero_point_a"] is None
    assert f["context_tokens_b"] is None and f["error_count_b"] is None


def test_compare_reports_malformed_shapes_never_crash():
    """#1747 (round-10 review): compare_reports must not crash on the
    malformed-but-publishable shapes build_report now tolerates — a non-str
    question_type (list — unhashable in the per_type set / category lookup),
    mixed-type question_ids (int 1 vs str "1" stay DISTINCT — the join uses
    the same collision-proof key discipline as the grading map), and failure
    entries without question_id (per-object unknown questions)."""
    from tools.longmem_eval.report import _qid_key
    assert _qid_key({"question_id": 1}) != _qid_key({"question_id": "1"})
    # non-str question_type outcome in BOTH reports → no crash, no merge
    a = _cmp_report([
        {"question_id": 1, "question_type": "multi-session",
         "label": True, "context_tokens": 100},
        {"question_id": "1", "question_type": ["a", "b"],
         "label": False, "context_tokens": 100},
    ], [], "mix-a")
    b = _cmp_report([
        {"question_id": 1, "question_type": "multi-session",
         "label": False, "context_tokens": 100},
        {"question_id": "1", "question_type": "multi-session",
         "label": True, "context_tokens": 100},
    ], [], "mix-b")
    cmp = compare_reports(a, b)
    # int 1 and str "1" are TWO distinct questions: qid 1 flips a→b
    # (True→False), qid "1" flips b→a (False→True) → 1 b-win, 1 a-win.
    ov = cmp["overall"]
    assert ov["shared_n"] == 2
    assert ov["decomposition"]["b_wins"] == 1
    assert ov["decomposition"]["a_wins"] == 1
    assert cmp["header"]["per_type_n"] != {}
    # failure entries without question_id → no KeyError (skipped from the
    # restored/lost sets; they can never join an outcome qid).
    a2 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}],
                     [{"error": "reader:retries_exhausted",
                       "failed_at_utc": "x"}], "noqid-a")
    b2 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}], [], "noqid-b")
    cmp2 = compare_reports(a2, b2)
    assert cmp2["overall"]["shared_n"] == 1
    assert cmp2["overall"]["decomposition"]["reliability_restored"]["count"] == 0
    # round-11: breaker_open drops and label-less outcomes (excluded from the
    # report's own aggregates) are SKIPPED from the comparison — never graded
    # as wrong, never crashing; the skip is surfaced in the header.
    bo = {"question_id": "dropped1", "question_type": "multi-session",
          "label": None, "breaker_open": True, "dropped_reason": "breaker_open"}
    nolab = {"question_id": "nolabel", "question_type": "multi-session"}
    a3 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}, bo, nolab], [], "skip-a")
    b3 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}], [], "skip-b")
    cmp3 = compare_reports(a3, b3)
    assert cmp3["header"]["skipped_excluded"] == {"a": 2, "b": 0}
    assert cmp3["overall"]["shared_n"] == 1      # q1 only — no crash, no wrong-grade
    # round-12: the runner's Layer-1 projection materializes a missing label
    # as `label: None` (key PRESENT) — that projected entry must be SKIPPED
    # too (never graded as an incorrect answer, never in skipped_excluded=0).
    proj_nolab = {"question_id": "proj", "question_type": "multi-session",
                  "label": None, "context_tokens": 100}
    a4 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}, proj_nolab], [], "proj-a")
    b4 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}], [], "proj-b")
    cmp4 = compare_reports(a4, b4)
    assert cmp4["header"]["skipped_excluded"] == {"a": 1, "b": 0}
    assert cmp4["overall"]["shared_n"] == 1
    # round-13: a tampered NON-BOOL label (0 / "" / "true" / 1) is excluded
    # from the report's aggregates (real-bool policy) — the comparison must
    # skip it too, never grade it as correct/wrong.
    badlab = {"question_id": "badlab", "question_type": "multi-session",
              "label": "true", "context_tokens": 100}
    a5 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}, badlab], [], "badlab-a")
    b5 = _cmp_report([{"question_id": "q1",
                       "question_type": "single-session-user",
                       "label": True}], [], "badlab-b")
    cmp5 = compare_reports(a5, b5)
    assert cmp5["header"]["skipped_excluded"] == {"a": 1, "b": 0}
    assert cmp5["overall"]["shared_n"] == 1


def test_compare_reports_comparability_warnings():
    a, b = _msr_reports()
    a["methodology"]["reader_model"] = "deepseek/deepseek-chat"
    b["methodology"]["reader_model"] = "deepseek-v4-flash"
    cmp = compare_reports(a, b)
    assert any("reader_model" in w for w in cmp["comparability"]["warnings"])
    assert cmp["comparability"]["reader_model"]["match"] is False
    assert any("answer-shape" in c or "judge" in c for c in cmp["caveats"])


# ── M8 (#1528): --compare CLI (no run environment needed) ────────────────

def _mini_compare_report(labels):
    outcomes = [{
        "question_id": f"q{i}",
        "question_type": "single-session-user",
        "question_date": "2024-01-15",
        "label": lab,
        "hypothesis": "h",
        "session_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "turn_recall@k": {"5": 1.0, "10": 1.0, "20": 1.0},
        "context_tokens": 100,
        "context_point_count": 3,
    } for i, lab in enumerate(labels)]
    return outcomes_to_report(
        outcomes,
        reader_model="reader-x",
        judge_model="judge-x",
        ks=(5, 10, 20),
        top_k=20,
        split="s",
        dataset_semantics_audit=_trusted_audit(),
    )


def test_cli_compare(tmp_path):
    """--compare A B loads both report JSONs and returns the compare dict;
    --compare-out persists it round-trippably. No dataset, no keys."""
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps(_mini_compare_report([True, True, True, False])))
    b.write_text(json.dumps(_mini_compare_report([True, True, False, True])))
    cmp = run_main(["--compare", str(a), str(b)])
    assert isinstance(cmp, dict)
    assert cmp["comparison_rule"]
    assert cmp["overall"]["shared_n"] == 4
    # 1 a-win + 1 b-win on the shared 4 -> net zero shared delta
    assert cmp["overall"]["shared_delta_pp"] == 0.0
    assert cmp["overall"]["decomposition"]["a_wins"] == 1
    assert cmp["overall"]["decomposition"]["b_wins"] == 1
    out = tmp_path / "cmp.json"
    cmp2 = run_main(["--compare", str(a), str(b), "--compare-out", str(out)])
    assert out.is_file()
    roundtrip = json.loads(out.read_text(encoding="utf-8"))
    assert roundtrip["overall"]["shared_delta_pp"] == \
        cmp2["overall"]["shared_delta_pp"]
    assert roundtrip["header"]["abs_inclusion_rule"] == \
        cmp2["header"]["abs_inclusion_rule"]


# ── #8486 F3 + F1: the harness a measurement lane could not run ────────────
#
# The lane that priced #8486 found three defects in this harness. Two blocked
# the measurement outright, one made a legitimate result unrecordable. F4
# (the retrieval-only status in w7_publish) is pinned in
# tests/test_w7_publish.py::test_retrieval_only_run_records_partial_not_failed;
# F3 and F1 are here because this file owns the run_main surface.
#
# ⚠️ The side effect these tests pin: with F3 fixed, a retrieval-only run's
# fingerprint records ``reader_model = "n/a (retrieval-only)"`` where a
# ``--mock`` retrieval-only run used to record ``"mock-reader"``. The
# fingerprint gate is exact, so a checkpoint written by the OLD code is
# REFUSED on resume (measured: CheckpointStaleError naming ['judge_model',
# 'reader_model'] → delete and re-run). Deliberate: the alternative is a
# fingerprint claiming a reader ran.

#: Every provider key the reader/judge builders accept. Cleared for the
#: keyless test — a leaked ambient key would make F3 pass for the wrong reason.
_PROVIDER_KEY_ENVS = ("OPENROUTER_API_KEY", "OPENAI_API_KEY",
                      "DEEPSEEK_API_KEY", "GEMINI_API_KEY")


def _clear_provider_keys(monkeypatch) -> None:
    for key in _PROVIDER_KEY_ENVS:
        monkeypatch.delenv(key, raising=False)


class _FakeEmbedder384:
    """Dense leg 'available' without sentence-transformers."""

    def encode(self, texts):
        return [[0.0] * 384 for _ in texts]


def test_retrieval_only_completes_with_no_provider_key(monkeypatch, tmp_path):
    """#8486 F3. RED before the fix: ``run_main`` built the reader (and judge)
    UNCONDITIONALLY, so this exact command raised

        RuntimeError: no LLM provider key configured for the LongMemEval
        reader

    before a single question was retrieved. A retrieval-only run makes no LLM
    call, so the official ``recall_all@5`` was priced at one paid call it does
    not make.

    GREEN: the retrieval metric is measured with EVERY provider key absent.
    """
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel

    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None:
                                     _FakeEmbedder384()))
    cp = tmp_path / "state.json"
    out = tmp_path / "report.json"
    report = run_mod.run_main([
        "--data", str(MINI), "--limit", "2", "--split", "s",
        "--retrieval-only", "--checkpoint", str(cp), "--output", str(out)])

    methodology = report["methodology"]
    # the run recorded that no reader existed, rather than a fabricated one
    assert methodology["reader_model"] == "n/a (retrieval-only)"
    assert methodology["judge_model"] == "n/a (retrieval-only)"
    assert report["accuracy"] is None
    # a real retrieval measurement happened (not an empty/failed artifact)
    assert report["retrieval"]["session_recall@k"]["5"] is not None
    assert report["n_failed"] == 0
    assert out.is_file()
    # the pre-flight gate has nothing to gate — and says so, rather than
    # failing on a judge key the run never uses
    assert report["preflight"]["status"] == "skipped"
    assert report["preflight"]["retrieval_only"] is True
    # the disclosed fingerprint side effect (see the block comment above)
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert saved["fingerprint"]["reader_model"] == "n/a (retrieval-only)"


class _SpendingReader:
    """A reader that reports its own tokens like a real adapter's sink.

    No key, no network, no ``complete()`` — so it is NOT a declared lane; its
    spend appears at runtime exactly like a failover lane nobody priced. The
    numbers are the measured 2026-10-25 pilot's per-question reader burn
    (~8.7k prompt tokens/question, scaled up 46x so a few-cent ceiling trips).
    """

    model_id = "deepseek-flash"
    model_spec = "deepseek:deepseek-flash"
    provider = "deepseek"
    pinned = None

    def answer(self, *, context_hits, question, question_date=None,
               question_type=None):
        lme_usage.get_collector().record(
            stage="reader", provider="deepseek", model_id="deepseek-flash",
            usage={"prompt_tokens": 400_000, "completion_tokens": 2_000},
            usage_present=True)
        return "the answer"


def test_hard_stop_reads_actual_spend_not_the_meter():
    """#8486 F1. The ceiling must NOT trust ``usage.cost.usd``: on the
    2026-10-25 pilot that meter read **$0.008456** for a **$0.0620** run
    (87% blind) because ``deepseek-flash`` had no ``PRICING_MAP`` entry. The
    reader lane's measured tokens must now price to the measured spend."""
    spend_guard.reset()
    lme_usage.get_collector().reset()
    lme_usage.get_collector().record(
        stage="reader", provider="deepseek", model_id="deepseek-flash",
        usage={"prompt_tokens": 437_253, "completion_tokens": 2_330,
               "prompt_cache_hit_tokens": 60_928},
        usage_present=True)
    usd, priced, _ = spend_guard.spend()
    assert priced is True
    # 376,325 miss * 0.14/1M + 60,928 hit * 0.0028/1M + 2,330 * 0.28/1M
    # (the pricing reader rounds to 6 dp)
    assert usd == pytest.approx(0.0535085, abs=1e-6)
    spend_guard.reset()


def _overhead_lane(qid: str) -> dict:
    """One failed/aborted question's rows, in the checkpoint's
    ``usage_overhead`` per-qid shape (``overhead_payload``)."""
    return {qid: {"reader": {"deepseek": {"deepseek-flash": {
        "prompt_tokens": 437_253, "completion_tokens": 2_330,
        "prompt_cache_hit_tokens": 60_928,
        "prompt_cache_miss_tokens": 376_325,
        "total_tokens": 439_583, "calls": 1, "usage_present": True}}}}}


def test_seed_payload_sums_every_qid_on_the_same_lane():
    """#8486 F1 (review finding 1). Every failed or aborted question's rows go
    to the SAME ``(stage, provider, model)`` lane, so the resume seed must SUM
    across qids.

    RED before the fix: ``seed_payload`` ASSIGNED into the merged envelope
    (``[model] = bucket``), so a two-qid payload kept only the last qid's
    bucket. The resumed ceiling then started below the money the abandoned
    process had already spent, and the run could overspend the pre-registered
    ceiling by exactly that shortfall — the ceiling reset that the resume
    accounting exists to prevent."""
    spend_guard.reset()
    try:
        spend_guard.seed_payload(_overhead_lane("q1"))
        one_qid, priced, _ = spend_guard.spend()
        assert priced is True
        assert one_qid > 0

        spend_guard.reset()
        two = _overhead_lane("q1")
        two.update(_overhead_lane("q2"))
        spend_guard.seed_payload(two)
        two_qids, priced, _ = spend_guard.spend()
        assert priced is True

        # two questions on one lane cost twice one question — the assertion
        # that fails when the seed keeps only the last bucket. Tolerance covers
        # the pricing reader's 6-dp rounding (0.0535085 × 2 → 0.107017).
        assert two_qids == pytest.approx(one_qid * 2, abs=1e-5)
    finally:
        spend_guard.reset()


def test_resume_seed_counts_calls_once():
    """#8486 F1 (review round 2, P2). A seeded envelope's ``calls`` must be
    counted ONCE, and ``status()["calls"]`` must be a real paid-call count.

    RED before the fix: ``seed`` passed ``calls`` inside ``tokens`` while
    ``observe`` ALSO did ``calls += 1``, so a lane bucket over-reported by one
    per envelope; and ``_calls`` advanced once per ENVELOPE rather than by the
    envelope's own count. README advertises ``calls`` as a recorded field, so a
    reader reconciling ``spend_usd`` against it got a number wrong in both
    directions. It cannot move money — the ceiling prices tokens, never calls.
    """
    spend_guard.reset()
    try:
        payload = _overhead_lane("q1")
        payload.update(_overhead_lane("q2"))
        spend_guard.seed_payload(payload)   # two qids, one paid call each
        assert spend_guard.status()["calls"] == 2
        _, _, breakdown = spend_guard.spend()
        assert breakdown["lanes"][0]["calls"] == 2
    finally:
        spend_guard.reset()


def test_hard_stop_exit_code_is_distinct_from_the_dense_leg():
    """#8486 F1 (review round 3, finding 1). ``HARD_STOP_EXIT``'s own comment
    claims it is distinct from the dense-leg code "so a wrapper can tell
    'stopped on purpose' from 'the host is broken'" — and both were 4, which is
    the ``retrieve.MODEL_ENCODE_FAILED_EXIT`` the README documents as
    "MODEL_ENCODE_FAILED (exit 4)".

    The two remedies are OPPOSITE: a spend stop means "raise the ceiling and
    re-run the SAME command to resume", a dense-leg encode failure means "this
    host/artifact is not a resume point". A wrapper keyed on ``== 4`` would act
    on a resumable spend stop as though the host were broken."""
    import tools.longmem_eval.run as run_mod
    from tools.longmem_eval import retrieve

    assert run_mod.HARD_STOP_EXIT != retrieve.MODEL_ENCODE_FAILED_EXIT


def test_resume_seeds_the_ceiling_from_a_replica_only_checkpoint():
    """#8486 F1 (review round 3, finding 2). The A4 replicas exist for exactly
    the window where the checkpoint's ``usage_overhead`` is SHORT: the failure
    entry's flocked upsert landed but the trailing checkpoint save did not
    (kill -9 / OOM / hard timeout).

    RED before the fix: ``_fold_checkpoint_usage`` folded those replicas into
    the COLLECTOR only and seeded the ceiling from ``usage_overhead`` alone, so
    the resumed run started below money it had already paid and could exceed
    the pre-registered ceiling by that shortfall — while the report's own cost
    section (collector view) showed the higher figure."""
    import tools.longmem_eval.run as run_mod

    spend_guard.reset()
    lme_usage.get_collector().reset()
    try:
        spend_guard.arm(10.0)
        replica = {"by_stage": {"reader": {"deepseek": {
            "deepseek-flash": {"prompt_tokens": 400_000,
                               "completion_tokens": 2_000,
                               "calls": 1, "usage_present": True}}}}}
        # no ``usage_overhead`` in the checkpoint at all — replica only
        run_mod._fold_checkpoint_usage(
            {}, {}, [{"question_id": "q1", "usage": replica}])
        usd, priced, _ = spend_guard.spend()
        assert priced is True
        assert usd > 0, "the ceiling ignored spend that exists only on a replica"
    finally:
        spend_guard.reset()
        lme_usage.get_collector().reset()


def test_unpriced_lane_refuses_under_a_ceiling_never_meters_zero():
    """#8486 F1, the residual: a model with no ``PRICING_MAP`` entry is
    UNKNOWN spend, not free. Under an armed ceiling it must refuse.

    RED before the fix: nothing refused — the lane priced at $0.0 and the
    run's ``cost.usd`` simply under-reported."""
    spend_guard.reset()
    try:
        with pytest.raises(spend_guard.UnpricedModelRefused):
            spend_guard.arm(10.0, declared_lanes=[
                ("reader", "deepseek", "a-model-nobody-priced")])
        assert spend_guard.ceiling_usd() is None    # refused, not half-armed

        # an unpriced lane that appears MID-RUN (failover) is refused too
        spend_guard.arm(10.0)
        lme_usage.get_collector().reset()
        lme_usage.get_collector().record(
            stage="reader", provider="deepseek",
            model_id="a-model-nobody-priced",
            usage={"prompt_tokens": 10, "completion_tokens": 1},
            usage_present=True)
        with pytest.raises(spend_guard.HardStopExceeded) as ei:
            spend_guard.check("reader for q1")
        assert ei.value.reason == "unpriced_spend"

        # a lane that returns no usage block is unknown spend as well
        spend_guard.reset()
        spend_guard.arm(10.0)
        lme_usage.get_collector().reset()
        lme_usage.get_collector().record(
            stage="judge", provider="deepseek", model_id="deepseek-flash",
            usage=None, usage_present=False)
        with pytest.raises(spend_guard.HardStopExceeded) as ei:
            spend_guard.check("judge for q1")
        assert ei.value.reason == "unpriced_spend"
    finally:
        spend_guard.reset()
        lme_usage.get_collector().reset()


def test_hard_stop_aborts_before_the_call_and_leaves_a_resumable_artifact(
        monkeypatch, tmp_path):
    """#8486 F1, behaviour. A ceiling of $0.06 over a reader that burns ~$0.057
    per question lets question 1 complete and then aborts BEFORE the next call
    (the guard refuses the call that would follow a crossed ceiling — it
    cannot un-spend the one that crossed it). The artifact: question 1 on the
    checkpoint + a ``spend_hard_stop`` marker, no report, and a RESUME on the
    same checkpoint once the ceiling is raised.

    RED before the fix: ``--hard-stop-usd`` did not exist; the run spent the
    whole question set (and had no ceiling at all, in any mode)."""
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel

    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None:
                                     _FakeEmbedder384()))
    monkeypatch.setattr(run_mod, "build_reader",
                        lambda *a, **kw: _SpendingReader())
    monkeypatch.setattr(run_mod, "build_judge", lambda *a, **kw: MockJudge())
    cp = tmp_path / "state.json"
    out = tmp_path / "report.json"
    argv = ["--data", str(MINI), "--limit", "2", "--split", "s",
            "--skip-preflight", "--checkpoint", str(cp), "--output", str(out)]

    with pytest.raises(SystemExit) as ei:
        run_mod.run_main([*argv, "--hard-stop-usd", "0.06"])
    assert ei.value.code == run_mod.HARD_STOP_EXIT
    assert not out.exists()             # a partial run is not a report

    saved = json.loads(cp.read_text(encoding="utf-8"))
    marker = saved["spend_hard_stop"]
    assert marker["reason"] == "ceiling_reached"
    assert marker["ceiling_usd"] == 0.06
    assert marker["spend_usd"] >= 0.06
    assert marker["map_version"]               # priced, not an unpriced stop
    # the completed question survives — that is what makes it resumable
    assert [o["question_id"] for o in saved["outcomes"]] == ["mini_ie_user_001"]

    # RESUME: a higher ceiling on the SAME checkpoint (the ceiling is
    # deliberately NOT fingerprinted — raising it is the recovery path). The
    # reported spend includes what the abandoned process already paid, and
    # nothing below $0.10 could: question 1 alone is $0.0566.
    out2 = tmp_path / "report2.json"
    argv2 = ["--data", str(MINI), "--limit", "2", "--split", "s",
             "--skip-preflight", "--checkpoint", str(cp),
             "--output", str(out2)]
    report = run_mod.run_main([*argv2, "--hard-stop-usd", "5"])
    assert report["n_failed"] == 0
    assert len(report["outcomes"]) == 2
    # the report records what was ACTUALLY enforced, and the spend it saw
    assert report["hard_stop"]["armed"] is True
    assert report["hard_stop"]["ceiling_usd"] == 5.0
    assert report["hard_stop"]["spend_usd"] > 0.10
    assert "spend_hard_stop" not in json.loads(cp.read_text(encoding="utf-8"))


def test_hard_stop_abort_keeps_the_in_flight_questions_spend(
        monkeypatch, tmp_path):
    """#8486 F1 (review finding 2). The guard is a PRE-call check, so the
    ordinary crossing sequence is "the reader returns and its rows are
    recorded, THEN the judge's pre-call check trips". That question never
    completes, so its burn reaches no outcome — and the abort handler re-raises
    past the ``sweep_to_overhead()``/``drain_overhead()`` pair at the end of
    ``run_evaluation``.

    RED before the fix: the crossing question's rows stayed in the collector's
    per-qid ``_rows`` and died with the process, so the resume seeded a ceiling
    that under-counted the single largest item — on the pre-registered $10
    ceiling over a ~40 h 500-Q run, repeated on every resume."""
    import tools.longmem_eval.run as run_mod
    from tortoise.embeddings import EmbeddingModel

    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None:
                                     _FakeEmbedder384()))
    monkeypatch.setattr(run_mod, "build_reader",
                        lambda *a, **kw: _SpendingReader())
    monkeypatch.setattr(run_mod, "build_judge", lambda *a, **kw: MockJudge())
    cp = tmp_path / "state.json"
    out = tmp_path / "report.json"

    with pytest.raises(SystemExit) as ei:
        run_mod.run_main(["--data", str(MINI), "--limit", "2", "--split", "s",
                          "--skip-preflight", "--checkpoint", str(cp),
                          "--output", str(out), "--hard-stop-usd", "0.06"])
    assert ei.value.code == run_mod.HARD_STOP_EXIT

    saved = json.loads(cp.read_text(encoding="utf-8"))
    # question 1 completed and its spend lives on its outcome ...
    assert [o["question_id"] for o in saved["outcomes"]] == ["mini_ie_user_001"]
    # ... while the crossing question did NOT complete, so the reader burn it
    # already paid must ride ``usage_overhead`` or it is lost outright.
    payload = saved.get("usage_overhead") or {}
    assert "mini_msr_002" in payload, sorted(payload)
    bucket = payload["mini_msr_002"]["reader"]["deepseek"][
        "deepseek-flash"]
    # the exact burn _SpendingReader recorded before the judge check tripped
    assert bucket["prompt_tokens"] == 400_000
    assert bucket["completion_tokens"] == 2_000

    # and it is genuinely ADDITIVE on resume: the resumed total is the
    # abandoned process's spend (question 1's outcome + the swept crossing
    # rows) PLUS question 2's re-run, so it must exceed the abort marker's own
    # spend by another question's burn (~$0.057 measured). Pre-fix the swept
    # rows were missing, leaving the resumed total level with the marker.
    abort_spend = saved["spend_hard_stop"]["spend_usd"]
    out2 = tmp_path / "report2.json"
    report = run_mod.run_main(["--data", str(MINI), "--limit", "2",
                               "--split", "s", "--skip-preflight",
                               "--checkpoint", str(cp), "--output", str(out2),
                               "--hard-stop-usd", "5"])
    assert report["hard_stop"]["spend_usd"] > abort_spend + 0.03
