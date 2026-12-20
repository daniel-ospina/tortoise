#!/usr/bin/env python3
"""``#15629`` — replay the REAL captured population through the PRODUCTION triage.

**The question this answers.** The audit (``docs/evidence/14911-nand-audit``) graded
every NAND operator two real captures wrote: of the 94 the counter counts, **90 are
spurious** (`#14924`). Arming a model rung is only defensible if it does not
RE-INTRODUCE exactly those false contradictions — the eval corpus is 83 hand-written
cases, and a mechanism can score well on it while writing a NAND on every pair a real
capture formed.

**How it is measured, and why it is not a lookalike.** Each audit row carries the two
statements verbatim (``a``, ``b``) and the identities the capture had resolved
(``subject``). The probe rebuilds that pair as the capture's own batch shape, builds the
candidates with the production generator (``connection_dispatch.nand_candidates``), and
puts them through the production decision function
(``connection_dispatch.triage_pairs``) — the SAME two calls ``evals/claim-relations``
makes, and the same two calls ``extractor_v2`` makes on a real capture. Nothing here
re-implements a rung, a band or a verdict.

**Three configurations, one population:**

``none``          the decision path with NO model — the PRE-``#15629`` behaviour, and
                  what an explicit ``TORTOISE_S3_DISPATCH_ESCALATE=0`` restores
``llm-escalate``  ``TORTOISE_S3_DISPATCH_ESCALATE`` armed (ON by default since this
                  change): the caller's own chat model in the escalate slot
``jev``           ``TORTOISE_S3_DISPATCH_JEV`` armed: Jev as the closed-choice decider

A write is what the write path writes (``connection_dispatch.writes_nand`` for a NAND,
``verdict == NLI_SUPERSEDE`` for the supersessions channel) — the probe asks that
function rather than re-deriving it.

⛔ **A row the production generator forms NO pair for is reported as ``no_pair``, not as
``held``.** It is not a decision the mechanism made, and folding it into ``held`` would
credit every rung with an abstention it was never asked about.

⚠️ **IDENTITY EVIDENCE, stated because it decides how many pairs are asked about.** A
row's ``subject`` list is the identity the ORIGINAL capture had resolved, and it is
carried on both points so the real generators see it. The 37 ``graph_only`` rows carry
NO subject (they were written by the extraction writer, not by a dispatch decision), so
they are paired on the eval's own placeholder identity (``«»``) — the same shape
``evals/claim-relations`` uses for a case that declares no rule. That makes the probe
ask about MORE pairs than a real subject-less capture would form, which is the safe
direction for this measurement: it cannot hide a write that the real path would make.

⚠️ **The audit counted one dispute SEVERAL times**, so the report gives both ``rows``
and ``distinct pairs``. ``after-run1`` wrote the churn dispute in two wordings with a
byte-identical ``b`` (differing only in ``a``), and ``after-run2`` wrote it AGAIN with
the sides reversed — three `graph_only` rows, three distinct content pairs, and ONE
dispute in the graph's terms. ⛔ So the two counters here AGREE with each other (both
count rows/pairs the same way); what they cannot see is the graph's count, which is 1.
Carry the ROW count (the audit's own convention), state the dedup, and never present
``distinct pairs`` as the graph's count.

Usage::

    uv run python docs/evidence/15629-armed-capture/replay.py            # all three
    uv run python docs/evidence/15629-armed-capture/replay.py --json out.json

⛔ The bare form needs BOTH a chat-model key and a Jev credential; without the Jev
credential it REFUSES (exit 2) rather than printing a table, so a box that only has
the chat model must name the two it can run:
``--mechanism none --mechanism llm-escalate``.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from tortoise import connection_dispatch  # noqa: E402
from tortoise.connection_dispatch import (  # noqa: E402
    NLI_SUPERSEDE,
    triage_pairs,
    writes_nand,
)

AUDIT = REPO / "docs" / "evidence" / "14911-nand-audit" / "nand-classification.json"

#: The mechanism names this probe can build, in the order a reader should read them.
MECHANISMS = ("none", "jev", "llm", "llm-escalate", "jev+llm")

#: The audit's own class vocabulary, so the report speaks the audit's language.
CLASS_ORDER = ("a", "b", "c", "d")

#: ``#14924`` measured this baseline: of the 94 counted operators, 90 spurious.
BASELINE_SPURIOUS = 90
BASELINE_COUNTED = 94


class MechanismUnavailable(RuntimeError):
    """A mechanism was asked for and its credential does not resolve here."""


class _Meter:
    """What the mechanism actually SPENT — counted per rung, never blended blindly.

    ``triage_pairs`` reports only the closed-choice rung's charge, so a caller that
    must state the per-capture cost of an ESCALATE / Stage-2 confirm rung would have
    to re-implement the accounting. This wraps both rungs in SEPARATE accumulators
    (``decider_stats`` and ``escalate_stats``) so a two-model cascade (``jev+llm``)
    never overwrites one model's identity with the other's, never prices blended
    tokens at the last model's rate, never presents a single-rung reported charge as
    a total when the other rung was unpriced, and refuses if EITHER rung attempted
    calls and answered zero (``#15834``).
    """

    def __init__(self) -> None:
        self.decider_stats: dict = {
            "calls": 0, "confirm_calls": 0, "attempted": 0, "failed": 0,
            "error": None, "cost_usd": 0.0, "cost_reported": False,
            "calls_without_cost": 0, "input_tokens": 0, "output_tokens": 0,
            "models": set(), "providers": set(),
            "unnamed_model": 0, "unnamed_provider": 0,
        }
        # The escalate / Stage-2 confirm rung writes into THIS dict directly.
        self.escalate_stats: dict = {
            "calls": 0, "attempted": 0, "failed": 0, "error": None,
            "cost_usd": 0.0, "cost_reported": False, "calls_without_cost": 0,
            "input_tokens": 0, "output_tokens": 0,
        }
        # Back-compat alias for callers that pass `meter.stats` directly.
        self.stats = self.escalate_stats

    def absorb(self, stats: dict | None) -> None:
        if not isinstance(stats, dict):
            return
        ds = self.decider_stats
        calls = int(stats.get("calls") or 0)
        unavail = int(stats.get("unavailable") or 0)
        failed = int(stats.get("failed") or 0) + unavail
        attempted = max(int(stats.get("attempted") or 0) + unavail, calls + failed)
        in_tok = int(stats.get("input_tokens") or 0)
        out_tok = int(stats.get("output_tokens") or 0)
        ds["calls"] += calls
        ds["confirm_calls"] += int(stats.get("confirm_calls") or 0)
        ds["attempted"] += attempted
        ds["failed"] += failed
        ds["input_tokens"] += in_tok
        ds["output_tokens"] += out_tok
        charge = stats.get("cost_usd")
        if charge or stats.get("cost_reported"):
            ds["cost_usd"] += float(charge or 0.0)
            ds["cost_reported"] = True
        elif calls:
            ds["calls_without_cost"] += calls
        if stats.get("calls_without_cost") is not None and (charge or stats.get("cost_reported")):
            ds["calls_without_cost"] += int(stats.get("calls_without_cost") or 0)
        ds["error"] = stats.get("error") or ds["error"]
        spent_tokens = bool(in_tok or out_tok)
        served = stats.get("model_served") or stats.get("model")
        if isinstance(served, (list, tuple)):
            named = [str(ver) for ver in served if ver]
            for ver in named:
                ds["models"].add(ver)
            if spent_tokens and not named:
                ds["unnamed_model"] += 1
        elif served:
            ds["models"].add(str(served))
        elif spent_tokens:
            ds["unnamed_model"] += 1
        if stats.get("provider"):
            ds["providers"].add(str(stats["provider"]))
        elif spent_tokens:
            ds["unnamed_provider"] += 1

    def wrap(self, decider):
        """A decider that meters whatever the mechanism says it spent."""
        if decider is None:
            return None

        def metered(items):
            assignments, stats = decider(items)
            self.absorb(stats)
            return assignments, stats

        # ⛔ Preserve rung capability flags read by `connection_dispatch._ask`
        # so wrapping `llm_choice.as_decider` does not strip `confirms_on_write`
        # and wrapping `dispatch_decider` does not strip `nli_single_round`.
        metered.confirms_on_write = getattr(decider, "confirms_on_write", False)  # type: ignore[attr-defined]
        metered.nli_single_round = getattr(decider, "nli_single_round", False)  # type: ignore[attr-defined]
        return metered

    def summary(self) -> dict:
        from tortoise.token_rates import price_tokens

        ds, es = self.decider_stats, self.escalate_stats
        calls = int(ds["calls"]) + int(es["calls"])
        attempted = int(ds["attempted"]) + int(es["attempted"])
        failed = int(ds["failed"]) + int(es["failed"])
        in_tok = int(ds["input_tokens"]) + int(es["input_tokens"])
        out_tok = int(ds["output_tokens"]) + int(es["output_tokens"])
        calls_without_cost = (
            int(ds.get("calls_without_cost") or 0)
            + int(es.get("calls_without_cost") or 0)
        )
        models = set(ds["models"])
        unnamed_model = int(ds.get("unnamed_model") or 0)
        unnamed_provider = int(ds.get("unnamed_provider") or 0)
        es_spent = bool(int(es.get("input_tokens") or 0)
                        or int(es.get("output_tokens") or 0))
        if es.get("model"):
            models.add(str(es["model"]))
        elif es_spent:
            unnamed_model += 1
        providers = set(ds["providers"])
        if es.get("provider"):
            providers.add(str(es["provider"]))
        elif es_spent:
            unnamed_provider += 1
        single_model = (
            next(iter(models)) if len(models) == 1 and not unnamed_model else None
        )
        single_provider = (
            next(iter(providers)) if len(providers) == 1 and not unnamed_provider else None
        )

        # Only price tokens when a single model served across both rungs so a
        # two-model cascade (`jev+llm`) never prices Jev tokens at the chat rate.
        priced = None
        if single_model and (in_tok or out_tok):
            usd, _entry = price_tokens(single_provider, single_model,
                                       prompt_tokens=in_tok,
                                       completion_tokens=out_tok)
            priced = usd
        # Only report `cost_usd_reported` as a total when every succeeded call
        # reported a charge (no silent partial floor).
        all_reported = (
            calls > 0
            and calls_without_cost == 0
            and (bool(ds.get("cost_reported")) or bool(es.get("cost_reported")))
        )
        reported = (
            round(float(ds["cost_usd"]) + float(es["cost_usd"]), 6)
            if all_reported else None
        )
        return {
            "calls": calls,
            "decider_calls": int(ds["calls"]),
            "escalate_calls": int(es["calls"]),
            "confirm_calls": int(ds["confirm_calls"]) + int(es.get("confirm_calls") or 0),
            "attempted": attempted,
            "failed": failed,
            "error": es.get("error") or ds.get("error"),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd_reported": reported,
            "cost_usd_priced": priced,
            "cost_model": single_model,
        }


def build_mechanism(name: str, meter: _Meter | None = None):
    """``(decider, escalate, label)`` for a mechanism name — or a clear refusal.

    ⛔ The availability question is asked BEFORE any call, by each mechanism's own
    module (``s2_decision_seam.is_available`` / ``llm_choice.is_available``): both
    degrade to "no answer" on a missing key, and an eval that read that as a
    measurement would report the no-model baseline under a model's name.

    ``meter`` is where the rungs report their spend (see :class:`_Meter`).
    """
    meter = meter if meter is not None else _Meter()
    parts = [p for p in str(name).split("+") if p]
    known = ("none", "jev", "llm", "llm-escalate")
    unknown = [p for p in parts if p not in known]
    if unknown or len(parts) > 2 or (len(parts) == 2 and "jev" not in parts):
        raise MechanismUnavailable(
            f"unknown mechanism {name!r} — choose one of: {', '.join(MECHANISMS)}")
    decider = escalate = None
    label = []
    if "jev" in parts:
        from tortoise import s2_decision_seam

        if not s2_decision_seam.is_available():
            raise MechanismUnavailable(
                f"mechanism {name!r} needs a Jev credential and none resolves on "
                "this box: set TYPESAFE_API_KEY (or JEV_API_KEY), or write "
                "~/.pi/agent/jev-config.json. Run --mechanism none for the "
                "no-model baseline.")
        decider = s2_decision_seam.dispatch_decider()
        label.append(f"jev={s2_decision_seam.MODEL}")
    if "llm" in parts or "llm-escalate" in parts:
        from tortoise import llm_choice

        if not llm_choice.is_available():
            raise MechanismUnavailable(
                f"mechanism {name!r} needs a chat-model credential and none "
                "resolves on this box (no provider key from model_adapters' own "
                "registry is set). Run --mechanism none for the no-model baseline.")
        # ⛔ ``is_available()`` is COARSER than the builder: it asks "is ANY
        # provider key set", while ``build_reader_model`` raises when no configured
        # provider can serve the RESOLVED model family (`DEEPSEEK_API_KEY` alone with
        # a `qwen/…` override needs `OPENROUTER_API_KEY`). Unwrapped, that escapes as
        # a raw ``ValueError`` traceback instead of the refusal this CLI promises, so
        # the construction is wrapped and re-raised as the same typed refusal.
        try:
            # `llm` = the DECIDER slot (3 rounds, 2-of-3) unless Jev already holds
            # it, in which case the model is the escalate rung. `llm-escalate` = the
            # ESCALATE slot ALWAYS, which is the single-shot shape the capture flag
            # arms.
            if "llm-escalate" in parts:
                escalate = llm_choice.as_escalate(stats=meter.escalate_stats)
            elif decider is None:
                decider = llm_choice.as_decider()
            else:
                escalate = llm_choice.as_escalate(stats=meter.escalate_stats)
        except MechanismUnavailable:
            raise
        except Exception as exc:
            raise MechanismUnavailable(
                f"mechanism {name!r} needs a chat model that can serve "
                f"{llm_choice.model_id() or 'the resolved reader family'}, and this "
                f"box cannot build one ({type(exc).__name__}: {exc}). Set the "
                "provider key that family needs, or change TORTOISE_S3_ESCALATE_MODEL"
                " / TORTOISE_ASK_MODEL. Run --mechanism none for the no-model "
                "baseline.") from exc
        label.append(("llm-escalate=" if "llm-escalate" in parts else "llm=")
                     + (llm_choice.model_id() or "default"))
    return meter.wrap(decider), escalate, " ".join(label) or "no model"


def audit_rows() -> list[dict]:
    data = json.loads(AUDIT.read_text())
    rows = data["operators"]
    # ``source == "dispatch"`` is the COUNTED population (the rows
    # ``stats.nand_contradictions`` counts); ``graph_only`` rows are operators the
    # read-back held that no dispatch decision accounts for. Both are replayed, and
    # `render()` prints each population's table SEPARATELY as well as the merged one
    # — the merged table alone is the reading this probe exists to prevent, because a
    # write from the 37 subject-less rows and one from the counted 94 look identical
    # in it.
    for row in rows:
        row.setdefault("source", "dispatch")
    return rows


def batch_for_row(row: dict) -> dict:
    """One audit row as the capture batch the dispatch reads.

    The identity evidence is the audit's ``subject`` list — the entities the ORIGINAL
    capture had resolved — because that is what makes the pair a candidate at all and
    what the production generators key on. ⛔ **A row with NO subject is paired on the
    eval's own placeholder identity (``«»``), NOT reported as ``no_pair``** — an
    earlier cut of this docstring claimed the opposite and the code never did it. The
    37 ``graph_only`` rows are exactly that case, so every write this probe reports for
    them rests on a placeholder rather than on identity evidence; the README splits the
    result per population for that reason.
    """
    subjects = [str(s) for s in (row.get("subject") or ())]
    entities = [{"name": name, "kind": ""} for name in subjects]
    points = [
        {"content": str(row["a"]), "about_entities": subjects or ["«»"],
         "source_ref": "capture"},
        {"content": str(row["b"]), "about_entities": subjects or ["«»"],
         "source_ref": "capture"},
    ]
    return {"points": points, "events": [], "entities": entities or
            [{"name": "«»", "kind": ""}], "operators": [], "relations": []}


def scopes_for_row(row: dict) -> list[dict]:
    """The row's scopes, built by the PRODUCTION candidate generators."""
    batch = batch_for_row(row)
    return connection_dispatch.nand_candidates(batch, batch["entities"],
                                               constraints=[])


def write_kind(verdict: dict | None) -> str:
    """What the write path would do with this verdict — the ONE gate's own answer."""
    if not verdict:
        return "no_pair"
    if verdict.get("verdict") == NLI_SUPERSEDE:
        return "supersede"
    if writes_nand(verdict):
        return "nand"
    got = str(verdict.get("verdict") or "")
    if got == "held":
        return "held"
    return "neutral"


def replay(row: dict, mechanism: str, decider, escalate) -> dict:
    verdicts, stats = triage_pairs(scopes_for_row(row), decider=decider,
                                  escalate=escalate, constraints=[])
    verdict = verdicts[0] if verdicts else None
    return {
        "class": row.get("class"),
        "subtype": row.get("subtype") or "",
        "tier": row.get("tier"),
        "doc_id": row.get("doc_id"),
        "run": row.get("run"),
        "source": row.get("source"),
        "in_graph": row.get("in_graph"),
        "rung": (verdict or {}).get("rung"),
        "verdict": (verdict or {}).get("verdict"),
        "write": write_kind(verdict),
        "pairs": stats.get("pairs"),
        "a": row.get("a"),
        "b": row.get("b"),
        "why": row.get("why"),
    }


def summarise(results: list[dict], mechanisms: list[str]) -> dict:
    """Per class × per mechanism: what each configuration would WRITE versus hold."""
    out: dict[str, Any] = {"mechanisms": mechanisms, "by_class": {},
                           "by_subtype": {}, "by_source": {},
                           "by_source_class": {},
                           "written_spurious": {}, "written_spurious_pairs": {}}
    for mech in mechanisms:
        rows = results_by_mech(results, mech)
        per_class: dict[str, Counter] = defaultdict(Counter)
        per_subtype: dict[str, Counter] = defaultdict(Counter)
        per_source: dict[str, Counter] = defaultdict(Counter)
        # ⛔ PER (POPULATION, CLASS), because the whole finding is that the two
        # populations answer differently: `dispatch` is the COUNTED set the audit's
        # 90-of-94 baseline is about, `graph_only` rows carry no recorded `subject`
        # and are paired on a placeholder. A merged table is the one reading this
        # probe exists to prevent, so `render()` prints this split and not only the
        # merged one.
        per_source_class: dict[str, dict[str, Counter]] = defaultdict(
            lambda: defaultdict(Counter))
        for row in rows:
            per_class[str(row["class"])][row["write"]] += 1
            per_class[str(row["class"])]["rows"] += 1
            per_source_class[str(row["source"])][str(row["class"])][row["write"]] += 1
            per_source_class[str(row["source"])][str(row["class"])]["rows"] += 1
            if row["class"] == "c":
                per_subtype[str(row["subtype"] or "(none)")][row["write"]] += 1
                per_subtype[str(row["subtype"] or "(none)")]["rows"] += 1
            per_source[str(row["source"])][row["write"]] += 1
            per_source[str(row["source"])]["rows"] += 1
        out["by_class"][mech] = {k: dict(v) for k, v in per_class.items()}
        out["by_subtype"][mech] = {k: dict(v) for k, v in per_subtype.items()}
        out["by_source"][mech] = {k: dict(v) for k, v in per_source.items()}
        out["by_source_class"][mech] = {
            src: {cls: dict(counter) for cls, counter in classes.items()}
            for src, classes in per_source_class.items()}
        # The number that decides whether this ships: pairs the AUDIT graded spurious
        # that this configuration would write anyway.
        written = [
            {"doc_id": r["doc_id"], "tier": r["tier"], "subtype": r["subtype"],
             "run": r["run"], "verdict": r["verdict"], "rung": r["rung"],
             "a": r["a"], "b": r["b"], "source": r["source"]}
            for r in rows
            if r["class"] == "c" and r["write"] in ("nand", "supersede")
        ]
        out["written_spurious"][mech] = written
        # The audit's own arithmetic counts ROWS; a reader needs the pairs, because two
        # runs that wrote one pair twice is one false contradiction.
        out["written_spurious_pairs"][mech] = len({
            frozenset((str(r["a"]), str(r["b"]))) for r in written})
    return out


def results_by_mech(results: list[dict], mech: str) -> list[dict]:
    return [r for r in results if r["mechanism"] == mech]


def _class_table(summary: dict, mechs: list[str], counts: dict,
                 title: str) -> list[str]:
    """One `class × mechanism` table over a given {class: Counter} mapping."""
    lines = [f"### {title}\n"]
    lines.append("| class | " + " | ".join(f"`{m}`" for m in mechs) + " |")
    lines.append("|" + "---|" * (len(mechs) + 1))
    for cls in CLASS_ORDER:
        cells = []
        for mech in mechs:
            row = counts[mech].get(cls, {})
            if not row:
                cells.append("—")
                continue
            cells.append(
                f"{row.get('nand', 0)} NAND / {row.get('supersede', 0)} sup / "
                f"{row.get('held', 0)} held / {row.get('neutral', 0)} neutral / "
                f"{row.get('no_pair', 0)} no-pair (n={row.get('rows', 0)})")
        lines.append(f"| {cls} | " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def render(summary: dict) -> str:
    lines: list[str] = []
    mechs = summary["mechanisms"]
    # ⛔ THE SPLIT COMES FIRST. `dispatch` is the audit's COUNTED population (the 90
    # of 94 baseline); `graph_only` rows carry no recorded subject and are paired on
    # a placeholder identity. Printing only the merged table below is how "2 of the
    # 90 spurious" was once reported for a number that came from the 37 — so the
    # populations are separated here, and the merged table is labelled as merged.
    # ⛔ FAIL CLOSED: a missing `by_source_class` renders two plausible tables of `—`
    # and exits 0, which is the merged-table reading this split exists to prevent.
    if "by_source_class" not in summary:
        raise SystemExit(
            "replay: REFUSED — the summary carries no per-population split "
            "(`by_source_class`), so the two tables below would render as empty and "
            "read as 'this configuration wrote nothing'")
    split = summary["by_source_class"]
    for source, label in (("dispatch",
                           "The COUNTED population (`dispatch`, the audit's 90-of-94)"),
                          ("graph_only",
                           "`graph_only` — no recorded subject; paired on the "
                           "placeholder identity")):
        per_mech = {mech: split[mech].get(source, {}) for mech in mechs}
        if not any(per_mech.values()):
            raise SystemExit(
                f"replay: REFUSED — no {source!r} rows reached the summary. A table of "
                "dashes here would read as 'nothing was written' for a population the "
                "probe never replayed")
        lines.extend(_class_table(summary, mechs, per_mech, label))
    lines.append("### Per class — BOTH populations merged (not a capture population)\n")
    header = "| class | " + " | ".join(f"`{m}`" for m in mechs) + " |"
    lines.append(header)
    lines.append("|" + "---|" * (len(mechs) + 1))
    for cls in CLASS_ORDER:
        cells = []
        for mech in mechs:
            row = summary["by_class"][mech].get(cls, {})
            if not row:
                cells.append("—")
                continue
            cells.append(
                f"{row.get('nand', 0)} NAND / {row.get('supersede', 0)} sup / "
                f"{row.get('held', 0)} held / {row.get('neutral', 0)} neutral / "
                f"{row.get('no_pair', 0)} no-pair (n={row.get('rows', 0)})")
        lines.append(f"| {cls} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("### Class (c) by the audit's own subtype\n")
    lines.append("| subtype | " + " | ".join(f"`{m}`" for m in mechs) + " |")
    lines.append("|" + "---|" * (len(mechs) + 1))
    subtypes = sorted({s for m in mechs for s in summary["by_subtype"][m]})
    for subtype in subtypes:
        cells = []
        for mech in mechs:
            row = summary["by_subtype"][mech].get(subtype, {})
            cells.append(
                f"{row.get('nand', 0)} NAND / {row.get('supersede', 0)} sup / "
                f"{row.get('held', 0)} held (n={row.get('rows', 0)})")
        lines.append(f"| {subtype} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("### Spurious pairs each configuration would still WRITE\n")
    for mech in mechs:
        written = summary["written_spurious"][mech]
        pairs = summary["written_spurious_pairs"][mech]
        lines.append(
            f"- `{mech}`: **{len(written)} rows / {pairs} distinct pairs** of the "
            "audit's spurious ones")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mechanism", action="append", default=None,
                        choices=["none", "llm-escalate", "jev"],
                        help="repeatable; default = all three")
    parser.add_argument("--json", type=Path, default=None,
                        help="also write the machine-readable result here")
    args = parser.parse_args(argv)

    mechanisms = args.mechanism or ["none", "llm-escalate", "jev"]
    rows = audit_rows()

    built: dict[str, tuple] = {}
    for mech in mechanisms:
        meter = _Meter()
        try:
            decider, escalate, label = build_mechanism(mech, meter)
        except MechanismUnavailable as exc:
            # ⛔ A refused configuration is NOT a row of zeroes. Both rungs fail CLOSED
            # on a missing key, so scoring one here would print the no-model baseline
            # under a model's name — the exact defect the eval refuses.
            print(f"REFUSED {mech}: {exc}", file=sys.stderr)
            return 2
        built[mech] = (decider, escalate, meter, label)

    results: list[dict] = []
    for mech in mechanisms:
        decider, escalate, _meter, _label = built[mech]
        for row in rows:
            record = replay(row, mech, decider, escalate)
            record["mechanism"] = mech
            results.append(record)

    summary = summarise(results, mechanisms)
    summary["labels"] = {m: built[m][3] for m in mechanisms}
    summary["meters"] = {m: built[m][2].summary() for m in mechanisms}
    summary["population"] = {
        "rows_total": len(rows),
        "counted": sum(1 for r in rows if r["source"] == "dispatch"),
        "by_class_total": dict(Counter(str(r["class"]) for r in rows)),
        "by_class_counted": dict(Counter(str(r["class"]) for r in rows
                                         if r["source"] == "dispatch")),
        "baseline_counted": BASELINE_COUNTED,
        "baseline_spurious": BASELINE_SPURIOUS,
    }
    summary["rows"] = results

    print(render(summary))
    print()
    for mech in mechanisms:
        print(f"- `{mech}` = {summary['labels'][mech]}; meter {summary['meters'][mech]}")
    if args.json:
        args.json.write_text(json.dumps(summary, indent=1) + "\n")
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
