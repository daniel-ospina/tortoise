#!/usr/bin/env python3
"""``#17491`` (AD-2) — public benchmark for the Stage-1 NLI triage funnel.

Measures the three-stage funnel (calibrated Stage-1 gate → batched Stage-2
triage/confirm) against the pre-Stage-1 single-pair escalation baseline on:

1. a deterministic **500-pair multi-source messy fixture** with four ground-truth
   classes (neutral / entailment / contradiction / replacement): call
   reduction, contradiction+supersession F1, false-NAND count, and token cost
   priced from the committed rate table (``tortoise.token_rates``), projected
   to a power-workspace scenario (2,500 captures/month × 20 candidate pairs =
   50,000 pairs/month);
2. the public **131-row real-capture NAND audit corpus**
   (``docs/evidence/14911-nand-audit/nand-classification.json``): route counts by
   audit class and false-NAND count, proving the deterministic fallback never
   turns a spurious pair into a NAND.

The proprietary ``evals/claim-relations`` suite moved to the private
``premise-labs`` repository (#16910), so this tool is the public, reproducible
proxy for the same mechanism. It imports the production ``triage_pairs``,
``llm_choice.as_escalate`` and ``stage1_nli_gate`` code paths — nothing here
re-implements a rung or a verdict.

Usage::

    uv run python tools/stage1_funnel_benchmark.py
    uv run python tools/stage1_funnel_benchmark.py --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tortoise import connection_dispatch as cd  # noqa: E402
from tortoise import llm_choice  # noqa: E402
from tortoise.connection_dispatch import triage_pairs  # noqa: E402
from tortoise.stage1_nli_gate import build_stage1_gate  # noqa: E402
from tortoise.token_rates import price_tokens  # noqa: E402

AUDIT = REPO / "docs" / "evidence" / "14911-nand-audit" / "nand-classification.json"

#: Power-workspace projection scenario (stated, not hidden):
#: 2,500 captures/month × 20 candidate pairs per capture = 50,000 pairs/month.
#: The 500-pair fixture is scaled ×100.
POWER_CAPTURES_PER_MONTH = 2500
POWER_PAIRS_PER_CAPTURE = 20
FIXTURE_PAIRS = 500
MONTHLY_SCALE = (
    POWER_CAPTURES_PER_MONTH * POWER_PAIRS_PER_CAPTURE / FIXTURE_PAIRS
)
TARGET_MONTHLY_COGS_USD = 2.50


def _sheet_ids(system: str, user: str) -> list[str]:
    return sorted(set(re.findall(r"\[P(\d+)\]", user)), key=int)


def _pairs_in_prompt(user: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for block in re.split(r"\[P\d+\]", user)[1:]:
        a = re.search(r"^\s*A:\s*(.+)$", block, re.M)
        b = re.search(r"^\s*B:\s*(.+)$", block, re.M)
        if a and b:
            out.append((a.group(1).strip(), b.group(1).strip()))
    return out


class ScriptedBatchModel:
    """Answers Stage-1/Stage-2 prompts from a fixture label lookup with
    realistic per-call token accounting."""

    model = "deepseek-v4-flash"
    last_cost_usd = None
    last_route = "deepseek"
    last_prompt_tokens = 0
    last_completion_tokens = 0
    last_cache_hit_tokens = 0

    def __init__(self, labels: dict[tuple[str, str], str]):
        self.labels = labels
        self.calls: list[dict] = []

    def _label_for(self, a: str, b: str) -> str:
        return (self.labels.get((a, b))
                or self.labels.get((b, a))
                or "neutral")

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        is_batch = "BATCH" in system
        pair_count = len(_sheet_ids(system, user)) if is_batch else 1
        self.calls.append({"system": system, "user": user,
                           "max_tokens": max_tokens, "batch": is_batch})
        self.last_prompt_tokens = 320 + pair_count * 160
        self.last_completion_tokens = (40 + pair_count * 14
                                        if is_batch else 12)
        self.last_cache_hit_tokens = 0
        pairs = _pairs_in_prompt(user)
        if is_batch:
            ids = _sheet_ids(system, user)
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
        a_re = re.search(r"^\s*A:\s*(.+)$", user, re.M)
        b_re = re.search(r"^\s*B:\s*(.+)$", user, re.M)
        a = pairs[0][0] if pairs else (a_re.group(1).strip() if a_re else "")
        b = pairs[0][1] if pairs else (b_re.group(1).strip() if b_re else "")
        label = self._label_for(a, b)
        if ("checking a proposed graph write" in system
                or "checking proposed graph writes" in system):
            newer = "B" if label == "replacement" else "NONE"
            kind = "explicit_reversal" if label == "replacement" else "none"
            return (f"REASON: scripted.\nNEWER: {newer}\nKIND: {kind}\n"
                    f"LABEL: {label}")
        return label


def _scope(a: str, b: str, *, source_a: str, source_b: str, label: str,
           idx: int) -> dict:
    ta = frozenset(cd._content_tokens(a))
    tb = frozenset(cd._content_tokens(b))
    common = ta & tb
    return {
        "subject": ["metric"],
        "assertions": [
            {"index": idx, "section": "points", "content": a,
             "tokens": ta, "token_seq": tuple(cd._content_tokens(a)),
             "names": frozenset({"metric"}), "source_ref": source_a,
             "answer": frozenset(ta - common - cd.ANSWER_FILLER)},
            {"index": idx + 1, "section": "points", "content": b,
             "tokens": tb, "token_seq": tuple(cd._content_tokens(b)),
             "names": frozenset({"metric"}), "source_ref": source_b,
             "answer": frozenset(tb - common - cd.ANSWER_FILLER)},
        ],
        "_label": label,
    }


def build_messy_fixture(n_pairs: int = FIXTURE_PAIRS) -> list[dict]:
    scopes: list[dict] = []
    for i in range(n_pairs):
        bucket = i % 10
        src_a = f"doc-{i % 4}"
        src_b = f"doc-{(i + 1) % 4}"
        idx = i * 2
        if bucket in (0, 1, 2, 3, 4):
            scopes.append(_scope(
                f"metric {i} uses database cluster alpha{i} in region {i % 3}.",
                f"metric {i} has a documented owner team beta{i}.",
                source_a=src_a, source_b=src_b, label="neutral", idx=idx))
        elif bucket == 5:
            scopes.append(_scope(
                f"Account {i} customers churn because onboarding is slow.",
                f"The account {i} customers churn because onboarding is slow.",
                source_a=src_a, source_b=src_b, label="entailment", idx=idx))
        elif bucket == 6:
            scopes.append(_scope(
                f"Service {i} is enabled for all accounts.",
                f"Service {i} is not enabled for any account.",
                source_a=src_a, source_b=src_b, label="contradiction", idx=idx))
        elif bucket == 7:
            scopes.append(_scope(
                f"The quota for workspace {i} is {i}00 seats.",
                f"The quota for workspace {i} is {i}50 seats.",
                source_a=src_a, source_b=src_b, label="contradiction", idx=idx))
        elif bucket == 8:
            scopes.append(_scope(
                f"The office for team {i} is in Lisbon.",
                f"The office for team {i} has moved to Porto.",
                source_a=src_a, source_b=src_a, label="replacement", idx=idx))
        else:
            scopes.append(_scope(
                f"Release {i} lists module mod{i} as optional.",
                f"Release {i} documents module mod{i} in the changelog.",
                source_a=src_a, source_b=src_b, label="neutral", idx=idx))
    return scopes


def _score(verdicts: list[dict], scopes: list[dict]) -> dict:
    tp = fp = fn = false_nand = 0
    for verdict, scope in zip(verdicts, scopes, strict=True):
        want = scope["_label"]
        got = str(verdict.get("verdict") or "")
        if want in ("contradiction", "replacement"):
            hit = (got in (cd.NLI_CONTRADICTION, "constraint")
                   if want == "contradiction" else got == "supersedes")
            if hit:
                tp += 1
            elif got in (cd.NLI_NEUTRAL, cd.NLI_ENTAILMENT):
                fn += 1
        elif got in (cd.NLI_CONTRADICTION, "constraint", "supersedes"):
            fp += 1
            if got in (cd.NLI_CONTRADICTION, "constraint"):
                false_nand += 1
    f1 = 1.0 if tp + fp + fn == 0 else 2 * tp / (2 * tp + fp + fn)
    return {"tp": tp, "fp": fp, "fn": fn, "f1": round(f1, 4),
            "false_nand": false_nand}


def run_fixture_benchmark(n_pairs: int = FIXTURE_PAIRS) -> dict:
    scopes = build_messy_fixture(n_pairs)
    labels = {
        (s["assertions"][0]["content"], s["assertions"][1]["content"]):
            s["_label"]
        for s in scopes
    }
    baseline_calls = 0
    baseline_verdicts: list[dict] = []
    for scope in scopes:
        a, b = (s["content"] for s in scope["assertions"])
        want = labels[(a, b)]
        baseline_calls += 1
        if want in ("contradiction", "replacement"):
            baseline_calls += 1
        baseline_verdicts.append({"verdict": (
            cd.NLI_CONTRADICTION if want == "contradiction"
            else ("supersedes" if want == "replacement" else cd.NLI_NEUTRAL))})

    model = ScriptedBatchModel(labels)
    esc_stats: dict = {}
    escalate = llm_choice.as_escalate(model=model, stats=esc_stats)
    gate = build_stage1_gate(backend="deterministic")
    funnel_verdicts: list[dict] = []
    stage1_auto = 0
    stage1_escalated = 0
    for start in range(0, len(scopes), 20):
        chunk = scopes[start:start + 20]
        verdicts, stats = triage_pairs(
            chunk, escalate=escalate, constraints=[], stage1=gate)
        funnel_verdicts.extend(verdicts)
        stage1_auto += int(stats.get("stage1_auto_pass") or 0)
        stage1_escalated += int(stats.get("stage1_escalated") or 0)

    funnel_calls = len(model.calls)
    baseline_score = _score(baseline_verdicts, scopes)
    funnel_score = _score(funnel_verdicts, scopes)
    usd, _entry = price_tokens(
        "deepseek", "deepseek-v4-flash",
        prompt_tokens=int(esc_stats.get("input_tokens") or 0),
        completion_tokens=int(esc_stats.get("output_tokens") or 0),
        cache_hit_tokens=0)
    assert usd is not None
    return {
        "pairs": len(scopes),
        "baseline_calls": baseline_calls,
        "funnel_calls": funnel_calls,
        "call_reduction": round(1.0 - funnel_calls / baseline_calls, 4),
        "stage1_auto_pass": stage1_auto,
        "stage1_escalated": stage1_escalated,
        "baseline": baseline_score,
        "funnel": funnel_score,
        "funnel_input_tokens": int(esc_stats.get("input_tokens") or 0),
        "funnel_output_tokens": int(esc_stats.get("output_tokens") or 0),
        "cost_usd_per_fixture": round(usd, 6),
        "monthly_scale": MONTHLY_SCALE,
        "projected_monthly_cogs_usd": round(usd * MONTHLY_SCALE, 4),
        "target_monthly_cogs_usd": TARGET_MONTHLY_COGS_USD,
    }


def run_audit_replay() -> dict:
    """Route the 131-row public audit corpus through the deterministic gate."""
    rows = json.loads(AUDIT.read_text())["operators"]
    gate = build_stage1_gate(backend="deterministic")

    def stub_escalate(_iid: str, _text: str, _offered):
        # On the counted population the armed llm-escalate baseline resolved
        # every pair to neutral/held and wrote 0 NANDs (#15629); this stub
        # mirrors that baseline so a false NAND can only come from the gate.
        return "neutral"

    by_class: dict[str, Counter] = {}
    false_nand = 0
    for row in rows:
        subjects = [str(s) for s in (row.get("subject") or ())]
        batch = {
            "points": [
                {"content": str(row["a"]),
                 "about_entities": subjects or ["«»"], "source_ref": "capture"},
                {"content": str(row["b"]),
                 "about_entities": subjects or ["«»"], "source_ref": "capture"},
            ],
            "events": [],
            "entities": [{"name": n, "kind": ""} for n in subjects]
            or [{"name": "«»", "kind": ""}],
            "operators": [], "relations": [],
        }
        scopes = cd.nand_candidates(batch, batch["entities"], constraints=[])
        if not scopes:
            continue
        verdicts, stats = triage_pairs(
            scopes, escalate=stub_escalate, constraints=[], stage1=gate)
        verdict = verdicts[0] if verdicts else {}
        cls = str(row.get("class") or "")
        bucket = by_class.setdefault(cls, Counter())
        bucket["pairs"] += 1
        if stats.get("stage1_auto_pass"):
            bucket["auto_pass"] += 1
        elif stats.get("stage1_proposed"):
            bucket["propose"] += 1
        else:
            bucket["escalated"] += 1
        if cd.writes_nand(verdict):
            bucket["written_nand"] += 1
            if cls != "d":
                false_nand += 1
    return {
        "rows": len(rows),
        "by_class": {k: dict(v) for k, v in sorted(by_class.items())},
        "false_nand": false_nand,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    fixture = run_fixture_benchmark()
    audit = run_audit_replay()
    result = {"fixture": fixture, "audit": audit}
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    f = fixture
    print(f"# {f['pairs']} pair multi-source messy fixture")
    print(f"baseline calls: {f['baseline_calls']}  funnel calls: "
          f"{f['funnel_calls']}  reduction: {f['call_reduction'] * 100:.1f}%")
    print(f"stage1 auto-pass: {f['stage1_auto_pass']}  "
          f"escalated: {f['stage1_escalated']}")
    print(f"baseline F1: {f['baseline']['f1']}  funnel F1: "
          f"{f['funnel']['f1']}  false-NAND baseline/funnel: "
          f"{f['baseline']['false_nand']}/{f['funnel']['false_nand']}")
    print(f"funnel tokens: in={f['funnel_input_tokens']} "
          f"out={f['funnel_output_tokens']}  "
          f"cost=${f['cost_usd_per_fixture']:.5f}/{f['pairs']} pairs")
    print(f"projected monthly COGS ({POWER_CAPTURES_PER_MONTH} captures × "
          f"{POWER_PAIRS_PER_CAPTURE} pairs = "
          f"{int(POWER_CAPTURES_PER_MONTH * POWER_PAIRS_PER_CAPTURE)} pairs): "
          f"${f['projected_monthly_cogs_usd']:.2f}/mo "
          f"(target <= ${TARGET_MONTHLY_COGS_USD:.2f})")
    print(f"\n# {audit['rows']} row public NAND audit corpus")
    for cls, counts in audit["by_class"].items():
        print(f"class {cls}: {counts}")
    print(f"false NAND: {audit['false_nand']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
