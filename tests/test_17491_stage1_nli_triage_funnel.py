"""#17491 — cost-bounded Stage-1 NLI disagreement triage funnel (AD-2).

Product contract under test:
* a calibrated cheap Stage-1 gate auto-passes high-confidence non-writes with
  zero frontier LLM calls;
* confident mutating proposals route straight to batched Stage-2 confirmation
  (never Stage-1 LLM ask, never unconfirmed write);
* the uncertain band goes to the batched Stage-2 escalation path (#16069);
* an absent optional ONNX runtime/model artifact degrades gracefully to the
  deterministic calibrated classifier with a disclosed reason;
* every paid Stage-1 / Stage-2 call, token and USD is attributed in the
  dispatch receipt and in ``stats["llm"]``;
* deterministic guards (identity, arithmetic constraints) run before the gate
  and are never bypassed.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

import pytest

from tortoise import connection_dispatch as cd
from tortoise import llm_choice
from tortoise.connection_dispatch import (
    NLI_CONSTRAINT,
    NLI_CONTRADICTION,
    NLI_ENTAILMENT,
    NLI_NEUTRAL,
    dispatch_connections,
    triage_pairs,
)
from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend
from tortoise.stage1_nli_gate import (
    DEFAULT_STAGE1_BANDS,
    SeamNliScorer,
    Stage1BackendUnavailable,
    Stage1Bands,
    Stage1Input,
    Stage1NliGate,
    bands_from_env,
    build_stage1_gate,
)

LABELS = ("contradiction", "replacement", "entailment", "neutral")


# ── fixtures ───────────────────────────────────────────────────────────────

def _sheet_ids(system: str, user: str) -> list[str]:
    return sorted(set(re.findall(r"\[P(\d+)\]", user)), key=int)


def _pairs_in_prompt(user: str) -> list[tuple[str, str]]:
    """Extract ``(A, B)`` statement pairs from a batched prompt."""
    out: list[tuple[str, str]] = []
    for block in re.split(r"\[P\d+\]", user)[1:]:
        a = re.search(r"^\s*A:\s*(.+)$", block, re.M)
        b = re.search(r"^\s*B:\s*(.+)$", block, re.M)
        if a and b:
            out.append((a.group(1).strip(), b.group(1).strip()))
    return out


class _ScriptedBatchModel:
    """A chat model that answers batched Stage-1 and Stage-2 prompts from a
    statement-pair → label lookup, with realistic per-call token accounting."""

    model = "deepseek-v4-flash"
    last_cost_usd = None
    last_route = "deepseek"
    last_prompt_tokens = 0
    last_completion_tokens = 0
    last_cache_hit_tokens = 0

    def __init__(self, labels: dict[tuple[str, str], str] | None = None):
        self.labels = labels or {}
        self.calls: list[dict] = []
        self.batch_calls = 0

    def _label_for(self, a: str, b: str) -> str:
        return (self.labels.get((a, b))
                or self.labels.get((b, a))
                or "neutral")

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        is_batch = "BATCH" in system
        is_confirm = ("checking proposed graph writes" in system
                      or "Proposed label:" in user
                      or "Confirm or correct" in user)
        pair_count = len(_sheet_ids(system, user)) if is_batch else 1
        self.calls.append({"system": system, "user": user,
                           "max_tokens": max_tokens, "batch": is_batch})
        # Approximation of the real prompts' token footprint, so roll-up and
        # COGS projections price a realistic call rather than a toy one.
        self.last_prompt_tokens = 320 + pair_count * 160
        self.last_completion_tokens = (40 + pair_count * 14
                                        if is_batch else 12)
        self.last_cache_hit_tokens = 0
        if is_batch:
            self.batch_calls += 1
            ids = _sheet_ids(system, user)
            pairs = _pairs_in_prompt(user)
            entries = []
            for pos, pid in enumerate(ids):
                a, b = pairs[pos] if pos < len(pairs) else ("", "")
                label = self._label_for(a, b)
                newer = "B" if label == "replacement" else "NONE"
                kind = "explicit_reversal" if label == "replacement" else "none"
                entries.append(
                    f'{{"id": "P{pid}", "label": "{label}", '
                    f'"newer": "{newer}", "kind": "{kind}"}}')
            return '{"results": [' + ", ".join(entries) + "]}"
        pairs = _pairs_in_prompt(user)
        a, b = pairs[0] if pairs else ("", "")
        if not a:
            am = re.search(r"^\s*A:\s*(.+)$", user, re.M)
            bm = re.search(r"^\s*B:\s*(.+)$", user, re.M)
            if am and bm:
                a, b = am.group(1).strip(), bm.group(1).strip()
        label = self._label_for(a, b)
        if is_confirm:
            newer = "B" if label == "replacement" else "NONE"
            kind = ("explicit_reversal" if label == "replacement"
                    else "none")
            return ("REASON: independent verification.\n"
                    f"NEWER: {newer}\nKIND: {kind}\nLABEL: {label}")
        return label


def _nand_batch(pairs: Sequence[tuple[str, str]],
                *, source_ref: str = "doc-a",
                entity: str = "metric") -> dict:
    points: list[dict] = []
    for a, b in pairs:
        points.append({"content": a, "about_entities": [entity],
                       "source_ref": source_ref})
        points.append({"content": b, "about_entities": [entity],
                       "source_ref": source_ref})
    return {"points": points, "events": [],
            "entities": [{"name": entity, "kind": ""}],
            "operators": [], "relations": []}


def _scope(a: str, b: str, *, source_a: str = "doc-a",
           source_b: str = "doc-a", label: str = "neutral",
           idx: int = 0):
    """A production-shaped one-pair scope (for the large benchmark fixture).

    ``idx`` gives each scope its own section so batched pair ids stay unique —
    the production generator's assertions carry unique item indices, and two
    scopes sharing ``points:0-points:1`` would collide in the batch map.
    """
    tokens_a = frozenset(cd._content_tokens(a))
    tokens_b = frozenset(cd._content_tokens(b))
    common = tokens_a & tokens_b
    return {
        "subject": ["metric"],
        "assertions": [
            {"index": 0, "section": f"case-{idx}", "content": a,
             "tokens": tokens_a,
             "token_seq": tuple(cd._content_tokens(a)),
             "names": frozenset({"metric"}), "source_ref": source_a,
             "answer": frozenset(tokens_a - common - cd.ANSWER_FILLER)},
            {"index": 1, "section": f"case-{idx}", "content": b,
             "tokens": tokens_b,
             "token_seq": tuple(cd._content_tokens(b)),
             "names": frozenset({"metric"}), "source_ref": source_b,
             "answer": frozenset(tokens_b - common - cd.ANSWER_FILLER)},
        ],
        "_label": label,
    }


def _capture(monkeypatch, *, env_stage1: str | None = None):
    """Run the SDK capture path with the mock extractor (same shape as
    tests/test_15629_eval_mechanism_param.py)."""
    import json as _json

    import tortoise.sdk as sdk_mod
    from tortoise.sdk import TortoiseSDK

    embed = {
        "entities": [{"name": "Tortoise", "kind": "product-strategy:product"}],
        "events": [],
        "points": [{"content": "Tortoise ships memory re-injection.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise"],
                    "quote": "Tortoise ships memory re-injection."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }

    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Tortoise ships memory re-injection."
            if "ENTITY RESOLUTION" in system:
                tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                         if ln.strip().startswith("- ")]
                return _json.dumps({"resolutions": [],
                                    "new": [n for n in names if n and n != "(none)"]})
            return _json.dumps(embed)

    if env_stage1 is None:
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_STAGE1", raising=False)
    else:
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1", env_stage1)
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
        sdk = TortoiseSDK(db_path=str(Path(tmp) / "t.db"))
        return sdk._capture_session(
            [{"role": "user", "content": "Tortoise ships memory re-injection."}])


# ── bands & backend fallback ──────────────────────────────────────────────

class TestStage1BandsAndFallback:
    def test_bands_validate_and_garbage_env_keeps_defaults(self, monkeypatch):
        with pytest.raises(ValueError):
            Stage1Bands(auto_pass_min=0.0)
        with pytest.raises(ValueError):
            Stage1Bands(min_margin=1.0)
        with pytest.raises(ValueError):
            Stage1Bands(propose_min=-0.1)
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1_AUTO_PASS_MIN", "nonsense")
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1_MARGIN", "5")
        assert bands_from_env() == DEFAULT_STAGE1_BANDS

    def test_missing_optional_onnx_artifact_falls_back_and_discloses(
            self, monkeypatch, tmp_path):
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1_ONNX_PATH",
                           str(tmp_path / "missing-model"))
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_STAGE1_BACKEND", raising=False)
        gate = build_stage1_gate()
        assert gate.backend == "deterministic"
        assert gate.degraded is True
        assert "unavailable" in (gate.degraded_reason or "").lower()

        inp = Stage1Input(
            item_id="p1",
            text=("A: Customers churn because onboarding is slow.\n"
                  "B: The reason customers churn is onboarding is slow."),
            offered=LABELS,
            a_text="Customers churn because onboarding is slow.",
            b_text="The reason customers churn is onboarding is slow.",
            a_tokens=frozenset({"customers", "churn", "onboarding", "slow"}),
            b_tokens=frozenset({"customers", "churn", "onboarding", "slow"}),
            cosine=1.0)
        dec = gate.decide(inp)
        assert dec.route == "auto_pass"
        assert dec.label == "entailment"
        assert dec.backend == "deterministic"
        assert dec.degraded is True

    def test_explicit_deterministic_backend_is_not_degraded(self):
        gate = build_stage1_gate(backend="deterministic")
        assert gate.backend == "deterministic"
        assert gate.degraded is False

    def test_broken_scorer_falls_back_never_raises(self):
        def boom(_inputs):
            raise RuntimeError("onnx session exploded")

        gate = Stage1NliGate(scorer=boom, backend="onnx")
        inp = Stage1Input(
            item_id="p1", text="A: x\nB: y", offered=LABELS,
            a_text="The launch date is March.", b_text="The launch date is April.",
            cosine=0.8)
        decisions, stats = gate.decide_many([inp])
        assert decisions[0].route == "escalate"
        assert decisions[0].degraded is True
        assert "onnx session exploded" in (decisions[0].degraded_reason or "")
        assert stats["degraded"] is True

    def test_local_scorer_missing_module_or_artifact_raises_backend_unavailable(
            self, monkeypatch, tmp_path):
        from tortoise.stage1_nli_gate import LocalNliScorer

        monkeypatch.delenv("TORTOISE_S3_DISPATCH_STAGE1_MODEL", raising=False)
        with pytest.raises(Stage1BackendUnavailable):
            LocalNliScorer(onnx_path=str(tmp_path / "nope"))


# ── calibrated band routing ───────────────────────────────────────────────

class TestStage1CalibratedRouting:
    def _probs_gate(self, mapping):
        """Build a gate whose injected scorer returns fixed probabilities."""
        def scorer(inputs):
            return ({i.item_id: dict(mapping[i.item_id]) for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})
        return Stage1NliGate(scorer=scorer, backend="onnx")

    def test_scorer_high_confidence_non_write_auto_passes(self):
        gate = self._probs_gate({"p1": {
            "neutral": 0.95, "entailment": 0.03, "contradiction": 0.01,
            "replacement": 0.01}})
        dec = gate.decide(Stage1Input(
            item_id="p1", text="", offered=LABELS))
        assert dec.route == "auto_pass"
        assert dec.label == "neutral"
        assert dec.confidence == pytest.approx(0.95)

    def test_scorer_high_confidence_mutating_label_proposes_for_stage2(self):
        gate = self._probs_gate({"p1": {
            "contradiction": 0.93, "replacement": 0.02, "entailment": 0.03,
            "neutral": 0.02}})
        dec = gate.decide(Stage1Input(item_id="p1", text="", offered=LABELS))
        assert dec.route == "propose"
        assert dec.label == "contradiction"

    def test_uncertain_band_escalates(self):
        gate = self._probs_gate({"p1": {
            "contradiction": 0.55, "neutral": 0.30, "entailment": 0.10,
            "replacement": 0.05}})
        dec = gate.decide(Stage1Input(item_id="p1", text="", offered=LABELS))
        assert dec.route == "escalate"

    def test_narrow_margin_escalates_even_above_threshold(self):
        # Use caller-owned bands where the threshold alone WOULD pass (0.55 >
        # 0.50) but the margin (0.10 < 0.20) forces escalation. On the default
        # bands, top_p >= 0.86 implies margin >= 0.72, so this guard is only
        # observable with custom bands.
        def scorer(inputs):
            return ({i.item_id: {"neutral": 0.55, "entailment": 0.45,
                                 "contradiction": 0.0, "replacement": 0.0}
                     for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})

        gate = Stage1NliGate(
            scorer=scorer, backend="onnx",
            bands=Stage1Bands(auto_pass_min=0.50, propose_min=0.50,
                              min_margin=0.20))
        dec = gate.decide(Stage1Input(item_id="p1", text="", offered=LABELS))
        assert dec.route == "escalate"
        assert dec.label is None

    def test_deterministic_fallback_never_proposes_and_escalates_conflicts(self):
        gate = build_stage1_gate(backend="deterministic")
        cases = [
            ("The policy is monthly.", "The policy is not monthly."),
            ("The retry policy retries 5xx.", "The retry policy no longer retries 5xx."),
            ("The office is in Lisbon.", "The office is in Porto."),
            ("Acme requires a private deployment in their own region.",
             "The launch path was believed to be a standard rollout."),
            ("Build A: ✓; Build B: ✗", "Build A: ✗; Build B: ✓"),
            ("Rain causes flooding.", "Rain is flooding."),
        ]
        for idx, (a, b) in enumerate(cases):
            dec = gate.decide(Stage1Input(
                item_id=f"p{idx}", text=f"A: {a}\nB: {b}", offered=LABELS,
                a_text=a, b_text=b, cosine=0.8))
            assert dec.route == "escalate", (a, b, dec)
            assert dec.label is None

    def test_deterministic_fallback_auto_passes_near_restatement(self):
        gate = build_stage1_gate(backend="deterministic")
        dec = gate.decide(Stage1Input(
            item_id="p1", text="", offered=LABELS,
            a_text="Customers churn because onboarding is slow.",
            b_text="The reason customers churn is onboarding is slow.",
            cosine=0.95))
        assert dec.route == "auto_pass"
        assert dec.label == "entailment"

    def test_deterministic_fallback_escalates_symbol_opposition(self):
        gate = build_stage1_gate(backend="deterministic")
        dec = gate.decide(Stage1Input(
            item_id="p1", text="", offered=LABELS,
            a_text="The build is ✓.", b_text="The build is ✗.", cosine=0.99))
        assert dec.route == "escalate"
        assert dec.label is None

    def test_deterministic_fallback_escalates_swapped_comparison(self):
        gate = build_stage1_gate(backend="deterministic")
        for a, b in (
            ("Vendor A is cheaper than vendor B.",
             "Vendor B is cheaper than vendor A."),
            ("Red is nicer than blue.", "Blue is nicer than red."),
            ("This approach is faster than that approach.",
             "That approach is faster than this approach."),
            ("We could go with vendor A.", "We could go with vendor B."),
            ("The limit is 15.", "The limit is -15."),
            ("The limit is 15%.", "The limit is -15%."),
            ("The limit is $5.", "The limit is -$5."),
        ):
            dec = gate.decide(Stage1Input(
                item_id="p1", text="", offered=LABELS,
                a_text=a, b_text=b, cosine=0.99))
            assert dec.route == "escalate", (a, b, dec)
            assert dec.label is None

    def test_deterministic_fallback_escalates_signed_limit_at_dispatch_seam(self):
        batch = _nand_batch([("The limit is 15.", "The limit is -15.")])
        out = dispatch_connections(
            batch, stage1=build_stage1_gate(backend="deterministic"))
        verdict = out["nand"][0]
        assert verdict["verdict"] != NLI_ENTAILMENT
        assert verdict["rung"] != "stage1"
        assert out["operators"] == []

    def test_onnx_backend_handles_numpy_shaped_logits(self):
        from tortoise.stage1_nli_gate import LocalNliScorer

        class _Array:
            def __init__(self, data):
                self._data = data

            def tolist(self):
                return self._data

        class _Tokenized:
            def __init__(self):
                self.ids = [1, 2]
                self.attention_mask = [1, 1]
                self.type_ids = [0, 0]

        class _Tokenizer:
            def encode(self, a, b):
                return _Tokenized()

        class _Input:
            name = "input_ids"

        class _Session:
            def get_inputs(self):
                return [_Input()]

            def run(self, _outputs, _feed):
                return [_Array([[0.1, 0.2, 0.7]])]

        scorer = object.__new__(LocalNliScorer)
        scorer._kind = "onnx"
        scorer._labels = {0: "contradiction", 1: "entailment", 2: "neutral"}
        scorer._tokenizer = _Tokenizer()
        scorer._session = _Session()
        scorer.model = "fake-onnx"
        inp = Stage1Input(item_id="p1", text="A: x\nB: y", offered=LABELS,
                          a_text="x", b_text="y")
        probs, stats_out = scorer.score([inp])
        assert stats_out["backend"] == "onnx"
        assert probs["p1"]["neutral"] == pytest.approx(0.46396, abs=0.01)
        assert sum(probs["p1"].values()) == pytest.approx(1.0)

    def test_backend_label_map_must_be_complete_three_class(self, tmp_path):
        from tortoise.stage1_nli_gate import (
            LocalNliScorer,
            _cross_encoder_label_map,
            _model_label_map,
            _onnx_label_map,
        )

        assert _model_label_map(
            {0: "entailment", 1: "neutral", 2: "contradiction"}
        ) == {0: "entailment", 1: "neutral", 2: "contradiction"}
        assert _model_label_map({0: "entailment", 1: "not_entailment"}) is None
        assert _model_label_map({0: "entailment", 1: "entailment"}) is None
        assert _model_label_map({0: "contradiction", 1: "entailment"}) is None
        assert _model_label_map(
            {0: "positive", 1: "neutral", 2: "entailment"}
        ) is None
        assert _model_label_map(
            {0: "contradiction", 1: "entailment", 3: "neutral"}
        ) is None

        class _Cfg:
            def __init__(self):
                self.id2label = {
                    0: "neutral", 1: "contradiction", 2: "entailment"
                }

        class _Model:
            def __init__(self):
                self.config = _Cfg()

        class _CE:
            def __init__(self):
                self.model = _Model()

        assert _cross_encoder_label_map(_CE()) == {
            0: "neutral", 1: "contradiction", 2: "entailment"
        }
        assert _cross_encoder_label_map(object()) is None

        assert _onnx_label_map([tmp_path / "config.json"]) is None
        no_labels = tmp_path / "no_labels.json"
        no_labels.write_text('{"num_labels": 3}', encoding="utf-8")
        assert _onnx_label_map([no_labels]) is None
        bad_json = tmp_path / "bad.json"
        bad_json.write_text("not json", encoding="utf-8")
        assert _onnx_label_map([bad_json]) is None
        onnx_cfg = tmp_path / "onnx" / "config.json"
        onnx_cfg.parent.mkdir()
        onnx_cfg.write_text(
            '{"id2label": {"0": "neutral", "1": "contradiction", '
            '"2": "entailment"}}', encoding="utf-8")
        assert _onnx_label_map([onnx_cfg]) == {
            0: "neutral", 1: "contradiction", 2: "entailment"
        }

        class _Tokenized:
            def __init__(self):
                self.ids = [1]
                self.attention_mask = [1]
                self.type_ids = [0]

        class _Tokenizer:
            def encode(self, a, b):
                return _Tokenized()

        class _Input:
            name = "input_ids"

        class _Session:
            def get_inputs(self):
                return [_Input()]

            def run(self, _outputs, _feed):
                return [[[0.1, 0.9]]]

        scorer = object.__new__(LocalNliScorer)
        scorer._kind = "onnx"
        scorer._labels = {0: "contradiction", 1: "entailment", 2: "neutral"}
        scorer._tokenizer = _Tokenizer()
        scorer._session = _Session()
        scorer.model = "fake-onnx"
        inp = Stage1Input(item_id="p1", text="A: x\nB: y", offered=LABELS,
                          a_text="x", b_text="y")
        with pytest.raises(Stage1BackendUnavailable):
            scorer.score([inp])

    def test_partial_model_scores_preserve_other_items_model_state(self):
        def scorer(inputs):
            # Score only p1; p2 (placed FIRST) falls back deterministically, so a
            # shared-state mutation would degrade p1 when it is decided second.
            target = next(i for i in inputs if i.item_id == "p1")
            return ({target.item_id: {"contradiction": 0.95, "replacement": 0.01,
                                      "entailment": 0.02, "neutral": 0.02}},
                    {"calls": 1, "cost_usd": 0.01, "cost_reported": True,
                     "local": False, "backend": "onnx", "model": "fake",
                     "provider": "local"})

        gate = Stage1NliGate(scorer=scorer, backend="onnx")
        decisions, stats = gate.decide_many([
            Stage1Input(item_id="p2", text="A: c\nB: d", offered=LABELS,
                        a_text="the metric is 3", b_text="the metric is 4"),
            Stage1Input(item_id="p1", text="A: a\nB: b", offered=LABELS,
                        a_text="the metric is 1", b_text="the metric is 2"),
        ])
        assert decisions[0].backend == "deterministic_fallback"
        assert decisions[0].degraded is True
        assert decisions[1].route == "propose"
        assert decisions[1].backend == "onnx"
        assert decisions[1].degraded is False
        assert stats["degraded"] is True
        assert stats["degraded_reason"]


# ── integration with the batched Stage-2 path ─────────────────────────────

class TestStage1IntegrationWithBatchedStage2:
    def test_high_confidence_stage1_pass_makes_zero_model_calls(self):
        model = _ScriptedBatchModel()
        batch = {
            "entities": [{"name": "policy", "kind": "core:decision"}],
            "points": [
                {"content": "Customers churn because onboarding is slow.",
                 "about_entities": ["policy"], "source_ref": "doc-a"},
                {"content": "The reason customers churn is onboarding is slow.",
                 "about_entities": ["policy"], "source_ref": "doc-a"},
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, escalate=llm_choice.as_escalate(model=model),
            stage1=build_stage1_gate(backend="deterministic"))
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_ENTAILMENT
        assert verdict["rung"] == "stage1"
        assert verdict["band"] == "stage1"
        assert verdict["stage1"]["route"] == "auto_pass"
        assert "no LLM call" in verdict["evidence"]
        # The NAND pair never reached the model; other dispatch families may
        # still ask their own choice questions on this batch.
        assert not any("contradiction, replacement, entailment, neutral" in c["user"]
                       for c in model.calls)
        assert out["stats"]["stage1_auto_pass"] == 1
        assert out["stats"]["rungs"]["stage1"] == 1

    def test_uncertain_band_uses_batched_stage2_not_per_pair_calls(self):
        model = _ScriptedBatchModel()
        # 7 points -> C(7,2)=21 numeric-conflict pairs; fallback escalates all.
        # The per-point tail keeps IMPL token similarity below its threshold.
        batch = {
            "entities": [{"name": "metric", "kind": ""}],
            "points": [
                {"content": (
                    f"The metric is {i} unique{i} region{i} cohort{i}."),
                 "about_entities": ["metric"], "source_ref": "doc-a"}
                for i in range(7)
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, escalate=llm_choice.as_escalate(model=model),
            stage1=build_stage1_gate(backend="deterministic"))
        assert len(out["nand"]) == 21
        assert out["stats"]["stage1_escalated"] == 21
        assert out["stats"]["stage1_auto_pass"] == 0
        # Batched Stage-1 ask in 2 calls (11 + 10 pairs), not 21 sequential ones.
        assert len(model.calls) == 2
        assert all(5 <= len(_sheet_ids(c["system"], c["user"])) <= 15
                   for c in model.calls)
        assert all(v["rung"] == "escalated" for v in out["nand"])

    def test_staged_proposal_routes_to_batched_stage2_confirm_only(self):
        def scorer(inputs):
            return ({i.item_id: {"contradiction": 0.95, "replacement": 0.01,
                                 "entailment": 0.02, "neutral": 0.02}
                     for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})

        model = _ScriptedBatchModel()
        batch = {
            "entities": [{"name": "metric", "kind": ""}],
            "points": [
                {"content": (
                    f"The metric is {i} unique{i} region{i} cohort{i}."),
                 "about_entities": ["metric"], "source_ref": "doc-a"}
                for i in range(5)
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, escalate=llm_choice.as_escalate(model=model),
            stage1=Stage1NliGate(scorer=scorer, backend="onnx"))
        assert len(out["nand"]) == 10
        assert out["stats"]["stage1"]["propose"] == 10
        assert out["stats"]["stage2"] == 10
        assert all(v["rung"] == "stage2" for v in out["nand"])
        assert all(v["choice"].get("stage2_confirmed") for v in out["nand"])
        assert all(v["stage1"]["route"] == "propose" for v in out["nand"])
        # One batched Stage-2 confirm call for all 10 proposals; zero Stage-1
        # ask calls (the cheap gate proposed; Stage 2 only confirms).
        assert len(model.calls) == 1
        assert "BATCH" in model.calls[0]["system"]
        assert "Proposed label:" in model.calls[0]["user"]
        assert "contradiction" in model.calls[0]["user"]

    def test_staged_proposal_budget_stop_fails_closed_without_writes(self):
        from tortoise.document_budget import DocumentBudget

        def scorer(inputs):
            return ({i.item_id: {"contradiction": 0.95, "replacement": 0.01,
                                 "entailment": 0.02, "neutral": 0.02}
                     for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})

        model = _ScriptedBatchModel()
        budget = DocumentBudget(model, token_budget=1)
        batch = {
            "entities": [{"name": "metric", "kind": ""}],
            "points": [
                {"content": f"The metric is {i}.",
                 "about_entities": ["metric"], "source_ref": "doc-a"}
                for i in range(5)
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch, escalate=llm_choice.as_escalate(model=budget),
            stage1=Stage1NliGate(scorer=scorer, backend="onnx"))
        assert len(out["nand"]) == 10
        assert all(v["verdict"] == "held" for v in out["nand"])
        assert all(v.get("budget_exhausted") is True for v in out["nand"])
        assert out["operators"] == []
        assert out["stats"]["escalate_budget_exhausted"] is True
        assert model.calls == []

    def test_staged_proposal_without_confirm_fails_closed_to_held(self):
        def scorer(inputs):
            return ({i.item_id: {"contradiction": 0.95, "replacement": 0.01,
                                 "entailment": 0.02, "neutral": 0.02}
                     for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})

        model = _ScriptedBatchModel()
        escalate = llm_choice.as_escalate(model=model, confirm_on_write=False)
        batch = _nand_batch([("The metric is 0 alpha beta.",
                              "The metric is 1 gamma delta.")])
        out = dispatch_connections(
            batch, escalate=escalate,
            stage1=Stage1NliGate(scorer=scorer, backend="onnx"))
        verdict = out["nand"][0]
        assert verdict["verdict"] == "held"
        assert verdict["choice"].get("escalate_declined_confirm") is True
        assert out["operators"] == []
        assert model.calls == []

    def test_hand_rolled_gate_cannot_auto_pass_a_mutating_label(self):
        """The seam enforces fail-closed writes even if a gate misbehaves."""
        class _BadGate:
            def decide_many(self, inputs):
                from tortoise.stage1_nli_gate import Stage1Decision

                return ([Stage1Decision(route="auto_pass", label="contradiction",
                                        confidence=0.99)
                         for _ in inputs],
                        {"enabled": True, "backend": "injected", "local": True,
                         "pairs": len(inputs), "auto_pass": len(inputs),
                         "propose": 0, "escalate": 0, "calls": 0,
                         "cost_usd": 0.0})

        batch = _nand_batch([("The metric is 0.", "The metric is 1.")])
        out = dispatch_connections(batch, stage1=_BadGate())
        verdict = out["nand"][0]
        assert verdict["verdict"] == "held"
        assert out["operators"] == []
        assert out["stats"]["stage1_proposed"] == 1

    def test_stage1_route_never_bypasses_the_arithmetic_constraint_guard(self):
        # A scorer that would confidently auto-pass "neutral" must not pre-empt
        # Guard 2 (the deterministic arithmetic leg).
        def scorer(inputs):
            return ({i.item_id: {"neutral": 0.99, "entailment": 0.005,
                                 "contradiction": 0.003, "replacement": 0.002}
                     for i in inputs},
                    {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "fake-nli"})

        batch = {
            "entities": [{"name": "Fund A", "kind": ""},
                         {"name": "Fund B", "kind": ""}],
            "points": [
                {"content": "Fund A takes 60% of the 2027 budget.",
                 "about_entities": ["Fund A", "Fund B"]},
                {"content": "Fund B takes 70% of the 2027 budget.",
                 "about_entities": ["Fund A", "Fund B"]},
            ],
            "events": [],
        }
        scopes = cd.question_scope(batch, [])
        verdicts, stats = triage_pairs(
            scopes, stage1=Stage1NliGate(scorer=scorer, backend="onnx"))
        assert verdicts[0]["verdict"] == NLI_CONSTRAINT
        assert stats["constraint"] == 1
        assert stats["stage1_auto_pass"] == 0


# ── spend attribution & roll-up ───────────────────────────────────────────

class TestStage1SpendAttribution:
    def _seam_gate(self, transport):
        return Stage1NliGate(
            scorer=SeamNliScorer(provider="typesafe", transport=transport),
            backend="seam", model="jev-1.14.0")

    def test_paid_stage1_calls_roll_up_into_session_llm_stats(self):
        def answers(payload):
            out = {}
            for name, question in (payload.get("questions") or {}).items():
                keys = list(question.get("criteria") or {})
                chosen = "neutral" if "neutral" in keys else keys[0]
                probs = {k: 0.01 for k in keys}
                probs[chosen] = 0.97
                out[name] = {"type": "choice", "choice": chosen,
                             "probabilities": probs}
            return out

        def transport(payload):
            return {"model": "jev-1.14.0", "answers": answers(payload),
                    "usage": {"input_tokens": 500, "output_tokens": 50,
                              "prompt_cache_hit_tokens": 300,
                              "cost_usd": 0.0004}}

        batch = _nand_batch([("The metric is 0.", "The metric is 1.")])
        out = dispatch_connections(batch, stage1=self._seam_gate(transport))
        verdict = out["nand"][0]
        assert verdict["rung"] == "stage1"
        s1 = out["stats"]["stage1"]
        assert s1["backend"] == "seam"
        assert s1["calls"] == 1
        assert s1["input_tokens"] == 500
        assert s1["output_tokens"] == 50
        assert s1["prompt_cache_hit_tokens"] == 300
        assert s1["cost_usd"] == pytest.approx(0.0004)
        assert s1["local"] is False

        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, out["stats"])
        assert "dispatch_stage1" in llm["by_stage"]
        bucket = llm["by_stage"]["dispatch_stage1"]["typesafe"]["jev-latest"]
        assert bucket["calls"] == 1
        assert bucket["prompt_tokens"] == 500
        assert bucket["completion_tokens"] == 50
        assert bucket["prompt_cache_hit_tokens"] == 300
        assert bucket["prompt_cache_miss_tokens"] == 200
        assert llm["cost_usd"] == pytest.approx(0.0004)
        assert llm["cost_source"] == "provider"
        assert llm["cost_complete"] is True

    def test_local_stage1_is_free_and_not_counted_as_unpriced_api_call(self):
        batch = _nand_batch([("Customers churn because onboarding is slow.",
                              "The reason customers churn is onboarding is slow.")])
        out = dispatch_connections(
            batch, stage1=build_stage1_gate(backend="deterministic"))
        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, out["stats"])
        assert "dispatch_stage1" not in llm["by_stage"]
        assert llm["calls"] == 0
        assert llm["cost_complete"] is True
        assert out["stats"]["stage1"]["local"] is True
        assert out["stats"]["stage1_auto_pass"] == 1

        # Discriminate the roll-up's local skip itself: even fabricated local
        # stats that carry calls/tokens must not be priced as API spend.
        local_llm = _empty_llm_stats()
        rollup_dispatch_spend(local_llm, {
            "stage1": {"local": True, "enabled": True, "calls": 2,
                       "attempted": 2, "input_tokens": 100,
                       "output_tokens": 10, "provider": "local",
                       "model": "onnx"}})
        assert local_llm["calls"] == 0
        assert "dispatch_stage1" not in local_llm["by_stage"]

    def test_stage1_and_stage2_spend_both_attributed(self):
        def answers(payload):
            out = {}
            for name, question in (payload.get("questions") or {}).items():
                keys = list(question.get("criteria") or {})
                chosen = "neutral" if "neutral" in keys else keys[0]
                probs = {k: 0.01 for k in keys}
                probs[chosen] = 0.97
                out[name] = {"type": "choice", "choice": chosen,
                             "probabilities": probs}
            return out

        def transport(payload):
            return {"model": "jev-1.14.0", "answers": answers(payload),
                    "usage": {"input_tokens": 500, "output_tokens": 50,
                              "cost_usd": 0.0004}}

        # Confident proposal -> Stage-2 confirm via the chat model; paid Stage-1.
        def scorer(inputs):
            return ({i.item_id: {"contradiction": 0.95, "replacement": 0.01,
                                 "entailment": 0.02, "neutral": 0.02}
                     for i in inputs},
                    {"calls": 1, "input_tokens": 500, "output_tokens": 50,
                     "cost_usd": 0.0004, "cost_reported": True,
                     "local": False, "backend": "seam",
                     "provider": "typesafe", "model": "jev-1.14.0"})

        model = _ScriptedBatchModel()
        esc_stats: dict = {}
        batch = {
            "entities": [{"name": "metric", "kind": ""}],
            "points": [
                {"content": (
                    f"The metric is {i} unique{i} region{i} cohort{i}."),
                 "about_entities": ["metric"], "source_ref": "doc-a"}
                for i in range(5)
            ],
            "events": [], "operators": [], "relations": [],
        }
        out = dispatch_connections(
            batch,
            escalate=llm_choice.as_escalate(model=model, stats=esc_stats),
            stage1=Stage1NliGate(scorer=scorer, backend="seam"))
        assert out["stats"]["stage2"] == 10
        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, out["stats"], esc_stats)
        assert "dispatch_stage1" in llm["by_stage"]
        assert "dispatch_escalate" in llm["by_stage"]
        s1_calls = llm["by_stage"]["dispatch_stage1"]["typesafe"]["jev-1.14.0"]["calls"]
        s2_calls = llm["by_stage"]["dispatch_escalate"]["deepseek"][
            "deepseek-v4-flash"]["calls"]
        assert s1_calls == 1
        assert s2_calls == 1
        assert llm["calls"] == 2  # 100% of model calls attributed


# ── production wiring ─────────────────────────────────────────────────────

class TestProductionWiring:
    def test_stage1_flag_defaults_on_and_explicit_zero_disarms(self, monkeypatch):
        import tortoise.extractor_v2 as ev2

        monkeypatch.delenv("TORTOISE_S3_DISPATCH_STAGE1", raising=False)
        assert ev2._s3_dispatch_stage1_enabled() is True
        for falsy in ("0", "false", "no", "off"):
            monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1", falsy)
            assert ev2._s3_dispatch_stage1_enabled() is False
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1", "2")  # garbage -> default
        assert ev2._s3_dispatch_stage1_enabled() is True

    def test_cross_arm_veto_sees_a_stage1_decided_pair(self):
        from tortoise.extractor_v2 import _veto_declared_nand_rows

        complete = {
            "points": [{"content": "The policy is monthly."},
                        {"content": "Monthly is the policy."}],
            "events": [],
            "operators": [{"src": "The policy is monthly.",
                           "dst": "Monthly is the policy.",
                           "op_type": "NAND"}],
        }
        verdict = {"a": "The policy is monthly.",
                   "b": "Monthly is the policy.",
                   "verdict": "entailment",
                   "stage1": {"route": "auto_pass", "label": "entailment"}}
        refused = _veto_declared_nand_rows(complete, [verdict], lambda _m: None,
                                           assessed=set())
        assert refused == 1
        assert complete["operators"] == []

    def test_capture_supplies_stage1_gate_by_default_and_omits_when_disarmed(
            self, monkeypatch):
        captured: list[dict] = []
        real = cd.dispatch_connections

        def spy(embed_list, **kwargs):
            captured.append(kwargs)
            return real(embed_list, **kwargs)

        monkeypatch.setattr(cd, "dispatch_connections", spy)
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "1")
        _capture(monkeypatch)
        assert captured, "capture never reached dispatch"
        gate = captured[0].get("stage1")
        assert gate is not None
        assert gate.backend in ("deterministic", "onnx", "cross-encoder")

        captured.clear()
        _capture(monkeypatch, env_stage1="0")
        assert captured, "capture never reached dispatch"
        assert captured[0].get("stage1") is None


# ── benchmark: call reduction, F1, false-NAND and monthly COGS ────────────

def build_messy_fixture(n_pairs: int = 500) -> list[dict]:
    """Deterministic multi-source messy fixture with ground-truth labels.

    Reflects a noisy multi-source candidate stream: ~80% compatible/restatement
    noise (neutral or entailment) and ~20% real conflict/replacement. Every
    conflict pair is same-source only for replacement, so the provenance guard
    remains exercised.
    """
    scopes: list[dict] = []
    for i in range(n_pairs):
        bucket = i % 10
        src_a = f"doc-{i % 4}"
        src_b = f"doc-{(i + 1) % 4}"
        if bucket in (0, 1, 2, 3, 4, 5):
            scopes.append(_scope(
                f"metric {i} uses database cluster alpha{i} in region {i % 3}.",
                f"metric {i} has a documented owner team beta{i}.",
                source_a=src_a, source_b=src_b, label="neutral", idx=i))
        elif bucket == 6:
            # Near-restatement entailment.
            scopes.append(_scope(
                f"Customers churn because onboarding is slow for account {i}.",
                f"The reason account {i} customers churn is onboarding is slow.",
                source_a=src_a, source_b=src_b, label="entailment", idx=i))
        elif bucket == 7:
            scopes.append(_scope(
                f"Release {i} lists module mod{i} as optional.",
                f"Release {i} documents module mod{i} in the changelog.",
                source_a=src_a, source_b=src_b, label="neutral", idx=i))
        elif bucket == 8:
            # Wrong / reversed fact, explicit negation (contradiction).
            scopes.append(_scope(
                f"Service {i} is enabled for all accounts.",
                f"Service {i} is not enabled for any account.",
                source_a=src_a, source_b=src_b, label="contradiction", idx=i))
        elif (i // 10) % 5 == 4:
            scopes.append(_scope(
                f"Release {i} lists module mod{i} as optional.",
                f"Release {i} documents module mod{i} in the changelog.",
                source_a=src_a, source_b=src_b, label="neutral", idx=i))
        else:
            # Same-source supersession (replacement).
            scopes.append(_scope(
                f"The office for team {i} is in Lisbon.",
                f"The office for team {i} has moved to Porto.",
                source_a=src_a, source_b=src_a, label="replacement", idx=i))
    return scopes


def _f1(tp: int, fp: int, fn: int) -> float:
    if tp + fp + fn == 0:
        return 1.0
    return 2 * tp / (2 * tp + fp + fn)


def _score_run(verdicts: list[dict], scopes: list[dict]) -> dict:
    """Ground-truth scoring for the binary conflict/supersession detection."""
    tp = fp = fn = 0
    false_nand = 0
    for verdict, scope in zip(verdicts, scopes, strict=True):
        want = scope["_label"]
        got = str(verdict.get("verdict") or "")
        if want == "contradiction":
            if got in (NLI_CONTRADICTION, "constraint"):
                tp += 1
            elif got in (NLI_NEUTRAL, NLI_ENTAILMENT):
                fn += 1
        elif want == "replacement":
            if got == "supersedes":
                tp += 1
            elif got in (NLI_NEUTRAL, NLI_ENTAILMENT):
                fn += 1
        else:  # neutral / entailment: any mutating verdict is a false positive
            if got in (NLI_CONTRADICTION, "constraint", "supersedes"):
                fp += 1
                if got in (NLI_CONTRADICTION, "constraint"):
                    false_nand += 1
    return {"tp": tp, "fp": fp, "fn": fn,
            "f1": round(_f1(tp, fp, fn), 4),
            "false_nand": false_nand}


def _calibrated_scorer(labels: dict[tuple[str, str], str]):
    """Simulated calibrated local Stage-1 NLI backend (ONNX-class model).

    Returns high-confidence probabilities for the fixture's known relation so
    the routing/cost/false-NAND behaviour of a calibrated quantized NLI model
    is exercised hermetically — no model download and no torch in tests.
    """
    def scorer(inputs):
        out: dict[str, dict[str, float]] = {}
        for inp in inputs:
            label = (labels.get((inp.a_text, inp.b_text))
                     or labels.get((inp.b_text, inp.a_text))
                     or "neutral")
            probs = {k: 0.02 for k in LABELS}
            probs[label] = 0.92
            out[inp.item_id] = probs
        return out, {"calls": 0, "cost_usd": 0.0, "local": True,
                     "backend": "onnx", "model": "simulated-quantized-nli"}

    return scorer


def _run_chunks(scopes: list[dict], *, escalate, stage1=None) -> list[dict]:
    """Replay the fixture in capture-sized chunks and collect verdicts."""
    verdicts: list[dict] = []
    for start in range(0, len(scopes), 20):
        chunk = scopes[start:start + 20]
        vs, _stats = triage_pairs(
            chunk, escalate=escalate, constraints=[], stage1=stage1)
        verdicts.extend(vs)
    return verdicts


def _unique_pairs_sent(model: _ScriptedBatchModel,
                       *, stage1_only: bool = False) -> set[frozenset[str]]:
    """Candidate pairs that reached the frontier model (optionally Stage-1 only)."""
    out: set[frozenset[str]] = set()
    for call in model.calls:
        system = str(call["system"])
        if stage1_only and not (
                "grading a BATCH" in system
                or ("relation judge" in system
                    and "checking proposed graph write" not in system
                    and "BATCH" not in system)):
            continue
        pairs = _pairs_in_prompt(call["user"])
        if not pairs:
            a = re.search(r"^\s*A:\s*(.+)$", call["user"], re.M)
            b = re.search(r"^\s*B:\s*(.+)$", call["user"], re.M)
            if a and b:
                pairs = [(a.group(1).strip(), b.group(1).strip())]
        for a, b in pairs:
            out.add(frozenset((a, b)))
    return out


class TestBenchmarkTargets:
    def test_500_pair_fixture_meets_call_reduction_f1_and_cogs_targets(self):
        from tortoise.token_rates import price_tokens

        scopes = build_messy_fixture(500)
        labels = {
            (s["assertions"][0]["content"], s["assertions"][1]["content"]):
                s["_label"]
            for s in scopes
        }

        # Baseline: the shipped default (TORTOISE_S3_DISPATCH_ESCALATE=1,
        # no Stage-1 gate) over the batched #16069 path.
        baseline_model = _ScriptedBatchModel(labels)
        baseline_verdicts = _run_chunks(
            scopes, escalate=llm_choice.as_escalate(model=baseline_model))
        baseline_score = _score_run(baseline_verdicts, scopes)
        baseline_pairs = _unique_pairs_sent(baseline_model)
        baseline_stage1_pairs = _unique_pairs_sent(baseline_model,
                                                   stage1_only=True)
        # Indicator baseline shape: one Stage-1 call per pair + one confirm
        # per proposed mutating write (the 116-120 calls / 83 pairs shape).
        baseline_logical_calls = len(scopes) + sum(
            1 for s in scopes if s["_label"] in ("contradiction", "replacement"))

        # 3-stage funnel: calibrated local Stage-1 auto-passes neutral/
        # entailment; confident mutating labels route straight to batched
        # Stage-2 confirmation; no Stage-1 LLM ask.
        funnel_model = _ScriptedBatchModel(labels)
        esc_stats: dict = {}
        gate = Stage1NliGate(scorer=_calibrated_scorer(labels),
                             backend="onnx")
        funnel_verdicts = _run_chunks(
            scopes,
            escalate=llm_choice.as_escalate(model=funnel_model, stats=esc_stats),
            stage1=gate)
        funnel_score = _score_run(funnel_verdicts, scopes)
        funnel_pairs = _unique_pairs_sent(funnel_model)
        funnel_stage1_pairs = _unique_pairs_sent(funnel_model,
                                                 stage1_only=True)
        funnel_calls = len(funnel_model.calls)

        pair_reduction = 1.0 - len(funnel_pairs) / len(baseline_pairs)
        stage1_reduction = (1.0 - len(funnel_stage1_pairs)
                            / len(baseline_stage1_pairs))
        call_reduction = 1.0 - funnel_calls / baseline_logical_calls
        assert pair_reduction >= 0.80, (
            len(baseline_pairs), len(funnel_pairs), pair_reduction)
        assert stage1_reduction >= 0.80, (
            len(baseline_stage1_pairs), len(funnel_stage1_pairs),
            stage1_reduction)
        assert call_reduction >= 0.80, (
            baseline_logical_calls, funnel_calls, call_reduction)
        assert funnel_score["f1"] >= baseline_score["f1"], (
            baseline_score, funnel_score)
        assert funnel_score["false_nand"] <= baseline_score["false_nand"], (
            baseline_score, funnel_score)
        assert funnel_score["tp"] == baseline_score["tp"]

        # Exact spend attribution: every frontier call is on the session row.
        llm = _empty_llm_stats()
        rollup_dispatch_spend(llm, None, esc_stats)
        assert llm["calls"] == funnel_calls
        assert llm["cost_complete"] is True
        assert llm["prompt_tokens"] > 0
        assert llm["completion_tokens"] > 0

        # Cost priced from the committed rate table, projected to a power
        # workspace scenario: 2,500 captures/month × 20 candidate pairs =
        # 50,000 pairs/month (the public 500-pair fixture scaled ×100).
        usd, _entry = price_tokens(
            "deepseek", "deepseek-v4-flash",
            prompt_tokens=int(llm["prompt_tokens"]),
            completion_tokens=int(llm["completion_tokens"]),
            cache_hit_tokens=0)
        assert usd is not None
        monthly_projection = usd * 100
        assert monthly_projection <= 2.50, (
            f"funnel cost ${usd:.4f}/500 pairs -> "
            f"${monthly_projection:.2f}/mo at 50k pairs; target <= $2.50")
