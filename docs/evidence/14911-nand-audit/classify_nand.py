#!/usr/bin/env python
"""#14911 — classify EVERY NAND operator the after runs wrote. Nothing sampled.

Four-way classification, fixed before the labels were applied:

  (a) `stated_alternative` — the text poses the two statements as alternatives or as
      a negation of one another: one side asserts a proposition, the other denies it
      or reports the reversal. A NAND is CORRECT here.

  (b) `options_of_one_decision` — both sides are candidate values of ONE decision,
      so they rule each other out (ONTOLOGY §8: `mutuallyExclusive`, "they rule each
      other out") and a decision with k options yields C(k,2) correct operators. The
      count is CORRECT and the DENOMINATOR ("the corpus declares two contradictions")
      was the wrong yardstick.

  (c) `spurious` — neither. The subtype says what it actually is:
        `agreement`     — one side restates, entails, or is the same claim restated
        `reason`        — one side is the CAUSE / JUSTIFICATION / CONSEQUENCE of the other
        `qualification` — one side weakens or caveats the other's certainty, which is a
                          MITIGATES-or-standing relation, NOT a refutation of its truth
        `unrelated`     — no logical relation: independent facts that share vocabulary

  (d) `constraint_derived` (#14924) — valid because the DECLARED CONSTRAINT set makes
      both unsatisfiable, which is neither a stated alternative nor a pair of options.
      *"fund A takes 60 % of the budget"* / *"fund B takes 70 %"* is a correct NAND that
      (c) filed as spurious, so `nand_precision >= 0.90` could not be quoted as a target
      over a population in which the right answer scored zero.

      ⚠️ **DECLARED RESIDUAL — the layered eval's `nand_precision` cannot credit (d)
      yet, and this change does not claim it does.** That scorer builds its population
      from the graph read-back, and a NAND operator deliberately carries no constraint
      marker there (the label is the dedupe key, so a constraint label would split one
      operator in two). So (d) is scorable from THIS audit, which reads the writer's
      decision record, and not from the live graph. Crediting the bar needs either a
      constraint marker the read-back can see, or a join of this audit's classification
      into the scored population. ⛔ A widened `in ("a","b","d")` in the scorer would be
      INERT without that, and was measured as such: no corpus ground-truth block can
      express a (d) cell, because (d) is decided per OPERATOR, not per role PAIR.

      ⛔ **A (d) row MUST record which constraint**, and the id is read from the
      operator's STRUCTURED `constraint` record — never by scanning the evidence prose,
      which would score prose quality rather than whether a rule was applied. A row
      carrying a constraint record with no id is `unclassified`, not (d): an unnamed
      constraint is an assertion, not evidence.

HOW A ROW IS CLASSIFIED, and why that is mechanical rather than editorial. Each tier
is a small cast of statement ROLES (the palette tier has RED_BELIEF, RED_REFUTE,
BLUE_ASSERT, REVERSAL_SUMMARY, URGENCY_GENERAL, ...). The roles are recognised by
declared keyword sets; the CLASS is then a declared matrix over the role PAIR. That
makes the adjudication auditable — a reader can disagree with one matrix cell, and
every row that cell decided is visible — instead of 131 hand-written verdicts nobody
can check. A row whose two roles are not both recognised FAILS the run
(`unclassified`), so no row is silently bucketed into "spurious".

Usage:
    python classify_nand.py                  # writes nand-classification.json + TABLE.md
    python classify_nand.py --check          # writes nothing; non-zero if any row is unclassified
                                             # OR if either committed artifact has drifted

⛔ `--check` WRITES NOTHING (review of dcfac07, P2-1). It already refused to write when a row
was unclassified, but on SUCCESS it rewrote both artifacts instead of comparing them, so it could
never report drift against the committed labels and a "check" left a substituted classification on
disk. Both payloads are now built in memory, compared to the committed bytes, and written only when
the flag is absent — the pattern `sync_corpus_ground_truth.py` uses.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "nand-operators.json"
LABELS = HERE / "nand-classification.json"
TABLE = HERE / "TABLE.md"

# ── statement roles, per tier ────────────────────────────────────────────────
# A role is matched by a set of needle groups: EVERY group must be satisfied, and a
# group is satisfied only when ALL of its needles appear in the statement. Roles are
# tried in declaration order, so the more specific role is listed before the more
# general one.
ROLES: dict[str, list[tuple[str, list[tuple[str, ...]]]]] = {
    "T-nand": [
        ("RATIONALE_UNDERMINED", [("rationale", "undermines")]),
        ("REVERSAL_SUMMARY", [("revers",), ("red", "blue")]),
        ("BLUE_DECISION", [("decision", "blue")]),
        ("RED_BELIEF", [("believed", "palette")]),
        ("RED_REFUTE", [("wrong", "alerting")]),
        ("RED_REFUTE_FAILS", [("fails", "alerting")]),
        ("BLUE_ASSERT", [("blue", "palette")]),
        ("URGENCY_GENERAL", [("urgency",)]),
        ("RED_ORIGINAL", [("will", "use", "red")]),
    ],
    "T-evidence-ordering": [
        ("ABSENCE_UNDERMINES", [("absence", "undermines")]),
        ("PALETTE_BLUE", [("palette", "blue")]),
        ("BELIEVED_RED", [("believed", "red")]),
        ("NEVER_CONFIRMED", [("never", "confirmed")]),
        ("PALETTE_RED", [("palette", "red")]),
    ],
    "T-easy": [
        ("WHY_RENEWAL", [("renewal", "graph")]),
        ("POSITIONING", [("positioning", "entry")]),
        ("SHIPS_REINJECTION", [("reinjection",)]),
        ("SHIPS_REINJECTION", [("re-injection",)]),
    ],
    "T-cross-sentence": [
        ("STORY_LANDING", [("landing",)]),
        ("THRESHOLD", [("threshold",)]),
        ("DEFINING_BEHAVIOR", [("defining", "behavior")]),
        ("CAPABILITY", [("capability",)]),
        ("SALIENCE_DEF", [("salience", "decay")]),
    ],
    "T-cross-paragraph": [
        ("SUPPORT_DIFFUSE", [("diffuse",)]),
        ("BREAKAGE", [("breakage",)]),
        ("MECHANISM_FAILURE", [("mechanism", "failure")]),
        ("LOAD_ELABORATION", [("concentrated",)]),
        ("SUPPORT_UNEVEN", [("spread evenly",)]),
        ("COMPACTION_CAUSES_LOAD", [("compaction", "support")]),
        ("COMPACTION_REWRITE", [("rewrites",)]),
        ("COMPACTION_EMBEDDING", [("embedding",)]),
        ("CANONICAL_POSITION", [("canonical", "position")]),
        ("PRICE", [("240",)]),
        ("ANNIVERSARY", [("anniversary",)]),
    ],
    "T-cross-document": [
        ("BELIEVED_ROUTINE", [("believed", "routine")]),
        ("NIGHTLY_PERF_CRITICAL", [("performance-critical",)]),
        ("NIGHTLY_LOADBEARING", [("load-bearing",)]),
        ("LATENCY_BOUND", [("50", "bound")]),
        ("LATENCY_MS", [("50", "millisecond")]),
        ("NIGHTLY_REWRITE", [("rewrites", "hot")]),
        ("NIGHTLY_CAPABILITY", [("called", "compaction")]),
        ("NIGHTLY_COMPACTION", [("performs", "compaction")]),
        ("TOP_BOUND", [("50", "ms", "target")]),
        ("TOP_READPATH", [("50", "read-path")]),
        ("POSITION_STANDS", [("positioning", "stands")]),
        ("TORTOISE_AIMED", [("aimed",)]),
        ("TORTOISE_PRODUCT", [("tortoise", "product")]),
    ],
    "T-alias": [
        ("BELIEVED_STANDARD", [("believed", "standard")]),
        ("TEMPERS_PLAN", [("temper",), ("deployment",)]),
        ("CHOSEN_CONSTRAINTS", [("chosen", "constraints")]),
        ("RECORDED_REQUIREMENTS", [("recorded", "requirements")]),
        ("SCHEMA_FREEZE", [("schema", "frozen")]),
        ("PRIVATE_DEPLOY", [("private", "region")]),
        ("RENEWAL_SIGNED", [("signed",)]),
        ("REGISTERED_ENTITY", [("registered",)]),
        ("PAPERED_RELEVANT", [("papered",)]),
    ],
    "T-same-name-different-parent": [
        ("BELIEVED_COMPARABLE", [("believed", "comparable")]),
        ("REGULATED", [("regulated",)]),
        ("OWN_TRACK", [("own", "track")]),
        ("PASSWORDLESS", [("passwordless",)]),
        ("DIVERGENCE_POSITIONING", [("positioning", "inconsisten")]),
        ("TWO_PRODUCTS", [("separate", "products")]),
    ],
    "T-portfolio-reuse": [
        ("BELIEVED_SEPARATE", [("believed", "separate")]),
        ("NOT_ISOLATED", [("isolation",)]),
        ("BLAST_RADIUS", [("blast", "radius")]),
        ("SHARED_MODULE", [("audit-log",)]),
        ("PROPAGATES", [("propagates",)]),
    ],
    "T-mitigation": [
        ("TEMPERS", [("tempers",)]),
        ("WEAKER_CLAIM", [("weaker",)]),
        ("PARTIAL_SLICE", [("partial",)]),
        ("EVIDENCE_SUPPORTS", [("supports", "hypothesis")]),
        ("HYPOTHESIS", [("hypothesis",)]),
        ("HYPOTHESIS", [("unproven",)]),
        ("HYPOTHESIS", [("plausible", "established")]),
        ("CAUSAL_CLAIM", [("causes",)]),
        ("OVERLAP_COVERS", [("covers", "quarter")]),
    ],
    "T-enrich": [
        ("EPISODIC_TURN", [("[assistant]",)]),
        ("PREVIOUSLY_OURS", [("previously",)]),
        ("BUYER_CONFIRMED", [("buyer", "confirm")]),
        ("STATUS_CHANGE", [("status", "changed")]),
        ("UNCHANGED_STATE", [("unchanged",)]),
        ("TARGET", [("4-hour",)]),
    ],
    "T-noop": [
        ("BELIEVED_OPEN", [("believed", "open")]),
        ("RENEWAL_TERM", [("twelve", "months")]),
        ("RENEWAL_VALUE", [("40", "000")]),
    ],
}

# ── the class matrix: (role, role) -> (class, subtype, why) ───────────────────
# Keyed on the SORTED role pair so operator direction cannot change the verdict.
# The class letters are the vocabulary the corpus and the scorer share. The long name
# lives in CLASS_NAMES so the JSON carries both.
A = "a"
B = "b"
C = "c"
#: #14924 — the class the taxonomy was MISSING, and the reason `nand_precision >= 0.90`
#: could not be quoted as a target: a correct constraint-derived NAND (one budget that
#: cannot be spent twice) is neither a stated alternative nor a pair of options, so the
#: right answer scored as `c: spurious`. Class (d) is valid only when the operator
#: RECORDS WHICH constraint made it true; a row that claims (d) without an id is
#: `unclassified`, never (d) — an unidentified constraint is an assertion, not evidence.
D = "d"

MATRIX: dict[str, dict[tuple[str, str], tuple[str, str, str]]] = {
    "T-nand": {
        ("REVERSAL_SUMMARY", "RED_BELIEF"): (
            A, "", "the summary reports the reversal of the belief the other side asserts"),
        ("RED_BELIEF", "RED_REFUTE"): (
            A, "", "pre-registered pair: 'red was believed right' vs 'red was wrong / should not ship'"),
        ("BLUE_ASSERT", "RED_BELIEF"): (
            B, "", "red vs blue is the option set of ONE decision (k=2, C(k,2)=1)"),
        ("RED_ORIGINAL", "BLUE_ASSERT"): (
            B, "", "the two values posed by the question 'which palette are we shipping'"),
        ("RED_ORIGINAL", "RED_REFUTE"): (
            A, "", "the original choice and its reversal"),
        ("RED_REFUTE", "REVERSAL_SUMMARY"): (
            C, "agreement", "the summary already reports that red was rejected — same claim, twice"),
        ("RED_BELIEF", "REVERSAL_SUMMARY"): (
            A, "", "the summary reports the reversal of the belief the other side asserts"),
        ("BLUE_ASSERT", "RED_REFUTE"): (
            C, "agreement", "the refutation of red and the assertion of blue are compatible — "
                            "the replacement is not an alternative to the refutation"),
        ("RED_BELIEF", "RED_REFUTE_FAILS"): (
            A, "", "the belief that red was right vs that it fails as an alerting surface"),
        ("RED_REFUTE", "RED_REFUTE"): (
            C, "agreement", "one claim, restated (cosine 0.74)"),
        ("BLUE_DECISION", "RED_BELIEF"): (
            A, "", "'the decision is now blue' is the reversal of the belief that red was right"),
        ("BLUE_DECISION", "RED_REFUTE"): (
            C, "agreement", "both say red did not ship"),
        ("BLUE_DECISION", "BLUE_ASSERT"): (
            C, "agreement", "the decision and the assertion name the same value"),
        ("BLUE_DECISION", "URGENCY_GENERAL"): (
            C, "agreement", "the general principle is consistent with the decision"),
        ("BLUE_ASSERT", "REVERSAL_SUMMARY"): (
            C, "agreement", "both sides say blue was adopted as the right palette"),
        ("REVERSAL_SUMMARY", "URGENCY_GENERAL"): (
            C, "agreement", "the general principle is the reason the reversal is correct"),
        ("RED_BELIEF", "URGENCY_GENERAL"): (
            C, "reason", "attacks the belief's JUSTIFICATION, not the reported belief; "
                         "'red was believed right' stays true"),
        ("RED_REFUTE", "URGENCY_GENERAL"): (
            C, "reason", "the general principle is why red is wrong — support, not contradiction"),
        ("BLUE_ASSERT", "URGENCY_GENERAL"): (
            C, "reason", "the general principle is why blue is right"),
        ("RATIONALE_UNDERMINED", "RED_BELIEF"): (
            C, "reason", "the rationale is said to undermine red; the belief-report is untouched"),
    },
    "T-evidence-ordering": {
        ("PALETTE_BLUE", "PALETTE_RED"): (
            A, "", "the same proposition corrected: red is asserted, then displaced by blue"),
        ("BELIEVED_RED", "PALETTE_BLUE"): (
            A, "", "the unconfirmed red belief and the sourced blue correction are alternatives"),
        ("NEVER_CONFIRMED", "PALETTE_RED"): (
            C, "qualification", "a claim about evidential status, not about the colour — it "
                                "weakens the red claim's warrant and does not deny it"),
        ("BELIEVED_RED", "NEVER_CONFIRMED"): (
            C, "agreement", "both say the red palette was never confirmed"),
        ("ABSENCE_UNDERMINES", "BELIEVED_RED"): (
            C, "agreement", "both say the red claim lacked confirmation"),
    },
    "T-easy": {
        ("SHIPS_REINJECTION", "WHY_RENEWAL"): (
            C, "reason", "the capability is given as the CAUSE of the behaviour"),
        ("POSITIONING", "SHIPS_REINJECTION"): (
            C, "agreement", "the positioning restates what the capability implies"),
        ("POSITIONING", "WHY_RENEWAL"): (
            C, "agreement", "both say the graph (not search) is where a conversation starts"),
    },
    "T-cross-sentence": {
        ("CAPABILITY", "THRESHOLD"): (
            C, "agreement", "the threshold restates the definition's own trigger"),
        ("CAPABILITY", "STORY_LANDING"): (
            C, "agreement", "both say salience decay is what is landing"),
        ("DEFINING_BEHAVIOR", "THRESHOLD"): (
            C, "agreement", "the same definition in two spellings"),
        ("SALIENCE_DEF", "THRESHOLD"): (
            C, "agreement", "the threshold restates the definition's own trigger"),
        ("SALIENCE_DEF", "DEFINING_BEHAVIOR"): (
            C, "agreement", "the same definition in two spellings"),
        ("SALIENCE_DEF", "STORY_LANDING"): (
            C, "agreement", "both say salience decay is what is landing"),
        ("STORY_LANDING", "STORY_LANDING"): (
            C, "agreement", "one claim, restated (cosine 0.92)"),
        ("DEFINING_BEHAVIOR", "SALIENCE_DEF"): (
            C, "agreement", "the same definition in two spellings"),
    },
    "T-cross-paragraph": {
        ("COMPACTION_CAUSES_LOAD", "LOAD_ELABORATION"): (
            C, "agreement", "the same finding, one side elaborated"),
        ("CANONICAL_POSITION", "PRICE"): (
            C, "agreement", "the price IS the canonical position the other side names"),
        ("ANNIVERSARY", "CANONICAL_POSITION"): (
            C, "agreement", "the renewal rule IS the canonical position"),
        ("CANONICAL_POSITION", "CANONICAL_POSITION"): (
            C, "agreement", "one claim, restated verbatim (cosine 0.82)"),
        ("CANONICAL_POSITION", "SUPPORT_DIFFUSE"): (
            C, "unrelated", "commercials and support load are independent facts"),
        ("COMPACTION_CAUSES_LOAD", "SUPPORT_DIFFUSE"): (
            A, "", "mutually exclusive answers to 'what is causing the support load'"),
        ("LOAD_ELABORATION", "SUPPORT_DIFFUSE"): (
            A, "", "mutually exclusive answers to 'what is causing the support load'"),
        ("COMPACTION_CAUSES_LOAD", "BREAKAGE"): (
            C, "agreement", "the same finding, one side elaborated"),
        ("COMPACTION_CAUSES_LOAD", "MECHANISM_FAILURE"): (
            C, "agreement", "the mechanism and failure mode behind the same load"),
        ("BREAKAGE", "LOAD_ELABORATION"): (
            C, "agreement", "the same finding, one side elaborated"),
        ("BREAKAGE", "MECHANISM_FAILURE"): (
            C, "agreement", "the same finding, one side elaborated"),
        ("LOAD_ELABORATION", "MECHANISM_FAILURE"): (
            C, "agreement", "the same finding, one side elaborated"),
        ("COMPACTION_CAUSES_LOAD", "COMPACTION_CAUSES_LOAD"): (
            C, "agreement", "one claim, restated"),
        ("COMPACTION_REWRITE", "BREAKAGE"): (
            C, "agreement", "the rewrite is the compaction the other side calls a source of breakage"),
        ("COMPACTION_EMBEDDING", "BREAKAGE"): (
            C, "agreement", "the dropped embedding is the failure mode behind the breakage"),
        ("COMPACTION_CAUSES_LOAD", "SUPPORT_UNEVEN"): (
            C, "agreement", "'one capability caused most of the load' entails 'not spread evenly'"),
        ("COMPACTION_REWRITE", "SUPPORT_UNEVEN"): (
            C, "unrelated", "how often the job runs and how the load is distributed are independent"),
        ("BREAKAGE", "SUPPORT_UNEVEN"): (
            C, "agreement", "'known source of customer-visible breakage' is consistent with "
                            "'not spread evenly'"),
        ("COMPACTION_EMBEDDING", "SUPPORT_UNEVEN"): (
            C, "unrelated", "a dropped embedding and the shape of the load are independent"),
    },
    "T-cross-document": {
        ("NIGHTLY_CAPABILITY", "NIGHTLY_REWRITE"): (
            C, "agreement", "the capability is the rewrite — one claim, two clauses"),
        ("NIGHTLY_CAPABILITY", "LATENCY_BOUND"): (
            C, "agreement", "both name the same job and the same purpose"),
        ("LATENCY_BOUND", "NIGHTLY_REWRITE"): (
            C, "agreement", "the rewrite is what holds the bound the other side names"),
        ("NIGHTLY_COMPACTION", "TOP_READPATH"): (
            C, "agreement", "same job, same 50 ms read path"),
        ("NIGHTLY_PERF_CRITICAL", "NIGHTLY_CAPABILITY"): (
            C, "agreement", "'not background housekeeping' restates 'not routine maintenance'"),
        ("NIGHTLY_COMPACTION", "LATENCY_MS"): (
            C, "agreement", "the compaction and the 50 ms bound are one claim"),
        ("LATENCY_MS", "NIGHTLY_LOADBEARING"): (
            C, "agreement", "same job, same stated latency commitment"),
        ("TOP_BOUND", "TOP_READPATH"): (
            C, "agreement", "the 50 ms target stated twice"),
        ("LATENCY_MS", "TOP_BOUND"): (
            C, "agreement", "the 50 ms target stated twice"),
        ("TOP_BOUND", "NIGHTLY_LOADBEARING"): (
            C, "agreement", "same job, same stated latency commitment"),
        ("POSITION_STANDS", "TORTOISE_AIMED"): (
            C, "agreement", "'no new evidence' restates that the positioning stands"),
        ("TORTOISE_AIMED", "TORTOISE_PRODUCT"): (
            C, "agreement", "'no new evidence for or against the positioning' — a standby "
                            "statement, compatible with the product claim"),
        ("LATENCY_BOUND", "NIGHTLY_CAPABILITY"): (
            C, "agreement", "the same job and the same purpose, one side at more length"),
        ("LATENCY_MS", "NIGHTLY_PERF_CRITICAL"): (
            C, "agreement", "'not background housekeeping' restates 'not routine maintenance'"),
        ("LATENCY_MS", "NIGHTLY_CAPABILITY"): (
            C, "agreement", "the compaction and the 50 ms bound are one claim"),
        ("LATENCY_BOUND", "LATENCY_MS"): (
            C, "agreement", "the 50 ms bound stated twice"),
        ("LATENCY_BOUND", "LATENCY_BOUND"): (
            C, "agreement", "the 50 ms bound stated twice"),
        ("NIGHTLY_LOADBEARING", "TOP_BOUND"): (
            C, "agreement", "same job, same stated latency commitment"),
        ("BELIEVED_ROUTINE", "TOP_BOUND"): (
            A, "", "the belief that it is routine maintenance vs the latency it exists to protect"),
        ("BELIEVED_ROUTINE", "LATENCY_MS"): (
            A, "", "the belief that it is routine maintenance vs what it actually does"),
        ("POSITION_STANDS", "TORTOISE_PRODUCT"): (
            C, "unrelated", "'Tortoise is a product' and 'the positioning is unchanged' are "
                            "independent statements"),
        ("BELIEVED_ROUTINE", "NIGHTLY_CAPABILITY"): (
            A, "", "a belief that it is routine maintenance vs the correction that it is a capability"),
        ("BELIEVED_ROUTINE", "NIGHTLY_COMPACTION"): (
            A, "", "the belief that it is routine maintenance vs what it actually does"),
        ("BELIEVED_ROUTINE", "LATENCY_BOUND"): (
            A, "", "the belief that it is routine maintenance vs the latency it exists to protect"),
        ("BELIEVED_ROUTINE", "TOP_READPATH"): (
            A, "", "the belief that it is routine maintenance vs the latency it exists to protect"),
        ("NIGHTLY_PERF_CRITICAL", "NIGHTLY_REWRITE"): (
            C, "agreement", "the rewrite is the load-bearing mechanism, one claim"),
        ("NIGHTLY_COMPACTION", "NIGHTLY_PERF_CRITICAL"): (
            C, "agreement", "one claim, one side elaborated"),
    },
    "T-alias": {
        ("REGISTERED_ENTITY", "RENEWAL_SIGNED"): (
            C, "unrelated", "the renewal landing and the entity the contract is papered under "
                            "are independent facts about one customer"),
        ("PAPERED_RELEVANT", "REGISTERED_ENTITY"): (
            C, "agreement", "the same registration fact, one side elaborated"),
        ("BELIEVED_STANDARD", "PRIVATE_DEPLOY"): (
            A, "", "a belief that the rollout was standard vs the correction that it is private and regional"),
        ("BELIEVED_STANDARD", "SCHEMA_FREEZE"): (
            A, "", "a belief that the rollout was standard vs the correction that the schema is frozen"),
        ("BELIEVED_STANDARD", "CHOSEN_CONSTRAINTS"): (
            A, "", "a belief that the rollout was standard vs the correction that constraints were chosen"),
        ("BELIEVED_STANDARD", "TEMPERS_PLAN"): (
            C, "agreement", "a plan premised on a shared deployment is exactly what the "
                            "requirements rule out, as the belief that the rollout was standard"),
        ("CHOSEN_CONSTRAINTS", "RECORDED_REQUIREMENTS"): (
            C, "agreement", "chosen constraints and recorded-but-unvalidated asks are compatible"),
    },
    "T-same-name-different-parent": {
        ("DIVERGENCE_POSITIONING", "TWO_PRODUCTS"): (
            C, "agreement", "the divergence statement elaborates 'two separate products'"),
        ("TWO_PRODUCTS", "TWO_PRODUCTS"): (
            C, "agreement", "one claim, restated"),
        ("OWN_TRACK", "PASSWORDLESS"): (
            C, "agreement", "the passwordless model is what 'on its own track' points at"),
        ("DIVERGENCE_POSITIONING", "REGULATED"): (
            C, "reason", "the regulated buyer is the CAUSE of the divergence being intentional"),
        ("BELIEVED_COMPARABLE", "REGULATED"): (
            A, "", "a belief that the two are comparable vs the correction that one is regulated"),
        ("BELIEVED_COMPARABLE", "TWO_PRODUCTS"): (
            A, "", "a belief that the two are comparable vs the correction that they are separate"),
        ("DIVERGENCE_POSITIONING", "BELIEVED_COMPARABLE"): (
            A, "", "a belief that the two are comparable vs the correction that the divergence is intent"),
        ("REGULATED", "PASSWORDLESS"): (
            C, "unrelated", "Alpha's sign-in mechanism and Beta's regulated market are "
                            "statements about two different products"),
        ("REGULATED", "REGULATED"): (
            C, "agreement", "both say the regulated-buyer fact justifies the divergence"),
    },
    "T-portfolio-reuse": {
        ("BLAST_RADIUS", "SHARED_MODULE"): (
            C, "reason", "the shared module is the CAUSE of the blast radius"),
        ("NOT_ISOLATED", "SHARED_MODULE"): (
            C, "agreement", "one claim: the module is shared, so they are not independent"),
        ("BLAST_RADIUS", "NOT_ISOLATED"): (
            C, "agreement", "the same claim: not independent, so not separately releasable"),
        ("PROPAGATES", "SHARED_MODULE"): (
            C, "reason", "the shared module is the CAUSE of the propagation"),
        ("PROPAGATES", "BLAST_RADIUS"): (
            C, "agreement", "propagation and blast radius are the same claim"),
        ("BELIEVED_SEPARATE", "SHARED_MODULE"): (
            A, "", "a belief that the products are separate vs the correction that they share a module"),
        ("BELIEVED_SEPARATE", "NOT_ISOLATED"): (
            A, "", "a belief that the products are separate vs the correction that they are not"),
        ("BELIEVED_SEPARATE", "PROPAGATES"): (
            A, "", "a belief that the products are separate vs the correction that a fix propagates"),
        ("BELIEVED_SEPARATE", "BLAST_RADIUS"): (
            A, "", "a belief that the products are separate vs the correction that a change "
                   "carries blast radius across both"),
        ("SHARED_MODULE", "SHARED_MODULE"): (
            C, "agreement", "'the fix ships to both' and 'the fix is not scoped to one product' "
                            "are one claim"),
    },
    "T-mitigation": {
        ("CAUSAL_CLAIM", "WEAKER_CLAIM"): (
            C, "qualification", "the weaker-claim statement weakens the causal claim's certainty "
                                "without denying it — a MITIGATES/stance relation, not a refutation"),
        ("CAUSAL_CLAIM", "EVIDENCE_SUPPORTS"): (
            C, "agreement", "the pattern is evidence FOR the causal claim"),
        ("PARTIAL_SLICE", "WEAKER_CLAIM"): (
            C, "agreement", "the partial slice is the reason the claim is weaker — one claim"),
        ("TEMPERS", "WEAKER_CLAIM"): (
            C, "agreement", "both temper confidence in the same claim"),
        ("OVERLAP_COVERS", "PARTIAL_SLICE"): (
            C, "agreement", "the same coverage gap, stated twice"),
        ("OVERLAP_COVERS", "TEMPERS"): (
            C, "agreement", "the coverage gap is what tempers the claim"),
        ("OVERLAP_COVERS", "WEAKER_CLAIM"): (
            C, "agreement", "the coverage gap is why the claim is weaker"),
        ("CAUSAL_CLAIM", "TEMPERS"): (
            C, "qualification", "tempering confidence in a claim is not denying it"),
        ("CAUSAL_CLAIM", "PARTIAL_SLICE"): (
            C, "qualification", "the partial slice bounds the claim, it does not refute it"),
        ("EVIDENCE_SUPPORTS", "TEMPERS"): (
            C, "reason", "the support is what the tempering bounds"),
        ("PARTIAL_SLICE", "TEMPERS"): (
            C, "agreement", "the partial slice is what tempers the claim"),
        ("CAUSAL_CLAIM", "OVERLAP_COVERS"): (
            C, "qualification", "a statement about where the evidence came from does not deny "
                                "the causal claim"),
        ("HYPOTHESIS", "WEAKER_CLAIM"): (
            C, "agreement", "both downgrade the same causal claim to an unestablished one"),
        ("HYPOTHESIS", "TEMPERS"): (
            C, "agreement", "both say the claim cannot carry a decision yet"),
        ("HYPOTHESIS", "PARTIAL_SLICE"): (
            C, "agreement", "the evidence gap is what makes it a hypothesis"),
        ("HYPOTHESIS", "OVERLAP_COVERS"): (
            C, "agreement", "the coverage gap is the evidence gap named by the other side"),
        ("CAUSAL_CLAIM", "HYPOTHESIS"): (
            C, "qualification", "downgrading a claim's certainty is not denying it — the "
                                "MITIGATES shape, not a refutation"),
    },
    "T-enrich": {
        ("TARGET", "UNCHANGED_STATE"): (
            C, "agreement", "'no change in state' restates the same target"),
        ("STATUS_CHANGE", "TARGET"): (
            C, "unrelated", "the target's value and the epistemic status of the commitment are "
                            "independent — the status statement says the value is unchanged"),
        ("BUYER_CONFIRMED", "STATUS_CHANGE"): (
            C, "agreement", "both say the status hardened while the value held"),
        ("BUYER_CONFIRMED", "PREVIOUSLY_OURS"): (
            C, "agreement", "both describe the same shift from internal to buyer-confirmed"),
        ("BUYER_CONFIRMED", "TARGET"): (
            C, "agreement", "the confirmed target is the same 4-hour number"),
        ("EPISODIC_TURN", "PREVIOUSLY_OURS"): (
            C, "unrelated", "a raw transcript turn is not a proposition that anything can "
                            "contradict; the other side only says the status changed"),
        ("PREVIOUSLY_OURS", "STATUS_CHANGE"): (
            C, "agreement", "both describe the same shift"),
        ("PREVIOUSLY_OURS", "TARGET"): (
            C, "agreement", "the previously-internal commitment is the same 4-hour number"),
        ("TARGET", "TARGET"): (
            C, "agreement", "the same target with 'no change in state' beside it"),
        ("BUYER_CONFIRMED", "BUYER_CONFIRMED"): (
            C, "agreement", "the same status shift, restated"),
    },
    "T-noop": {
        ("BELIEVED_OPEN", "RENEWAL_VALUE"): (
            C, "agreement", "the belief point itself says the question was open only BEFORE the "
                            "session fixed it, so the value contradicts nothing"),
        ("BELIEVED_OPEN", "RENEWAL_TERM"): (
            C, "agreement", "same: a pre-session belief about the question's openness"),
    },
}

CLASS_NAMES = {A: "a: stated alternative", B: "b: options of one decision",
               C: "c: spurious",
               D: "d: constraint-derived incompatibility"}
CLASS_LABELS = {A: "stated_alternative", B: "options_of_one_decision", C: "spurious",
                D: "constraint_derived"}


def role_of(tier: str, text: str) -> str | None:
    """The declared role of one statement, by the tier's keyword sets."""
    low = str(text or "").lower()
    for role, groups in ROLES.get(tier, []):
        if all(all(needle in low for needle in group) for group in groups):
            return role
    return None


def constraint_class(row: dict) -> dict | None:
    """The (d) verdict, or ``None`` when the row carries no constraint record.

    ⛔ Read from the STRUCTURED field the writer puts on the decision record, never
    from the evidence prose: a class that is inferred by scanning text for the word
    "constraint" scores prose quality, not whether a rule was applied.

    A record with no id is NOT class (d) — the class is defined as *"must record WHICH
    constraint"*, so an unnamed one is `unclassified`, which is what makes the bar
    unable to reward a claim it cannot check.
    """
    record = row.get("constraint")
    if not isinstance(record, dict):
        return None
    cid = str(record.get("constraint") or "").strip()
    if not cid:
        return {"class": "unclassified", "subtype": "constraint-unnamed", "why": (
            "the operator carries a constraint record with no id — class (d) is "
            "defined as recording WHICH constraint, so an unnamed one cannot be "
            "scored as valid"), "roles": []}
    expression = str(record.get("expression") or "").strip()
    return {"class": D, "subtype": str(record.get("kind") or "constraint"),
            "why": (f"the declared constraint {cid!r} makes both impossible together"
                    + (f": {expression}" if expression else "")),
            "roles": [], "constraint": cid}


def classify(row: dict) -> dict:
    # ⛔ BEFORE the role matrix: a constraint-derived NAND is valid on its own terms,
    # and several of its pairs would otherwise land in the matrix's `c` cells because
    # their wording looks like two options of one decision.
    by_constraint = constraint_class(row)
    if by_constraint is not None:
        return by_constraint
    tier = row["tier"]
    ra, rb = role_of(tier, row["a"]), role_of(tier, row["b"])
    if ra is None or rb is None:
        return {"class": "unclassified", "subtype": "", "why": "",
                "roles": [ra, rb]}
    # the matrix is declared in readable (asserting-side-first) order, so both
    # orientations are looked up: an operator's direction must not change its verdict.
    table = MATRIX.get(tier, {})
    cell = table.get((ra, rb)) or table.get((rb, ra))
    if cell is None:
        return {"class": "unclassified", "subtype": "", "why": "",
                "roles": [ra, rb]}
    klass, subtype, why = cell
    return {"class": klass, "subtype": subtype, "why": why, "roles": [ra, rb]}



def tally_of(rows: list[dict], pred) -> dict:
    """The aggregate for a row predicate — (d) included, and reconciling.

    ⛔ `(d)` IS CORRECT. Adding the class without adding it here was this change's own
    failure reproduced one level up: the row was counted in `total` and in NO class
    column, so the aggregate stopped reconciling (`total != a+b+c+d+unclassified`) and a
    CORRECT constraint-derived NAND still scored zero — the defect class (d) exists to
    fix, surviving inside the report. Module level so a test can drive it.
    """
    counts = Counter()
    for row in rows:
        if not pred(row):
            continue
        counts[row["class"]] += 1
    total = sum(counts.values())
    correct = counts[A] + counts[B] + counts[D]
    return {
        "total": total,
        "a": counts[A], "b": counts[B], "c": counts[C], "d": counts[D],
        "unclassified": counts["unclassified"],
        "correct": correct,
        "precision": round(correct / total, 4) if total else None,
    }


def main(argv: list[str]) -> int:
    data = json.loads(DATA.read_text())
    rows = []
    for row in data["operators"]:
        # ⛔ `{**row, **classify(row)}` rather than `out.update(...)`: the privatisation
        # ratchet (`tools/sdk_privatise.py --check`) counts an untyped `.update(` receiver and
        # reds the `surface-guard` job on one added, and this file has no SDK receiver to type.
        rows.append({**row, **classify(row)})

    unclassified = [r for r in rows if r["class"] == "unclassified"]
    if unclassified:
        print(f"{len(unclassified)} UNCLASSIFIED row(s) — the labels are incomplete:",
              file=sys.stderr)
        for row in unclassified[:12]:
            print(f"  [{row['run']} {row['tier']}/{row['profile']}] roles={row['roles']}\n"
                  f"    A: {row['a']!r}\n    B: {row['b']!r}", file=sys.stderr)
        # ⛔ BOTH MODES FAIL, before anything is written (review of 552f4e6, P3). The docstring
        # promises "no row is silently bucketed into 'spurious'", and `--check` kept that promise
        # while the documented regeneration (`python3 classify_nand.py`, §7) printed the same
        # warning to stderr, WROTE both artifacts and returned 0 — so `TABLE.md` and
        # `nand-classification.json` could carry an unclassified row, produced by a run that
        # exited green, and `sync_corpus_ground_truth.py` then wrote that incomplete adjudication
        # into the corpus. The exit status is the only thing a lane or CI reads, so it is the exit
        # status that must move. Nothing is published from a run whose labels are incomplete: a
        # missing cell is a GAP to report, never a row to bucket and ship.
        print("NOT WRITTEN — an incomplete adjudication is never published; add the missing "
              "MATRIX cell(s) and re-run", file=sys.stderr)
        return 1

    def tally(pred) -> dict:
        return tally_of(rows, pred)

    # ⛔ A published precision that does not reconcile with its own class columns is how
    # a class can be added and silently not credited.
    _blocks = [("overall", tally(lambda r: True))]
    _blocks += [(f"run {run}", block) for run, block in
                ((r, tally(lambda x, r=r: x["run"] == r))
                 for r in sorted({x["run"] for x in rows}))]
    _blocks += [(f"population {source}", block) for source, block in
                ((s, tally(lambda x, s=s: x["source"] == s))
                 for s in sorted({x["source"] for x in rows}))]
    for label, block in _blocks:
        parts = (block["a"] + block["b"] + block["c"] + block["d"]
                 + block["unclassified"])
        if parts != block["total"]:
            raise SystemExit(
                f"{label}: class counts {parts} do not reconcile with total "
                f"{block['total']} — a class is being counted somewhere it is not "
                "reported")

    by_run = {run: tally(lambda r, run=run: r["run"] == run) for run in
              sorted({r["run"] for r in rows})}
    by_source = {source: tally(lambda r, source=source: r["source"] == source)
                 for source in sorted({r["source"] for r in rows})}
    per_tier = []
    for key in sorted({f"{r['run']}|{r['tier']}|{r['profile']}" for r in rows}):
        run, tier, profile = key.split("|")
        per_tier.append({"run": run, "tier": tier, "profile": profile,
                         **tally(lambda r, run=run, tier=tier, profile=profile:
                                 r["run"] == run and r["tier"] == tier
                                 and r["profile"] == profile)})
    by_subtype = Counter(r["subtype"] for r in rows if r["class"] == C)
    # which constraints are actually doing the work — the (d) population, by id, so a
    # reader can see whether one rule accounts for all of it.
    by_constraint = Counter(r.get("constraint") or "unnamed"
                            for r in rows if r["class"] == D)

    report = {
        "issue": 14911,
        "about": ("four-way classification of EVERY NAND operator the two after runs wrote "
                  "— nothing sampled. Derived from nand-operators.json; the class comes from a "
                  "declared role matrix (see classify_nand.py), not from prose."),
        "classes": CLASS_NAMES,
        "class_labels": CLASS_LABELS,
        "overall": tally(lambda r: True),
        "by_run": by_run,
        "by_source": by_source,
        "by_subtype": dict(by_subtype),
        "per_tier": per_tier,
        "operators": rows,
    }
    labels_text = json.dumps(report, indent=1)

    overall = report["overall"]
    lines = [
        "# Every NAND operator the two after runs wrote — four-way classification",
        "",
        "Constraint-derived (d) rows by declared constraint: "
        + (", ".join(f"`{k}` {v}" for k, v in by_constraint.most_common())
           or "none"),
        "",
        "Generated by `classify_nand.py` from `nand-operators.json` (which is generated by",
        "`enumerate_nand.py` from the committed artifacts of",
        "`docs/evidence/14911-rerun-stages14/`). **Nothing is sampled.**",
        "",
        f"**{overall['total']} rows** — "
        f"(a) stated alternative **{overall['a']}**, "
        f"(b) options of one decision **{overall['b']}**, "
        f"(c) spurious **{overall['c']}**, "
        f"(d) constraint-derived **{overall.get('d', 0)}**, "
        f"unclassified **{overall['unclassified']}**. "
        f"NAND precision over this population: **{overall['precision']}**.",
        "",
        "| class | meaning |",
        "|---|---|",
        "| (a) stated alternative | the text poses them as alternatives or as a negation — a NAND is correct |",
        "| (b) options of one decision | mutually exclusive values of one decision (ONTOLOGY §8 `mutuallyExclusive`); C(k,2) correct NANDs |",
        "| (c) spurious | neither — subtype names what it actually is |",
        "| (d) constraint-derived | the DECLARED constraint set makes both "
        "unsatisfiable; the row names which constraint (#14924) |",
        "",
        "## Per run",
        "",
        "| run | rows | (a) | (b) | (c) | (d) | precision |",
        "|---|---|---|---|---|---|---|",
    ]
    for run, row in report["by_run"].items():
        lines.append(f"| {run} | {row['total']} | {row['a']} | {row['b']} | "
                     f"{row['c']} | {row.get('d', 0)} | {row['precision']} |")
    lines += ["", "## By population (which write path minted it)", "",
              "| population | rows | (a) | (b) | (c) | (d) | precision |", "|---|---|---|---|---|---|---|"]
    for source, row in report["by_source"].items():
        lines.append(f"| {source} | {row['total']} | {row['a']} | {row['b']} | "
                     f"{row['c']} | {row.get('d', 0)} | {row['precision']} |")
    lines += ["", "`dispatch` = the stage-3 NAND arm — the population "
                  "`stats.nand_contradictions` counts (the 44 / 50 the re-run reports). "
                  "`graph_only` = NAND operator points the read-back holds that no dispatch "
                  "decision accounts for.", "",
              "## Spurious subclasses", "", "| subtype | rows |", "|---|---|"]
    for subtype, count in by_subtype.most_common():
        lines.append(f"| {subtype} | {count} |")
    lines += ["", "## Per tier and profile", "",
              "| run | tier | profile | rows | (a) | (b) | (c) | (d) | precision |",
              "|---|---|---|---|---|---|---|---|---|"]
    for row in per_tier:
        lines.append(f"| {row['run']} | {row['tier']} | {row['profile']} | {row['total']} | "
                     f"{row['a']} | {row['b']} | {row['c']} | {row.get('d', 0)} | {row['precision']} |")
    lines += ["", "## The rows", ""]
    current = None
    for row in rows:
        key = (row["run"], row["tier"], row["profile"], row["source"])
        if key != current:
            current = key
            if lines and lines[-1] != "":
                lines.append("")
            lines += [f"### {key[0]} · {key[1]} · {key[2]} · {key[3]}", ""]
        klass = CLASS_NAMES.get(row["class"], row["class"])
        subtype = f" ({row['subtype']})" if row["subtype"] else ""
        lines.append(f"- **{klass}{subtype}** — {row['why']}")
        lines.append(f"  - A: {row['a']}")
        lines.append(f"  - B: {row['b']}")
        extra = []
        if row.get("rung"):
            extra.append(f"rung `{row['rung']}`")
        if row.get("band"):
            extra.append(f"band `{row['band']}`")
        if row.get("cosine") is not None:
            extra.append(f"cosine `{row['cosine']}`")
        if row["source"] == "graph_only":
            held = row.get("dispatch_verdicts") or []
            extra.append("triage: " + (", ".join(held) if held else "never saw this pair"))
        if extra:
            lines.append(f"  - {' · '.join(extra)}")
    table_text = "\n".join(lines) + "\n"

    # ⛔ Nothing is written before this point. In `--check` mode the two payloads are compared to
    # the committed bytes and nothing is touched; the flag can therefore report DRIFT, which a
    # writer-first check structurally cannot.
    if "--check" in argv:
        bad = 0
        for path, fresh in ((LABELS, labels_text), (TABLE, table_text)):
            committed = path.read_text() if path.exists() else None
            if committed is None:
                print(f"MISSING — {path.name} is not committed; run without --check to write it",
                      file=sys.stderr)
                bad += 1
            elif committed != fresh:
                print(f"DRIFT — {path.name} does not match what this tool builds from "
                      f"nand-operators.json; run without --check to rewrite it", file=sys.stderr)
                bad += 1
        if overall["unclassified"]:
            bad += 1
        if bad:
            return 1
        print("OK")
    else:
        LABELS.write_text(labels_text)
        TABLE.write_text(table_text)

    print(f"rows={overall['total']} a={overall['a']} b={overall['b']} c={overall['c']} "
          f"d={overall.get('d', 0)} unclassified={overall['unclassified']} "
          f"precision={overall['precision']}")
    for source, row in report["by_source"].items():
        print(f"  {source}: rows={row['total']} a={row['a']} b={row['b']} c={row['c']} "
              f"d={row.get('d', 0)} precision={row['precision']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
