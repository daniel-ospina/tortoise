"""#16069 — batched multi-pair Stage-2 verification, no flat call ceiling.

The owner decision on #16069 (2026-12-24) replaced the shared flat
``MAX_ESCALATE_CALLS_PER_CAPTURE = 16`` ceiling with batched multi-pair
verification (5–15 candidate pairs per structured JSON call, single-pair fallback
on parse/schema failure), governed by the plan-backed ``DocumentBudget`` token
allowance (#16034) plus per-call HTTP timeouts. These product-level tests pin:

(a) a capture with >20 candidate pairs verifies all pairs in 2–4 batched calls
    without a 16-call cliff;
(b) a malformed or partial batch response falls back to single-pair calls
    without dropping pairs (strict pair-ID binding);
(c) a DocumentBudget/timeout stop stamps ``budget_exhausted: True`` distinctly
    from a model decline.
"""
from __future__ import annotations

import re

from tortoise import llm_choice
from tortoise.connection_dispatch import (
    NLI_CONTRADICTION,
    NLI_NEUTRAL,
    dispatch_connections,
)
from tortoise.document_budget import DocumentBudget


def _batch(points: int, *, entity: str = "metric") -> dict:
    """A same-source batch whose assertions produce ``C(points, 2)`` NLI pairs.

    The per-point tail keeps token cosine below ``IMPL_MIN_SIMILARITY`` so this
    fixture exercises the NLI family only (single-digit values are now retained
    by the tokeniser, so a bare ``is {i}`` also forms IMPL candidates).
    """
    return {
        "points": [
            {"content": (
                f"The {entity} is {i} unique{i} region{i} cohort{i}."),
             "about_entities": [entity], "source_ref": "doc-a"}
            for i in range(points)
        ],
        "events": [],
        "entities": [{"name": entity, "kind": ""}],
        "operators": [],
        "relations": [],
    }


def _sheet_ids(system: str, user: str) -> list[str]:
    """The pair ids the prompt asked about, in prompt order."""
    return sorted(set(re.findall(r"\[P(\d+)\]", user)), key=int)


class _BatchModel:
    """A chat model that answers the structured batch envelope, or a single label."""

    model = "fake-batch"
    last_cost_usd = None
    last_route = "fake"
    last_prompt_tokens = 50
    last_completion_tokens = 10

    def __init__(self, *, batch_mode: str = "ok", single_reply: str = "neutral",
                 batch_label: str = "contradiction") -> None:
        self.calls: list[dict] = []
        self.batch_mode = batch_mode
        self.single_reply = single_reply
        self.batch_label = batch_label
        self.batch_calls = 0

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        self.calls.append({"system": system, "user": user,
                           "max_tokens": max_tokens})
        if "BATCH" in system:
            return self._batch_reply(system, user)
        if "checking a proposed graph write" in system:
            return ("REASON: incompatible.\nNEWER: NONE\n"
                    "LABEL: contradiction")
        return self.single_reply

    def _batch_reply(self, system: str, user: str) -> str:
        self.batch_calls += 1
        ids = _sheet_ids(system, user)
        if self.batch_mode == "malformed":
            return "not json at all — the model rambled"
        if self.batch_mode == "partial":
            # Only the first three entries are present; the rest must fall back.
            keep = ids[:3]
            dup = ids[1] if len(ids) > 1 else None
            entries = [
                f'{{"id": "P{i}", "label": "neutral"}}' for i in keep
            ]
            if dup is not None:
                entries.append(f'{{"id": "P{dup}", "label": "contradiction"}}')
            entries.append('{"id": "P99", "label": "contradiction"}')
            return '{"results": [' + ", ".join(entries) + "]}"
        entries = ", ".join(
            f'{{"id": "P{i}", "label": "{self.batch_label}", '
            f'"newer": "NONE", "kind": "none"}}'
            for i in ids)
        return '{"results": [' + entries + "]}"


class TestBatchedMultiPairVerification:
    def test_confirm_prompt_budget_keeps_complete_pairs_or_holds_before_spending(self) -> None:
        labels = llm_choice.NLI_OFFERED
        tail = "\nB: no\n\nProvenance: same source"
        exact = "A: ".ljust(1600 - len(tail), "界") + tail
        model = _BatchModel()
        stats: dict = {}
        confirm = llm_choice.as_confirm(model=model, stats=stats)
        reservations = []
        with llm_choice.confirm_budget_gate(lambda: reservations.append(1) or True):
            accepted, _ = confirm.confirm_one("nli:1", exact, labels, "contradiction")
            held, meta = confirm.confirm_one("nli:2", exact + "!", labels, "replacement")
            assert confirm("nli:3", exact + "!", labels, "neutral") == "neutral"

        assert accepted == "contradiction" and exact in model.calls[0]["user"]
        assert held is None and meta["confirm_prompt_truncated"] is True
        assert len(reservations) == len(model.calls) == 1
        assert stats["confirm_prompt_truncations"] == stats["confirm_held"] == 1

    def test_confirm_prompt_size_hold_is_distinct_from_model_decline(self) -> None:
        def propose(items):
            return {iid: "contradiction" for iid, _, _ in items}, {}

        class Decline(_BatchModel):
            def complete(self, **kwargs) -> str:
                return ""

        for oversize in (False, True):
            data = _batch(2)
            if oversize:
                data["points"][0]["content"] += "z" * 1600
            model = Decline()
            stats: dict = {}
            out = dispatch_connections(
                data, decider=propose,
                escalate=llm_choice.as_escalate(model=model, stats=stats))
            verdict = out["nand"][0]
            choice = verdict["choice"]
            assert verdict["verdict"] == "held" and choice["confirm_held"]
            assert choice.get("confirm_prompt_truncated", False) is oversize
            assert not choice.get("budget_exhausted")
            assert stats.get("confirm_prompt_truncations", 0) == int(oversize)
            assert out["stats"]["escalate"]["ceiling"]["attempts"] == int(not oversize)
            assert not out["operators"] and not out["supersede_pairs"]

    def test_confirm_prompt_budget_filters_only_oversize_before_batch_and_retry(self) -> None:
        items = [(f"nli:{i}", f"pair {i}", llm_choice.NLI_OFFERED) for i in range(5)]
        items.insert(2, ("nli:long", "oversize" * 300, llm_choice.NLI_OFFERED))
        for malformed in (False, True):
            model = _BatchModel(batch_mode="malformed" if malformed else "ok")
            stats: dict = {}
            if malformed:
                out = llm_choice.confirm_batch(
                    [(*item, "contradiction") for item in items], model=model, stats=stats)
                confirmations = model.calls
            else:
                out = llm_choice.ask_batch(items, model=model, stats=stats)
                confirmations = model.calls[1:]
            assert len(confirmations) == (6 if malformed else 1)
            assert all("oversize" not in call["user"] for call in confirmations)
            assert out["nli:long"][0] is None and out["nli:long"][1]["confirm_prompt_truncated"]
            assert all(out[f"nli:{i}"][0] == "contradiction" for i in range(5))
            assert stats["confirm_prompt_truncations"] == stats["confirm_held"] == 1

    def test_over_20_pairs_verify_in_2_to_4_batched_calls_without_a_cliff(self) -> None:
        """(a) 7 points -> 21 pairs -> 2 Stage-1 + 2 Stage-2 calls, no 16-call cap."""
        model = _BatchModel()
        stats: dict = {}
        out = dispatch_connections(
            _batch(7),
            escalate=llm_choice.as_escalate(model=model, stats=stats))

        verdicts = out["nand"]
        assert len(verdicts) == 21, len(verdicts)
        assert all(v["verdict"] == NLI_CONTRADICTION for v in verdicts)
        assert not any(v.get("budget_exhausted") for v in verdicts)
        # 21 pairs split into balanced 5–15 chunks: 11+10 for Stage-1, 11+10
        # for Stage-2 confirmation -> 4 structured calls, never one call per pair.
        assert len(model.calls) == 4, len(model.calls)
        assert out["stats"]["escalate_budget_exhausted"] is False
        assert out["stats"]["escalate"]["ceiling"]["attempts"] == 4
        assert out["stats"]["escalate"]["ceiling"]["slot_invocations"] == 1
        assert out["stats"]["escalate"]["ceiling"]["cap"] is None
        # Every batch call covered 5–15 pairs.
        for call in model.calls:
            ids = _sheet_ids(call["system"], call["user"])
            assert 5 <= len(ids) <= 15, (len(ids), call["user"][:200])

    def test_malformed_batch_falls_back_to_single_pair_without_dropping_pairs(
            self) -> None:
        """(b) a non-JSON batch reply falls back to deterministic single-pair calls."""
        model = _BatchModel(batch_mode="malformed", single_reply="neutral")
        out = dispatch_connections(
            _batch(5),  # C(5,2) = 10 pairs, one batch chunk
            escalate=llm_choice.as_escalate(model=model))

        verdicts = out["nand"]
        assert len(verdicts) == 10, len(verdicts)
        assert all(v["verdict"] == NLI_NEUTRAL for v in verdicts), verdicts
        assert all(v["rung"] == "escalated" for v in verdicts)
        # 1 malformed batch attempt + 10 single-pair fallbacks; nothing dropped.
        assert model.batch_calls == 1
        assert len(model.calls) == 11, len(model.calls)
        assert out["stats"]["escalate"]["ceiling"]["attempts"] == 11
        assert out["stats"]["escalate_budget_exhausted"] is False

    def test_partial_batch_keeps_valid_entries_and_falls_back_only_missing_or_duplicate(
            self) -> None:
        """Strict pair-ID binding: valid ids kept, missing/duplicate invalidated."""
        model = _BatchModel(batch_mode="partial", single_reply="neutral")
        out = dispatch_connections(
            _batch(5),  # 10 pairs -> batch has P1..P3 plus duplicate P2 + unknown P99
            escalate=llm_choice.as_escalate(model=model))

        verdicts = out["nand"]
        assert len(verdicts) == 10, len(verdicts)
        assert all(v["verdict"] == NLI_NEUTRAL for v in verdicts), verdicts
        # 1 batch call + 8 single-pair fallbacks (P2 duplicate, P4..P10 missing);
        # P1 and P3 were validated and kept from the batch.
        assert model.batch_calls == 1
        assert len(model.calls) == 9, len(model.calls)

    def test_document_budget_exhaustion_marks_verdict_budget_exhausted(
            self) -> None:
        """(c) budget stop on a batch: all pairs held with budget_exhausted=True."""
        inner = _BatchModel()
        budget = DocumentBudget(inner, token_budget=1)
        out = dispatch_connections(
            _batch(5),  # 10 pairs -> one batch chunk
            escalate=llm_choice.as_escalate(model=budget))

        verdicts = out["nand"]
        assert len(verdicts) == 10, len(verdicts)
        assert all(v["verdict"] == "held" for v in verdicts)
        assert all(v.get("budget_exhausted") is True for v in verdicts), verdicts
        assert all(v["choice"].get("budget_exhausted") is True for v in verdicts)
        assert out["stats"]["escalate_budget_exhausted"] is True
        # Fail-closed before spending: DocumentBudget raised before delegating,
        # and no single-pair fallback was attempted after the budget stop.
        assert inner.calls == []

    def test_document_budget_exhaustion_is_distinct_from_model_decline(self) -> None:
        """(c) model decline has no budget_exhausted marker; budget stop does."""
        declined = _BatchModel(single_reply="")
        out_declined = dispatch_connections(
            _batch(2),
            escalate=llm_choice.as_escalate(model=declined))
        v_declined = out_declined["nand"][0]
        assert v_declined["verdict"] == "held"
        assert v_declined.get("budget_exhausted") is not True
        assert v_declined["choice"].get("budget_exhausted") is not True
        assert out_declined["stats"]["escalate_budget_exhausted"] is False

        budget = DocumentBudget(_BatchModel(), token_budget=1)
        out_budget = dispatch_connections(
            _batch(2),
            escalate=llm_choice.as_escalate(model=budget))
        v_budget = out_budget["nand"][0]
        assert v_budget["verdict"] == "held"
        assert v_budget.get("budget_exhausted") is True
        assert v_budget["choice"].get("budget_exhausted") is True
        assert "budget" in v_budget["evidence"].lower()
        assert out_budget["stats"]["escalate_budget_exhausted"] is True

    def test_production_assessed_wrapper_preserves_batching_and_budget_meta(
            self) -> None:
        """The extractor's wrapper must not strip ask_batch/ask_one (#16069)."""
        from tortoise.extractor_v2 import _record_escalate_assessed

        assessed: set = set()
        model = _BatchModel()
        slot = _record_escalate_assessed(
            llm_choice.as_escalate(model=model), assessed)
        out = dispatch_connections(_batch(5), escalate=slot)
        verdicts = out["nand"]
        assert len(verdicts) == 10
        assert all(v["verdict"] == NLI_CONTRADICTION for v in verdicts)
        # Batched on the production wrapper path too: 2 calls, not 20.
        assert len(model.calls) == 2, len(model.calls)
        assert len(assessed) == 10, len(assessed)

        budget = DocumentBudget(_BatchModel(), token_budget=1)
        budget_assessed: set = set()
        wrapped_budget = _record_escalate_assessed(
            llm_choice.as_escalate(model=budget), budget_assessed)
        out_budget = dispatch_connections(_batch(2), escalate=wrapped_budget)
        verdict = out_budget["nand"][0]
        assert verdict["verdict"] == "held"
        assert verdict["choice"].get("budget_exhausted") is True
        assert out_budget["stats"]["escalate_budget_exhausted"] is True
        # A budget-stop pair never reached a model answer, so it is NOT an
        # abstention for the cross-arm veto (#15701).
        assert budget_assessed == set(), budget_assessed

    def test_small_batch_confirm_timeout_suppresses_further_single_calls(
            self) -> None:
        """< BATCH_VERIFY_MIN confirm loop stops after the first timeout."""

        class _MixedStage1TimeoutConfirm(_BatchModel):
            def complete(self, *, system: str, user: str,
                         max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user,
                                   "max_tokens": max_tokens})
                if "checking a proposed graph write" in system:
                    raise TimeoutError("confirm timed out")
                if "BATCH" in system:
                    ids = _sheet_ids(system, user)
                    entries = ", ".join(
                        f'{{"id": "P{i}", "label": "'
                        f'{"contradiction" if i in ("1", "2") else "neutral"}"}}'
                        for i in ids)
                    return '{"results": [' + entries + "]}"
                return self.single_reply

        model = _MixedStage1TimeoutConfirm()
        out = dispatch_connections(
            _batch(5), escalate=llm_choice.as_escalate(model=model))
        verdicts = out["nand"]
        assert len(verdicts) == 10
        held = [v for v in verdicts if v["verdict"] == "held"]
        neutral = [v for v in verdicts if v["verdict"] == NLI_NEUTRAL]
        assert len(held) == 2, held
        assert all(v.get("budget_exhausted") is True for v in held)
        assert len(neutral) == 8, neutral
        # 1 Stage-1 batch + only the FIRST confirm attempt; the second is
        # suppressed after the timeout stop.
        assert len(model.calls) == 2, len(model.calls)
        assert out["stats"]["escalate_budget_exhausted"] is True

    def test_budget_stop_in_later_stage1_chunk_does_not_spend_stage2(self) -> None:
        """After a timeout in chunk 2, no fresh Stage-2 call may be made."""

        class _SecondBatchTimeout(_BatchModel):
            def complete(self, *, system: str, user: str,
                         max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user,
                                   "max_tokens": max_tokens})
                if "BATCH" in system:
                    self.batch_calls += 1
                    if self.batch_calls >= 2:
                        raise TimeoutError("stage-1 chunk 2 timed out")
                    ids = _sheet_ids(system, user)
                    entries = ", ".join(
                        f'{{"id": "P{i}", "label": "contradiction"}}'
                        for i in ids)
                    return '{"results": [' + entries + "]}"
                if "checking a proposed graph write" in system:
                    return ("REASON: incompatible.\nNEWER: NONE\n"
                            "LABEL: contradiction")
                return self.single_reply

        model = _SecondBatchTimeout()
        out = dispatch_connections(
            _batch(7), escalate=llm_choice.as_escalate(model=model))
        verdicts = out["nand"]
        assert len(verdicts) == 21
        assert all(v["verdict"] == "held" for v in verdicts)
        assert all(v.get("budget_exhausted") is True for v in verdicts)
        assert model.batch_calls == 2
        assert len(model.calls) == 2, len(model.calls)
        assert out["stats"]["escalate_budget_exhausted"] is True

    def test_per_call_timeout_is_a_budget_class_stop(self) -> None:
        """A per-call HTTP timeout is marked budget_exhausted, not a decline."""

        class _TimeoutModel(_BatchModel):
            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user,
                                   "max_tokens": max_tokens})
                raise TimeoutError("read timed out")

        model = _TimeoutModel()
        out = dispatch_connections(
            _batch(2), escalate=llm_choice.as_escalate(model=model))
        verdict = out["nand"][0]
        assert verdict["verdict"] == "held"
        assert verdict.get("budget_exhausted") is True
        assert verdict["choice"].get("budget_exhausted") is True
        assert out["stats"]["escalate_budget_exhausted"] is True

    def test_bound_confirm_uses_submitter_budget_and_leaves_worker_isolated(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        model = _BatchModel(single_reply="Basic")
        items = [("part_of:SSO", "Basic includes SSO.", ["Basic", "none"], "Basic")]

        def confirm():
            return llm_choice.confirm_batch(items, model=model)["part_of:SSO"]

        with ThreadPoolExecutor(max_workers=1) as pool:
            with llm_choice.confirm_budget_gate(lambda: False):
                bound = llm_choice.bind_confirm_budget_context(confirm)
                answer, meta = pool.submit(bound).result()
                assert answer is None and meta["confirm_held"] and not model.calls
            pool.submit(confirm).result()
            assert len(model.calls) == 1

    def test_r8_3_confirm_batch_enforces_confirm_budget_gate_and_cancellation(self) -> None:
        """Batched confirmations honor active reservation, pre-cancel binding, and mid-flight cancel."""
        nli_labels = ["contradiction", "entailment", "neutral", "replacement"]

        class _CountingModel(_BatchModel):
            def __init__(self, *, cancel_holder: list[object] | None = None) -> None:
                super().__init__()
                self.cancel_holder = cancel_holder

            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user, "max_tokens": max_tokens})
                if self.cancel_holder and self.cancel_holder[0] is not None:
                    self.cancel_holder[0].cancel()
                return (
                    '{"P1":{"newer":"B","kind":"contradiction","label":"contradiction"},'
                    '"P2":{"newer":"B","kind":"contradiction","label":"contradiction"},'
                    '"P3":{"newer":"B","kind":"contradiction","label":"contradiction"},'
                    '"P4":{"newer":"B","kind":"contradiction","label":"contradiction"},'
                    '"P5":{"newer":"B","kind":"contradiction","label":"contradiction"}}'
                )

        # 4 rows (single fallback) and 5 rows (structured batch) both stop at 0 model calls.
        for count in (4, 5):
            reserve_calls = 0

            def _deny() -> bool:
                nonlocal reserve_calls
                reserve_calls += 1
                return False

            model = _CountingModel()
            items = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(count)]
            with llm_choice.confirm_budget_gate(_deny):
                out = llm_choice.confirm_batch(items, model=model)
            assert model.calls == [], count
            assert reserve_calls >= 1, count
            assert all(ans is None and meta.get("confirm_held") is True for ans, meta in out.values())

        # Worker bound before cancellation executes 5-row confirm_batch after exit: 0 calls.
        model_late = _CountingModel()
        items5 = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(5)]
        with llm_choice.confirm_budget_gate(lambda: True):
            bound = llm_choice.bind_confirm_budget_context(
                lambda: llm_choice.confirm_batch(items5, model=model_late)
            )
        out_late = bound()
        assert model_late.calls == []
        assert all(ans is None and meta.get("confirm_held") is True for ans, meta in out_late.values())

        # Mid-flight cancellation during batch call discards reply and holds all 5 rows.
        holder: list[object] = [None]
        model_mid = _CountingModel(cancel_holder=holder)
        with llm_choice.confirm_budget_gate(lambda: True) as gate:
            holder[0] = gate
            out_mid = llm_choice.confirm_batch(items5, model=model_mid)
        assert len(model_mid.calls) == 1
        assert all(ans is None and meta.get("confirm_held") is True for ans, meta in out_mid.values())

    def test_r8_4_batch_apis_honor_grounded_choice_precedence(self) -> None:
        """Batch APIs use is_nli_question(labels, iid) so grounded choices confirm properly."""

        class _GroundedStub(_BatchModel):
            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user, "max_tokens": max_tokens})
                if "OFFERED-LABELS" in user and "PROPOSED-LABEL" not in user:
                    return "neutral"
                return "REASON: Not supported by source.\nLABEL: none"

        stub1 = _GroundedStub()
        out1 = llm_choice.confirm_batch(
            [("part_of:X", "passage", ["Basic", "none"], "Basic")],
            model=stub1,
        )
        assert len(stub1.calls) == 1
        assert out1["part_of:X"][0] == "none"

        # Five part_of rows offering NLI words + none must route through grounded single-row ask+confirm.
        nli_plus_none = ["contradiction", "entailment", "neutral", "replacement", "none"]
        stub2 = _GroundedStub()
        items5 = [(f"part_of:{i}", f"passage {i}", nli_plus_none, None) for i in range(5)]
        out2 = llm_choice.ask_batch(
            [(iid, txt, lbls) for iid, txt, lbls, _ in items5],
            model=stub2,
        )
        # Each row does 1 Stage-1 ask + 1 Stage-2 grounded confirm = 10 calls total (never NLI batch).
        assert len(stub2.calls) == 10
        assert all(
            "PAIR_IDS" not in c["system"] and "P1:" not in c["user"]
            for c in stub2.calls
        )
        assert all(ans == "none" for ans, _meta in out2.values())

    def test_r9_3_mid_retry_cancellation_holds_entire_batch_in_confirm_and_ask_batch(
        self,
    ) -> None:
        """Cancellation while retrying a missing/invalid row holds every row in the chunk."""
        import json
        import threading

        nli_labels = ["contradiction", "entailment", "neutral", "replacement"]
        valid_entry = {"newer": "B", "kind": "contradiction", "label": "contradiction"}

        def _run_cancel_during_retry(
            *,
            mode: str,
            batch_entries: dict[str, dict],
        ) -> tuple[dict[str, tuple[str | None, dict]], dict, list[dict]]:
            entered_fallback = threading.Event()
            release_fallback = threading.Event()
            calls: list[dict] = []
            stats: dict = {}

            class _ThreadedRetryModel:
                def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                    calls.append({"system": system, "user": user, "max_tokens": max_tokens})
                    if mode == "ask_batch" and "Judge each pair independently" in user:
                        return json.dumps({
                            f"P{i}": {"label": "contradiction"} for i in range(1, 6)
                        })
                    if "For each pair, confirm or correct" in user:
                        return json.dumps(batch_entries)
                    entered_fallback.set()
                    assert release_fallback.wait(timeout=5.0), "parent did not release fallback"
                    return (
                        "REASON: incompatible.\n"
                        "NEWER: B\n"
                        "KIND: contradiction\n"
                        "LABEL: contradiction"
                    )

            model = _ThreadedRetryModel()
            result_box: list[dict[str, tuple[str | None, dict]]] = []
            err_box: list[BaseException] = []

            with llm_choice.confirm_budget_gate(lambda: True):
                if mode == "ask_batch":
                    items = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels) for i in range(1, 6)]
                    fn = llm_choice.bind_confirm_budget_context(
                        lambda: llm_choice.ask_batch(items, model=model, stats=stats)
                    )
                else:
                    items = [
                        (f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction")
                        for i in range(1, 6)
                    ]
                    fn = llm_choice.bind_confirm_budget_context(
                        lambda: llm_choice.confirm_batch(items, model=model, stats=stats)
                    )

                def _worker() -> None:
                    try:
                        result_box.append(fn())
                    except BaseException as exc:  # pragma: no cover - surfaced below
                        err_box.append(exc)

                t = threading.Thread(target=_worker)
                t.start()
                assert entered_fallback.wait(timeout=5.0), "worker did not reach fallback"
            # Context exited => gate is now cancelled before fallback completes.
            release_fallback.set()
            t.join(timeout=5.0)
            assert not t.is_alive(), "worker thread hung"
            assert not err_box, err_box
            assert len(result_box) == 1
            return result_box[0], stats, calls

        # Case 1: missing P1 in confirm_batch.
        out1, stats1, calls1 = _run_cancel_during_retry(
            mode="confirm_batch",
            batch_entries={f"P{i}": valid_entry for i in range(2, 6)},
        )
        assert len(calls1) == 2
        assert len(out1) == 5
        assert all(
            ans is None
            and meta.get("stage2_confirmed") is False
            and meta.get("confirm_held") is True
            for ans, meta in out1.values()
        ), out1
        assert stats1.get("confirm_held") == 5, stats1

        # Case 2: invalid P1 label in confirm_batch.
        entries_invalid = {f"P{i}": valid_entry for i in range(2, 6)}
        entries_invalid["P1"] = {"newer": "B", "kind": "contradiction", "label": "bogus"}
        out2, stats2, calls2 = _run_cancel_during_retry(
            mode="confirm_batch",
            batch_entries=entries_invalid,
        )
        assert len(calls2) == 2
        assert all(
            ans is None
            and meta.get("stage2_confirmed") is False
            and meta.get("confirm_held") is True
            for ans, meta in out2.values()
        ), out2
        assert stats2.get("confirm_held") == 5, stats2

        # Case 3: missing P5 (last row) in confirm_batch — P1..P4 must not commit.
        out3, stats3, calls3 = _run_cancel_during_retry(
            mode="confirm_batch",
            batch_entries={f"P{i}": valid_entry for i in range(1, 5)},
        )
        assert len(calls3) == 2
        assert all(
            ans is None
            and meta.get("stage2_confirmed") is False
            and meta.get("confirm_held") is True
            for ans, meta in out3.values()
        ), out3
        assert stats3.get("confirm_held") == 5, stats3
        assert stats3.get("confirm_overrides") == 5, stats3

        # Case 4: nested ask_batch Stage-1 proposes 5 contradictions -> Stage-2 omits P1.
        out4, stats4, calls4 = _run_cancel_during_retry(
            mode="ask_batch",
            batch_entries={f"P{i}": valid_entry for i in range(2, 6)},
        )
        assert len(calls4) == 3
        assert all(
            ans is None
            and meta.get("stage2_confirmed") is False
            and meta.get("confirm_held") is True
            for ans, meta in out4.values()
        ), out4
        assert stats4.get("confirm_held") == 5, stats4

    def test_r10_4_cancellation_statistics_match_finalized_held_results(self) -> None:
        """Finalized held counts and stats agree across multi-chunk, mixed, and retry cancels."""
        import json
        import re
        import threading

        nli_labels = ["contradiction", "entailment", "neutral", "replacement"]

        def _run_threaded(fn_factory) -> tuple[dict[str, tuple[str | None, dict]], dict, threading.Event, threading.Event]:
            entered = threading.Event()
            release = threading.Event()
            stats: dict = {}
            out_box: list[dict[str, tuple[str | None, dict]]] = []
            err_box: list[BaseException] = []
            with llm_choice.confirm_budget_gate(lambda: True):
                fn = llm_choice.bind_confirm_budget_context(fn_factory(entered, release, stats))

                def _worker() -> None:
                    try:
                        out_box.append(fn())
                    except BaseException as exc:  # pragma: no cover
                        err_box.append(exc)

                t = threading.Thread(target=_worker)
                t.start()
                assert entered.wait(timeout=5.0), "worker did not reach cancellation point"
            release.set()
            t.join(timeout=5.0)
            assert not t.is_alive(), "worker thread hung"
            assert not err_box, err_box
            assert len(out_box) == 1
            return out_box[0], stats, entered, release

        # 1. 16 NLI rows in confirm_batch; chunk 1 (8 rows) succeeds, chunk 2 (8 rows) cancels.
        def _case1(entered, release, stats):
            batch_no = 0

            class _M:
                def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                    nonlocal batch_no
                    batch_no += 1
                    ids = re.findall(r"\[P(\d+)\]", user)
                    if batch_no == 2:
                        entered.set()
                        assert release.wait(timeout=5.0)
                    return json.dumps({
                        f"P{i}": {"newer": "B", "kind": "contradiction", "label": "contradiction"}
                        for i in ids
                    })

            items = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(16)]
            return lambda: llm_choice.confirm_batch(items, model=_M(), stats=stats)

        out1, stats1, _, _ = _run_threaded(_case1)
        assert len(out1) == 16 and all(a is None and m.get("confirm_held") is True for a, m in out1.values())
        assert stats1.get("confirm_held") == 16 and stats1.get("confirm_overrides") == 16
        assert int(stats1.get("confirm_calls") or 0) == 2

        # 2. Nested ask_batch on 16 NLI rows; Stage-2 chunk 2 cancels.
        def _case2(entered, release, stats):
            c2_no = 0

            class _M:
                def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                    nonlocal c2_no
                    ids = re.findall(r"\[P(\d+)\]", user)
                    if "Judge each pair independently" in user:
                        return json.dumps({f"P{i}": {"label": "contradiction"} for i in ids})
                    c2_no += 1
                    if c2_no == 2:
                        entered.set()
                        assert release.wait(timeout=5.0)
                    return json.dumps({
                        f"P{i}": {"newer": "B", "kind": "contradiction", "label": "contradiction"}
                        for i in ids
                    })

            items = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels) for i in range(16)]
            return lambda: llm_choice.ask_batch(items, model=_M(), stats=stats)

        out2, stats2, _, _ = _run_threaded(_case2)
        assert len(out2) == 16 and all(a is None and m.get("confirm_held") is True for a, m in out2.values())
        assert stats2.get("confirm_held") == 16 and stats2.get("confirm_overrides") == 16
        assert int(stats2.get("confirm_calls") or 0) == 2

        # 3. 5 NLI rows + 2 grounded choices in confirm_batch; grounded confirm, NLI cancels.
        def _case3(entered, release, stats):
            class _M:
                def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                    if "For each pair, confirm or correct" in user:
                        entered.set()
                        assert release.wait(timeout=5.0)
                        return json.dumps({
                            f"P{i}": {"newer": "B", "kind": "contradiction", "label": "contradiction"}
                            for i in range(1, 6)
                        })
                    return "REASON: Supported.\nLABEL: Basic"

            items = [
                ("part_of:0", "Basic includes SSO.", ["Basic", "none"], "Basic"),
                ("part_of:1", "Basic includes API.", ["Basic", "none"], "Basic"),
                *[(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(5)],
            ]
            return lambda: llm_choice.confirm_batch(items, model=_M(), stats=stats)

        out3, stats3, _, _ = _run_threaded(_case3)
        assert len(out3) == 7 and all(a is None and m.get("confirm_held") is True for a, m in out3.values())
        assert stats3.get("confirm_held") == 7 and stats3.get("confirm_overrides") == 7
        assert int(stats3.get("confirm_calls") or 0) == 3

        # 4. 5 NLI rows with 2 missing entries (P1, P2); retry 1 confirms, retry 2 cancels.
        def _case4(entered, release, stats):
            retries = 0

            class _M:
                def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                    nonlocal retries
                    if "For each pair, confirm or correct" in user:
                        return json.dumps({
                            f"P{i}": {"newer": "B", "kind": "contradiction", "label": "contradiction"}
                            for i in range(3, 6)
                        })
                    retries += 1
                    if retries == 2:
                        entered.set()
                        assert release.wait(timeout=5.0)
                    return "REASON: incompatible.\nNEWER: B\nKIND: contradiction\nLABEL: contradiction"

            items = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(5)]
            return lambda: llm_choice.confirm_batch(items, model=_M(), stats=stats)

        out4, stats4, _, _ = _run_threaded(_case4)
        assert len(out4) == 5 and all(a is None and m.get("confirm_held") is True for a, m in out4.values())
        assert stats4.get("confirm_held") == 5 and stats4.get("confirm_overrides") == 5
        assert int(stats4.get("confirm_calls") or 0) == 3

    def test_r11_5_budget_exhaustion_and_post_exhaustion_cancel_stats_match_outermost(
        self,
    ) -> None:
        """Timeout exhaustion and post-exhaustion cancel record matching outermost counters."""
        import json
        import re
        import threading

        nli_labels = ["contradiction", "entailment", "neutral", "replacement"]

        class _TimeoutConfirmModel:
            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                if "Judge each pair independently" in user:
                    ids = re.findall(r"\[P(\d+)\]", user)
                    return json.dumps({f"P{i}": {"label": "contradiction"} for i in ids})
                raise TimeoutError("confirm budget exhausted")

        # 1. Direct confirm_batch with 16 mutating NLI proposals.
        s1: dict = {}
        items16 = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels, "contradiction") for i in range(16)]
        out1 = llm_choice.confirm_batch(items16, model=_TimeoutConfirmModel(), stats=s1)
        assert len(out1) == 16 and all(
            a is None and m.get("budget_exhausted") is True and m.get("confirm_held") is True
            for a, m in out1.values()
        )
        assert s1.get("confirm_held") == 16 and s1.get("confirm_overrides") == 16

        # 2. Nested ask_batch with 16 mutating NLI proposals.
        s2: dict = {}
        ask16 = [(f"nli:{i}", f"A{i}\nB{i}", nli_labels) for i in range(16)]
        out2 = llm_choice.ask_batch(ask16, model=_TimeoutConfirmModel(), stats=s2)
        assert len(out2) == 16 and all(
            a is None and m.get("budget_exhausted") is True and m.get("confirm_held") is True
            for a, m in out2.values()
        )
        assert s2.get("confirm_held") == 16 and s2.get("confirm_overrides") == 16

        # 3. Real-thread cancellation after budget_exhausted_calls is recorded (before finalization).
        def _run_cancel_after_exhaustion(fn_factory, model, items, *, check_outcomes: bool) -> tuple[dict, dict]:
            recorded = threading.Event()
            release = threading.Event()
            out_box: list[dict] = []
            err_box: list[BaseException] = []

            class _SyncOnExhaustStats(dict):
                def __setitem__(self, key: str, value: object) -> None:
                    super().__setitem__(key, value)
                    if key == "budget_exhausted_calls":
                        recorded.set()
                        assert release.wait(timeout=5.0)

            sync_stats = _SyncOnExhaustStats()
            with llm_choice.confirm_budget_gate(lambda: True):
                fn = llm_choice.bind_confirm_budget_context(
                    lambda: fn_factory(items, model=model, stats=sync_stats)
                )

                def _worker() -> None:
                    try:
                        out_box.append(fn())
                    except BaseException as exc:  # pragma: no cover
                        err_box.append(exc)

                t = threading.Thread(target=_worker)
                t.start()
                assert recorded.wait(timeout=5.0)
            release.set()
            t.join(timeout=5.0)
            assert not t.is_alive() and not err_box and len(out_box) == 1
            res = out_box[0]
            assert len(res) == 16
            assert sync_stats.get("budget_exhausted_calls") == 1
            if check_outcomes:
                assert all(
                    a is None
                    and m.get("confirm_held") is True
                    and m.get("budget_exhausted") is True
                    for a, m in res.values()
                )
                assert sync_stats.get("confirm_held") == 16
                assert sync_stats.get("confirm_overrides") == 16
            else:
                assert all(
                    a is None and m.get("budget_exhausted") is True
                    for a, m in res.values()
                )
            return res, sync_stats

        _run_cancel_after_exhaustion(
            llm_choice.confirm_batch, _TimeoutConfirmModel(), items16, check_outcomes=True
        )

        # 4. Nested ask_batch Stage-2 timeout + cancel-after-exhaustion.
        _run_cancel_after_exhaustion(
            llm_choice.ask_batch, _TimeoutConfirmModel(), ask16, check_outcomes=True
        )

        # 5. ask_batch Stage-1 timeout + cancel-after-exhaustion.
        class _Stage1TimeoutModel:
            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                raise TimeoutError("stage1 budget exhausted")

        _run_cancel_after_exhaustion(
            llm_choice.ask_batch, _Stage1TimeoutModel(), ask16, check_outcomes=False
        )
