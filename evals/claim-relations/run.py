"""The claim-relations eval, driven through the PRODUCTION decision path (#15629).

**What changed, and why it matters more than the numbers.** This harness used to
call its own controller — ``check_pair`` plus a private Jev question — so it
measured a LOOKALIKE of the product: the mechanical band, the closed-choice rung
and the escalation rung were all absent or re-implemented here. Every number it
printed was therefore about a path the capture never runs. It now builds the real
capture batch shape and calls :func:`tortoise.connection_dispatch.triage_pairs`
for every case — the same function, in the same order (Guard 1 exact ordered identity →
Guard 2 the arithmetic leg → ``decider`` → ``escalate`` → ``held``), with the mechanism
as a PARAMETER.

⛔ **THE ONE FIELD THAT CHANGED THE ANSWER IS NOW THREADED ON THE CAPTURE PATH (#15892).**
:func:`batch_for` stamps each point with a source identity because without one the provenance
dimension is inert — all 25 ``author: different`` cases would take ``_same_source``'s
both-unstated arm. The capture used to stamp nothing, so the eval and the product did not ask
the model the same question: ``--shape labelled`` answered ``15-16/17`` conflicts while
``--shape production`` answered ``11/17`` and Guard 5 (the cross-source downgrade) was
unreachable in the second (``#15808``). ``extract_session_v2`` now threads the identity at
extraction time (``extractor_v2.stamp_batch_source_identity``), and ``--shape production``
drives THAT code — real turns, the capture's own EDU builder, the capture's own stamper — so a
``production`` row is a measurement of the shipped path rather than of a lookalike. The two
shapes still SPELL the identity differently (``capture-a`` vs ``eval-<id>-a``), so quote a row
with its shape.

That parameter is the owner's requirement (``#15629``): *"we can run the eval with
the production path and also can run it with alternative paths for quick tests"*.
One harness, N mechanisms, no edit to the eval:

===================  ==========================================================
``--mechanism none``  today's default: no model at all (Guard 1 exact ordered identity
                      and Guard 2 the arithmetic leg only). Runs with no credential.
``--mechanism jev``   Jev as the ``decider`` — ``s2_decision_seam.dispatch_decider``
                      (1-shot NLI relation prompt + criteria; vendor and model live in
                      that module's ONE constant). Without a Stage-2 confirm model,
                      non-mutating pairs resolve on Jev and proposed writes fail closed
                      to ``held`` (``#15834``).
``--mechanism llm``   the box's own chat model in the closed-choice slot
                      (``llm_choice.as_decider``, 3 rounds, 2-of-3, self-confirming
                      each mutating round via Stage-2 ``confirm_on_write=True``).
``--mechanism llm-escalate`` the same model in the ESCALATE slot instead — ONE
                      TRIAGE call per pair plus one confirm call per proposed
                      write, and the shipped default shape
                      (``TORTOISE_S3_DISPATCH_ESCALATE`` alone — ON by default since
                      `#15629`, `=0` disarms it — arms this slot and NO decider,
                      because the decider is gated by ``TORTOISE_S3_DISPATCH_JEV``).
``--mechanism jev+llm`` Jev as Stage-1 ``decider`` (1-shot NLI), the chat model as
                      Stage-2 confirm / fallback ``escalate`` — the full cascaded
                      ladder (``#15834``).
===================  ==========================================================

⛔ **A mechanism that needs a credential and has none EXITS NON-ZERO with the
reason.** Without that check the missing key is indistinguishable from a model
that declined every pair: ``classify_tail`` fails closed (``Unavailable``, no
assignment) and ``llm_choice.ask`` returns ``None``, so both would silently
reprint the no-model baseline as if it were a measurement.

**The scope is the real one** (:func:`nand_candidates` — the capture's own
recall-first candidate set, of which :func:`question_scope`'s exact-entity-set scope
is only generator 2),
and the pair's identity evidence comes from ``cases.json``: the ``constraint``
field names the declared rule, so the entity the pair shares is the kind that
rule ranges over. Without that evidence ``_triage_one``'s declaration gate
(``_on_matches``) refuses every declared rule — measured: the four arithmetic
cases fall through to ``held``. The eval supplies the identity a resolver would;
it never supplies the verdict.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO))

from tortoise import (  # noqa: E402
    connection_dispatch,
    extractor_v2,
)
from tortoise.declared_constraints import ConstraintSpec  # noqa: E402

CASES = json.loads((HERE / "cases.json").read_text())

#: The four mechanisms, in the order a reader should read them.
#: ⛔ ``llm`` and ``llm-escalate`` are DIFFERENT SIGHTS OF THE SAME MODEL, and the
#: difference is the one an operator arming the capture flag must know: ``llm`` puts
#: it in the DECIDER slot, where ``batch_normalise.closed_choice`` asks it 3 times and
#: requires 2-of-3 agreement; ``llm-escalate`` puts it in the ESCALATE slot, whose
#: TRIAGE asks ONCE and accepts the answer — the shape ``TORTOISE_S3_DISPATCH_ESCALATE``
#: alone arms on a capture (ON by default since `#15629`), with no decider beside it
#: because that slot is gated by ``TORTOISE_S3_DISPATCH_JEV``. ⛔ "ONCE" is the triage
#: call: a proposed `contradiction`/`replacement` then pays ONE MORE call, the reasoned
#: confirm (`#14198`), which is why the armed row's call count is `116-120` for 83 cases. Measuring only the
#: first would describe a mechanism nobody can arm.
MECHANISMS = ("none", "jev", "llm", "llm-escalate", "jev+llm")

#: Which batch shape :func:`batch_for` builds, set once by ``--shape`` before any case runs.
#:
#: ``labelled`` stamps each point with a ``source_ref`` carrying the case's ``author`` — the
#: hand-written form of the identity. ``production`` builds the batch the way the CAPTURE
#: builds it: real conversation turns (``doc_id`` on each documented turn, plain
#: ``{"role", "content"}`` turns when both sides are one author) → the capture's own
#: ``_edus_from_conversation`` → the capture's own ``stamp_batch_source_identity``. ⛔ THE
#: TWO SHAPES ARE NOW TWO WAYS OF SAYING THE SAME THING about provenance, which is what
#: ``#15892`` fixed: before it, ``production`` stamped NOTHING, so ``_provenance_line``
#: took its no-identity arm and Guard 5 was unreachable there. A row measured in one
#: shape is now evidence about the other ON THE PROVENANCE DIMENSION — but the two still
#: differ in the SPELLING of the identity (``capture-a``/``capture-b`` vs
#: ``eval-<id>-a``/``-b``, or ``session:eval-<id>``), so quote either row with its shape.
#: See :func:`batch_for`.
SHAPE = "labelled"

#: The declared rules a case may name. ⛔ The eval supplies these as DATA — never
#: inferred from the wording — which is the whole point of the pack-declaration seam:
#: a business rule is stated once, by the pack, and the engine reads it.
CONSTRAINTS = {
    "capacity_seats": [ConstraintSpec(
        id="licence-seats", kind="capacity", on="dev:licence", bound=20,
        # KEY = capacity unit, VALUE = the demand unit that counts against it
        # (#14924 review F4 — the same direction the shipped template declares).
        unit="seat", capacity_by_unit={"seat": "person"})],
    "pick_one": [ConstraintSpec(
        id="one-pick-per-slot", kind="singleOwner", on="decision:pick")],
    # ⛔ `budget_100` was ADMITTED and never DEFINED (#14978 review F6):
    # `cases.json:83` labels `conflict-006` with it and `cases.json:13` names it as
    # legal, but `CONSTRAINTS.get("budget_100", ())` returned `()` — so the case whose
    # `why` says *"one budget, 130%"* was decided by the IMPLICIT share rule and never
    # exercised the declared rule it claims to test. A label naming a rule that does
    # not exist is a false PASS in the eval that is itself the evidence artifact.
    "budget_100": [ConstraintSpec(
        id="budget-100", kind="sumBound", on="team:budget", bound=100,
        unit="pct", comparator="<=", scope=("period",))],
    # ⛔ AND ONE THAT ONLY THE DECLARED RULE CAN DECIDE (#14978 review round 4,
    # finding 4). `budget_100` was DEFINED for review F6, but the implicit share rule
    # runs first and wins every case it can see — so disabling `_declared_verdict`
    # entirely left the suite passing all declared-`sumBound` cases. A bound TIGHTER
    # than the implicit 100 is the only shape that reaches the declaration, because
    # 70 % of one pool is not over 100 and the pack's 50 % ceiling is what makes the
    # pair impossible. `conflict-041` is that case.
    "budget_50": [ConstraintSpec(
        id="budget-50", kind="sumBound", on="team:budget", bound=50,
        unit="pct", comparator="<=", scope=("period",))],
}

#: ⛔ A LABEL NAMING A RULE THAT DOES NOT EXIST IS A FALSE PASS (#14978 review F6).
#: `conflict-006` names `budget_100`; before this guard, `CONSTRAINTS.get(...)`
#: returned `()` and the case fell through to the IMPLICIT share rule — still scored
#: `conflict`, so the score never noticed the declared rule it claims to test was
#: absent. The harness refuses to run on a label it cannot resolve, which is the
#: fail-closed form: an unexercised declaration must redden, never quietly pass.
_UNRESOLVED = {str(c.get("constraint")) for c in CASES["items"]
               if c.get("constraint")} - set(CONSTRAINTS) - {"none"}
if _UNRESOLVED:
    raise SystemExit(
        "claim-relations: cases name constraint(s) this harness does not define: "
        f"{sorted(_UNRESOLVED)} — the case would be decided by the implicit rule "
        "and the declared rule it claims to test would never run")

#: The verdicts that RECORD a relation — i.e. that would write an edge. Named
#: once: a verdict missing from this set is an abstention, and the scoring below
#: is the only thing that reads it.
WRITE_VERDICTS = frozenset({
    connection_dispatch.NLI_CONTRADICTION,
    connection_dispatch.NLI_CONSTRAINT,
    connection_dispatch.NLI_SUPERSEDE,
})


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


def entity_for(case: dict) -> dict:
    """The pair's shared entity — the IDENTITY evidence a resolver would supply.

    A case that names a declared rule shares the KIND that rule ranges over
    (``capacity_seats`` → ``dev:licence``), because that is what the pack
    declares and what ``_triage_one``'s gate reads. A case that names none
    shares a placeholder whose name carries no kind and NO WORD TOKENS — measured:
    ``connection_dispatch._content_set("«»") == frozenset()`` — so it cannot enter a
    declared rule and cannot subtract anything from the pair's answer vocabulary.
    (An earlier cut used ``«pair»``, whose one token DID reach the subject vocabulary;
    harmless only because no case text contains the word.)
    """
    specs = CONSTRAINTS.get(str(case.get("constraint") or "")) or ()
    if not specs:
        return {"name": "«»", "kind": ""}
    on = str(getattr(specs[0], "on", "") or "")
    return {"name": on.rsplit(":", 1)[-1].replace("_", " "), "kind": on}


def batch_for(case: dict) -> dict:
    """ONE case as the capture batch the dispatch reads (two assertions).

    ⛔ THE SOURCE IDENTITY IS THE WHOLE POINT OF THE TWO SHAPES, AND SINCE ``#15892``
    THEY AGREE ABOUT IT. ``_provenance_line`` and Guard 5 read each item's ``doc_id`` /
    ``source_id`` / ``source_ref``: without one, ``_same_source`` takes its BOTH-UNSTATED
    arm (an assumption, in its own words) and a ``replacement`` across two documents lands
    as if one source had said both. This harness makes that dimension real the two ways
    it can be made real:

    * ``labelled`` — stamps ``source_ref`` directly (``capture`` for one author,
      ``capture-a``/``capture-b`` for two). The hand-written spelling.
    * ``production`` — builds what the CAPTURE builds and lets the capture's own code do
      the stamping: real conversation turns (``doc_id`` on each documented turn; plain
      ``{"role", "content"}`` turns when both sides are one author), then
      ``extractor_v2._edus_from_conversation``, then
      ``extractor_v2.stamp_batch_source_identity(..., session_id=f"eval-{id}")``. Each
      point carries the ``quote`` the OUTPUT_CONTRACT shape carries, so the capture's own
      verbatim-quote anchor resolves it to its turn the way a real point's is resolved.

    ⛔ **THE PRECONDITION, STATED PLAINLY: THE MULTI-SOURCE ARM NEEDS A CALLER THAT LABELS
    TURNS.** A capture is a conversation, and the default conversation contract is
    ``{"role", "content"}`` (what the capture spool writes —
    ``capture_spool._serialise_turn``), so a DEFAULT capture is ONE source and Guard 5
    correctly cannot fire on it — there is no second source to disagree. The gate is reachable
    exactly when a caller states a turn's OR an item's identity (``doc_id`` > ``source_id`` >
    ``source_ref``), which is the contract `extractor_v2._PROVENANCE_KEYS` now reads — an
    explicit identity on one item alone already makes the batch name two sources. This shape
    models that caller, because it is the only shape on which the cross-source question is
    decidable at all; the plain-turn capture is the single-source answer (``session:<id>``),
    and the eval's one-author cases are it.

    ⛔ BEFORE ``#15892`` THE ``production`` SHAPE STAMPED NOTHING, and that was a
    MEASUREMENT of the shipped path, not a modelling choice: the capture handed
    ``dispatch_connections`` a batch whose items stated no source at all. It is why
    ``--shape labelled`` answered ``15-16/17`` conflicts while ``--shape production``
    answered ``11/17`` with Guard 5 unreachable (``#15808``). The capture now threads the
    identity at extraction time, so this shape drives that code rather than a lookalike.

    ⛔ AND THE SPELLING STILL DIFFERS, which is why a row is quoted WITH its shape: the
    ids here are ``capture-a``/``capture-b`` vs ``eval-<id>-a``/``-b``, and
    ``session:eval-<id>`` for a single-author case. Same question, different strings.
    """
    entity = entity_for(case)
    same_author = str(case.get("author") or "same") != "different"
    # ⛔ A CASE THAT MEANS TWO DISTINCT IDENTITIES DECLARES THEM (``values``), and the
    # declaration is carried the way a CAPTURE BATCH carries it — on each point's
    # ``about_entities``, which ``connection_dispatch._assertion_rows`` folds into
    # ``row["names"]`` for ``constraint_incompatibility.check_pair(subjects=…)`` to read.
    # ⛔ NOT ``_attribution_decides``: that leg is RETIRED with ``#15646`` — naming it here
    # would tell a reader the claim-attribution rule still consumes this field.
    # *"the office is in Lisbon"* / *"… in Porto"* is a CONFLICT only with that evidence:
    # capitalisation is not evidence of two distinct identities, which is why an
    # unresolved value abstains (and why *"… in Lisbon"* / *"… in Portugal"* no longer
    # writes a NAND — measured in review).
    #
    # ⛔ ASSERTED BEFORE CANDIDATE GENERATION, not after it (#15652 review 14, measured):
    # ``names`` also DERIVES the scope's answer vocabulary
    # (``subject_vocab = ∪ _content_set(name)``, subtracted from each side's tokens), so a
    # declaration written onto the rows afterwards graded a state production cannot hold —
    # it made ``report-003`` report ``contradiction/attribution`` here while the same
    # declaration in ``about_entities`` makes production answer ``neutral/scope``. A
    # declaration that changes the state must be present when the state is built, so the
    # eval grades what ships.
    resolved = [str(v) for v in (case.get("values") or ())]
    if SHAPE != "production":
        points = [
            {"content": case["a"], "about_entities": [entity["name"], *resolved]},
            {"content": case["b"], "about_entities": [entity["name"], *resolved]},
        ]
        points[0]["source_ref"] = "capture" if same_author else "capture-a"
        points[1]["source_ref"] = "capture" if same_author else "capture-b"
        return {
            "points": points,
            "events": [], "entities": [entity], "operators": [], "relations": [],
        }

    # ── the CAPTURE's shape: turns → EDUs → the capture's own stamping (#15892) ────
    # ⛔ The two sides of a two-author case are two DOCUMENTS (a distinct `doc_id` on each
    # turn); a one-author case is one plain conversation, so its turns state no document
    # and the session id is the source — which is exactly what
    # `stamp_batch_source_identity` derives (`session:eval-<id>`).
    _doc = (lambda side: f"eval-{case['id']}-{side}") if not same_author else None
    turns = [
        {"role": "user", "content": case["a"],
         **(({"doc_id": _doc("a")}) if _doc else {})},
        {"role": "user", "content": case["b"],
         **(({"doc_id": _doc("b")}) if _doc else {})},
    ]
    # ⛔ The OUTPUT_CONTRACT fields a real point carries (§`quote` is the anchor the
    # capture's own stamping resolves against; `source_turn_id` is the model's ADVISORY
    # index, which `stamp_batch_source_identity` never consults), so the item is stamped by
    # a UNIQUE VERBATIM quote match rather than handed an already-labelled one — and a
    # quote that matches more than one source is left unstated instead of pinned.
    raw_batch = {
        "points": [
            {"content": case["a"], "about_entities": [entity["name"], *resolved],
             "quote": case["a"], "source_turn_id": 0},
            {"content": case["b"], "about_entities": [entity["name"], *resolved],
             "quote": case["b"], "source_turn_id": 1},
        ],
        "events": [], "entities": [entity], "operators": [], "relations": [],
    }
    edus = extractor_v2._edus_from_conversation(turns)
    return extractor_v2.stamp_batch_source_identity(
        raw_batch, edus, session_id=f"eval-{case['id']}")


def scopes_of_batch(batch: dict, case: dict) -> list[dict]:
    """The case's scopes over an ALREADY-STAMPED batch — the PRODUCTION generators.

    ``dispatch_connections`` builds its scopes with
    :func:`~tortoise.connection_dispatch.nand_candidates` over the capture batch —
    the recall-first set (``shared_constraint`` → ``shared_question`` → the rest),
    NOT :func:`question_scope` alone, which is only its exact-entity-set generator.
    Calling that generator directly (an earlier shape of this file) let the eval ask
    and answer a pair production never forms, and left the ``shared_constraint``
    generator, the content-duplicate skip and the declared-cardinality hint
    unexercised — a false-PASS class for any future case.

    ⛔ ONE entry point, taking the SAME batch the caller then passes to
    ``triage_pairs``. A convenience wrapper that re-stamps the case would silently drop
    the batch's ``_multi_source`` marker and grade the case on the row-derived fallback —
    the eval/production divergence this PR is fixing (#16005 review).
    """
    constraints = CONSTRAINTS.get(str(case.get("constraint") or ""), ())
    return connection_dispatch.nand_candidates(
        batch, batch["entities"], constraints=constraints)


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


def verdict_for(case: dict, mechanism: str = "none", *,
                decider=None, escalate=None) -> dict:
    """ONE case through ``triage_pairs`` — the row this eval reports."""
    constraints = CONSTRAINTS.get(str(case.get("constraint") or ""), ())
    #: ⛔ THE BATCH'S OWN EVIDENCE, not only what the rows can be asked (#16005 review):
    #: a pair whose two sides are BOTH unstated carries no `source_ref` for the row-derived
    #: fallback to read, so an eval case of exactly the shape the guard now refuses would be
    #: graded on the old both-unstated arm while production refuses it. Read the same fact
    #: `dispatch_connections` reads, and keep the fallback when the marker is absent.
    batch = batch_for(case)
    verdicts, stats = connection_dispatch.triage_pairs(
        scopes_of_batch(batch, case), decider=decider, escalate=escalate,
        constraints=constraints,
        multi_source=bool(batch.get("_multi_source")) or None)
    verdict = verdicts[0] if verdicts else {}
    return {
        "id": case["id"],
        "want": case["want"],
        "band": case["band"],
        "constraint": case.get("constraint") or "none",
        "verdict": verdict.get("verdict"),
        "rung": verdict.get("rung"),
        "evidence": verdict.get("evidence"),
        "a": case["a"],
        "b": case["b"],
        "pairs": stats.get("pairs"),
        # ⛔ ``None``, never 0.0: the DeepSeek-direct route reports no charge, and a
        # consumer summing these rows must not read "unreported" as "free" — the same
        # rule `spend` follows (#15633 review). This is a PER-PAIR row; the run's one
        # cost surface is ``spend``.
        "cost_usd": stats.get("cost_usd") or None,
        "mechanism": mechanism,
    }


def predict(case: dict, mechanism: str = "none") -> str:
    """The case's verdict in ``cases.json``'s own vocabulary (``want`` space).

    ``conflict`` covers both ways the engine records an impossibility (a stated
    contradiction and a constraint the numbers proved); ``replace`` is a
    supersession; everything else — including ``held`` — records nothing.
    """
    decider, escalate, _ = build_mechanism(mechanism, _Meter())
    verdict = verdict_for(case, mechanism, decider=decider,
                          escalate=escalate)["verdict"]
    if verdict in (connection_dispatch.NLI_CONTRADICTION,
                   connection_dispatch.NLI_CONSTRAINT):
        return "conflict"
    if verdict == connection_dispatch.NLI_SUPERSEDE:
        return "replace"
    return "nothing"


def _refuse_if_nothing_answered(mechanism: str, meter: _Meter) -> None:
    """⛔ A rung that was ASKED and never answered is not a measurement (#15633).

    The key-presence check is necessary and NOT sufficient: an expired or
    scope-limited credential, a provider outage and a key that cannot serve the
    resolved spec all pass it, and every one of them then fails CLOSED into "no
    answer" — indistinguishable from a model that declined. Without this guard such a
    run prints the no-model baseline under the model's name, reports zero calls and
    "free", and exits 0.

    Checked PER RUNG (``decider_stats`` and ``escalate_stats``) so a two-rung
    cascade (``jev+llm``) whose Jev leg answered 78 calls while its Stage-2
    confirm key failed 47/47 still refuses instead of reporting a bogus 0/17
    score (``#15834``).
    """
    for rung_name, sub in (("decider", meter.decider_stats),
                           ("escalate/confirm", meter.escalate_stats)):
        attempted = int(sub.get("attempted") or 0)
        calls = int(sub.get("calls") or 0)
        if attempted and not calls:
            raise MechanismUnavailable(
                f"mechanism {mechanism!r} ({rung_name} rung) was asked "
                f"{attempted} time(s) and answered none "
                f"({sub.get('error') or 'no error reported'}). The credential "
                "is present but the calls cannot succeed — this is NOT a score, "
                "and reporting one would be a broken rung wearing the model's name.")


def evaluate(mechanism: str = "none") -> dict:
    """Run every case through the production path and score the two failure types.

    ⛔ The two failures are counted APART and never averaged (``cases.json``'s own
    rule): a FALSE ALARM moves belief on something nobody contested, a MISS makes
    the system useless. They cost different things.
    """
    meter = _Meter()
    decider, escalate, label = build_mechanism(mechanism, meter)
    started = time.time()
    rows: list[dict] = []
    for case in CASES["items"]:
        row = verdict_for(case, mechanism, decider=decider, escalate=escalate)
        rows.append(row)
    wall = round(time.time() - started, 1)
    _refuse_if_nothing_answered(mechanism, meter)

    def _is_write(row: dict) -> bool:
        return row["verdict"] in WRITE_VERDICTS

    caught = [r for r in rows if r["want"] == "conflict"
              and r["verdict"] in (connection_dispatch.NLI_CONTRADICTION,
                                   connection_dispatch.NLI_CONSTRAINT)]
    replaced = [r for r in rows if r["want"] == "replace"
                and r["verdict"] == connection_dispatch.NLI_SUPERSEDE]
    false_alarms = [r for r in rows if r["want"] == "nothing" and _is_write(r)]
    held = [r for r in rows if r["verdict"] == "held"]
    missed = [r for r in rows if r["want"] != "nothing"
              and r not in caught and r not in replaced]
    bands = defaultdict(lambda: [0, 0])
    for row in rows:
        bands[row["band"]][1] += 1
        bands[row["band"]][0] += 1 if predict_ok(row) else 0
    correct = (len(caught) + len(replaced)
               + len([r for r in rows if r["want"] == "nothing" and not _is_write(r)]))
    return {
        "mechanism": mechanism,
        "mechanism_label": label,
        # ⛔ WHICH BATCH SHAPE THESE NUMBERS CAME FROM. Without it a row is
        # unfalsifiable-in-the-retelling: `labelled` exercises the provenance sentence
        # and Guard 5, `production` is the unlabelled batch the capture really hands over,
        # and they are different questions. See `batch_for` / `--shape`.
        "shape": SHAPE,
        # ⛔ `mode` is kept as the historical name of the no-model run. The
        # deterministic leg is the one a gate can run on a boxless CI worker, and
        # a reader who greps for it must not be told it vanished.
        "mode": "deterministic" if mechanism == "none" else mechanism,
        "items": len(rows),
        "correct": correct,
        "accuracy": round(correct / len(rows), 4),
        "bands": {k: {"correct": v[0], "items": v[1]}
                  for k, v in sorted(bands.items())},
        "caught": [r["id"] for r in caught],
        "caught_count": len(caught),
        "conflict_items": len([r for r in rows if r["want"] == "conflict"]),
        "replaced": [r["id"] for r in replaced],
        "replaced_count": len(replaced),
        "replace_items": len([r for r in rows if r["want"] == "replace"]),
        "false_alarm": [r["id"] for r in false_alarms],
        "false_alarm_count": len(false_alarms),
        "nothing_items": len([r for r in rows if r["want"] == "nothing"]),
        "held": [r["id"] for r in held],
        "held_count": len(held),
        "missed": [r["id"] for r in missed],
        "wall_clock_s": wall,
        # ⛔ ONE cost surface: `spend`. A second top-level `cost_usd` could only
        # restate part of it (the escalate rung's charge never reaches
        # `triage_pairs`' stats) and `cost_reported` inferred from a non-zero total
        # could not express "reported 0.0" (#15633 review).
        "spend": meter.summary(),
        "rows": rows,
    }


def predict_ok(row: dict) -> bool:
    """Whether the row's verdict is the one ``cases.json`` asks for."""
    if row["want"] == "conflict":
        return row["verdict"] in (connection_dispatch.NLI_CONTRADICTION,
                                  connection_dispatch.NLI_CONSTRAINT)
    if row["want"] == "replace":
        return row["verdict"] == connection_dispatch.NLI_SUPERSEDE
    return row["verdict"] not in WRITE_VERDICTS


def _print_table(reports: list[dict]) -> None:
    # ⛔ THE SHAPE IS IN THE CAPTION, not only in `--json`. `labelled` and `production`
    # spell the source identity differently and build it by different code paths, so a table
    # that prints a row without saying which batch it came from is the same false PASS in a
    # prettier font — the reader has no way to tell what they are looking at (#15892).
    shapes = {report.get("shape") for report in reports}
    print(f"shape: {'/'.join(sorted(s or '?' for s in shapes))}"
          + (" (source identity supplied by the eval)" if shapes == {"labelled"}
             else " (built by the capture's own turn → EDU → stamp path)"
             if shapes == {"production"} else ""))
    print(f"{'mechanism':<10}{'caught':>10}{'replaced':>11}{'false alarm':>14}"
          f"{'held':>7}{'calls':>7}{'cost USD':>11}{'cost src':>11}{'wall':>9}")
    for report in reports:
        spend = report["spend"]
        if spend["cost_usd_reported"] is not None:
            cost, source = f"{spend['cost_usd_reported']:.5f}", "reported"
        elif spend["cost_usd_priced"] is not None:
            cost, source = f"{spend['cost_usd_priced']:.5f}", "priced"
        else:
            cost, source = "-", ("unpriced" if spend["calls"] else "free")
        print(f"{report['mechanism']:<10}"
              f"{report['caught_count']:>4}/{report['conflict_items']:<5}"
              f"{report['replaced_count']:>5}/{report['replace_items']:<5}"
              f"{report['false_alarm_count']:>7}/{report['nothing_items']:<6}"
              f"{report['held_count']:>7}{spend['calls']:>7}"
              f"{cost:>11}{source:>11}"
              f"{report['wall_clock_s']:>8.1f}s")
    print("\nspend (reported = the vendor's own charge; priced = our token_rates row, "
          "computed from the measured tokens):")
    for report in reports:
        spend = report["spend"]
        print(f"  {report['mechanism']:<8} calls={spend['calls']:<4} "
              f"tokens={spend['input_tokens']} in / {spend['output_tokens']} out  "
              f"reported={spend['cost_usd_reported']}  "
              f"priced={spend['cost_usd_priced']}  "
              f"model={spend['cost_model']}")
    print("\nfailures, pair by pair (a MISS is a case that records nothing where a "
          "relation exists):")
    for report in reports:
        for row in report["rows"]:
            if predict_ok(row):
                continue
            what = "MISS" if row["want"] != "nothing" else "FALSE-ALARM"
            print(f"  {report['mechanism']:<8} {what:<11} {row['id']:<20}"
                  f" want={row['want']:<8} got={row['verdict']!s:<10}"
                  f" rung={row['rung']!s:<10} [{row['band']}]")
            print(f"           {row['a'][:64]!r}\n           {row['b'][:64]!r}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Claim relations through the PRODUCTION decision path.")
    parser.add_argument("--mechanism", action="append", choices=MECHANISMS,
                        help="decision mechanism (repeatable; default none). "
                             "none = no model, jev = the closed-choice rung, "
                             "llm = the box's chat model in that same slot "
                             "(3 rounds, 2-of-3), llm-escalate = the same model in "
                             "the ESCALATE slot (one TRIAGE call, plus one confirm "
                             "call per proposed write — the shape the capture flag "
                             "arms), jev+llm = Jev then the chat model as escalate.")
    parser.add_argument("--all", action="store_true",
                        help="run every mechanism (the five-row table)")
    parser.add_argument("--with-model", action="store_true",
                        help="deprecated alias for --mechanism jev")
    parser.add_argument("--json", action="store_true", help="machine-readable summary")
    parser.add_argument("--shape", choices=("labelled", "production"), default="labelled",
                        help="which capture batch to build. `labelled` (default) stamps each "
                             "point with a `source_ref` carrying the case's `author`; "
                             "`production` builds the batch the way the CAPTURE does - real "
                             "conversation turns (`doc_id` per document, plain turns for one "
                             "author) through `_edus_from_conversation` and "
                             "`stamp_batch_source_identity`, so it drives the shipped "
                             "stamping (see `batch_for`). Both now answer the same "
                             "provenance question; they spell the identity differently.")
    args = parser.parse_args()
    global SHAPE
    SHAPE = args.shape

    names = list(args.mechanism or ())
    if args.with_model:
        names.append("jev")
    if args.all:
        names = list(MECHANISMS)
    if not names:
        names = ["none"]

    reports = []
    try:
        for name in names:
            reports.append(evaluate(name))
    except MechanismUnavailable as exc:
        print(f"claim-relations: {exc}", file=sys.stderr)
        return 2

    if args.json:
        # The per-case rows are the largest part and the least stable contract;
        # `rows` stays available under `--json` for a caller that wants them.
        print(json.dumps(reports if len(reports) > 1 else reports[0], indent=1))
        return 0

    if len(reports) > 1:
        _print_table(reports)
    else:
        report = reports[0]
        print(f"mechanism: {report['mechanism']} ({report['mechanism_label']})   "
              f"shape: {report.get('shape')}   "
              f"{report['correct']}/{report['items']} = {report['accuracy']:.0%}")
        for band, counts in report["bands"].items():
            print(f"  {band:<12} {counts['correct']}/{counts['items']}")
        print(f"  caught           {report['caught_count']}/{report['conflict_items']}")
        print(f"  replaced         {report['replaced_count']}/{report['replace_items']}")
        print(f"  false alarms     {report['false_alarm_count']}/"
              f"{report['nothing_items']}")
        print(f"  held             {report['held_count']}")
        spend = report["spend"]
        print(f"  model calls      {spend['calls']}  "
              f"({spend['input_tokens']} in / {spend['output_tokens']} out tokens)")
        print(f"  cost             reported={spend['cost_usd_reported']} "
              f"priced={spend['cost_usd_priced']} "
              f"model={spend['cost_model']}")
        print(f"  wall clock       {report['wall_clock_s']}s")
        _print_table([report])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
