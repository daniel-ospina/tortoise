"""S5 Job 1 remainder (#11237) — the narrative relation WRITE path.

WHY THIS MODULE EXISTS
----------------------
`#10999` built the `relations` channel as **transport only**: `execute_embed`
validates the narrative's entity↔entity assertions into
``result["relations"]`` (``extractor_v2._assemble_relations``) and **nothing
consumed it**. A story that states *"the retry storm causes the deadline
slip"* produced no edge between the two Objects, so the graph held the two
entities and neither of the claims the story made about them.

This module is that consumer. It is deliberately the LAST step of the write
path, after the entities exist: a relation names two entity **names**, and an
edge needs two **graph ids**.

THE ONE RULE: THE REGISTRY DECIDES WHICH WRITE PATH APPLIES
-----------------------------------------------------------
``pack_registry.relation_write_paths`` states of itself that it is *"the ONE
place that decides which declared paths apply"*. This module **consumes** that
verdict — it never re-derives a writability table of its own:

  * the MECHANISM a relation's verb declares comes from
    ``pack_registry.declared_mechanisms`` (the pack row for the predicate, else
    ONTOLOGY §8's ``SEMANTICS_MECHANISMS`` for its meaning);
  * the PATHS come from ``relation_write_paths({"predicate": …, "mechanism":
    …})``;
  * the DIRECTION a stated meaning records comes from
    ``pack_registry.SEMANTICS_DIRECTIONS`` (``causes``/``supports`` → ``->``,
    ``mutuallySupportive`` → ``<->`` …), the SAME one map ONTOLOGY §8 rules;
  * an empty verdict is a REFUSAL, and it is NAMED — never a silent drop and
    never an edge written anyway.

Two things are decided here, and neither is a re-derivation of the registry's
answer:

  1. **Which WRITER the licensed path reaches.** ``structural`` is written
     through ``sdk.link_entities`` (the approved surface's one linking verb,
     ``beta-sdk-surface.md`` row 19), which routes a structural predicate to
     ``create_edge`` — a plain, ``MERGE``-based, record-carried edge
     (``RECORD_CARRIED_STRUCTURAL_RELS``). ``operator`` cannot be honoured
     here, because these endpoints are **Objects, not Points**: ONTOLOGY §3.9
     licenses a carrying operator *iff* there is a mitigation or the edge is
     Point↔Point support/contradict, and the operator writer resolves
     ``:Point`` endpoints only. So a relation the registry binds by mechanism
     is written as the **operator-less half** of that mechanism —
     ``create_direct_edge`` with the meaning riding ``label`` — which is the
     ontology's own plain-edge shape (v3.5 §8 / plan §5.3) and the same
     record-carried family (``DirectEdgeCreated``). It is NOT a second operator
     producer, and it is NOT a structural predicate invented on top of a
     meaning.
  2. **Which declared HIERARCHY the stated pair belongs to.** When a loaded
     pack declares a hierarchy over the pair's two KINDS,
     ``pack_hierarchy.plan_hierarchy_edges`` is the oracle: the declared
     predicate is written instead of the story's verb, because the declaration
     is the pack's own statement about how those levels relate. This is the
     seam ``#11001`` documented but never called (measured: no write-path call
     site existed), and it is fed **only** by the pairings the narrative
     actually stated — never by a kind cross-product, which is the invented
     edge ``pack_hierarchy`` exists to refuse.

IDENTITY IS ``(name, kind)`` AND AN AMBIGUOUS ENDPOINT IS NEVER GUESSED THROUGH
-------------------------------------------------------------------------------
``#11235``: an endpoint names a **name**, and Layer-1 identity is
``(name, kind)``. When this capture wrote two DISTINCT nodes under one name
(same name, different kinds — an Object and a Subject), the name denotes both
and neither is chosen: the relation is dropped and the reason names the
collision. ``extractor_v2`` already warns that the endpoint *is* ambiguous;
this is the half that declines to settle it.

⛔ #10000 (P0) — WHAT THIS PATH MAY CARRY
-----------------------------------------
The write consumes the **typed relation** only: two ids, a verb, and (when the
model stated one) a Layer-2 meaning from the CLOSED vocabulary. It never
touches the story's text, ``summary``, ``_searchText`` or the transcript — the
relation record it is handed was already stripped to those fields by
``_assemble_relations``, and nothing here adds a property to the edge. A write
path that re-introduced narrative prose into FalkorDB is the regression
``#10000`` exists to prevent.

IDEMPOTENCE
-----------
Both bare-edge writers are ``MERGE``-based (``create_edge``'s own docstring
states the edge is the merge target; ``create_direct_edge`` is a bare-pattern
MERGE with attribute SET), and the operator arm probes for an existing
equivalent live binary operator (``sdk._find_live_binary_operator``) before
calling ``_create_operator``, so re-finalising the same batch reuses the same
edge or operator rather than minting a duplicate. ⚠️ The JOURNAL is not
idempotent and is not meant to be: each write appends one record descriptor,
exactly as every other structural write in the repo does — idempotence here is
about the graph edge/operator.

The plan half of that key is per writer, and the three are NOT the same key:
the structural writer dedups on ``(predicate, src, dst)``, the direct writer
on ``(mechanism, src, dst)`` — the stated verb is deliberately not in the
second, which is why a second meaning over one pair is a recorded FOLD (see
``RelationEdge.folded``) rather than a second edge — and the operator writer
dedups on ``(mechanism, label, src, dst)`` (with equivalent direction).

DIRECTION IS CONSUMED, NOT DEFAULTED
------------------------------------
``create_direct_edge``'s CYCLE-25 default is ``direction=None →
"bidirectional"`` for IMPL, so a one-way statement (*"the retry storm causes
the deadline slip"*) would be stored as belief flowing BOTH ways unless the leg
supplies the direction the statement already declares. It does:
:func:`_direction_for` reads ``pack_registry.SEMANTICS_DIRECTIONS`` — ONTOLOGY
§8's RULED table (``causes``/``supports`` → ``->``, ``mutuallySupportive`` →
``<->``, ``related`` → ``-``) — from the ROW first and then from the MEANING in
the order it is declared: the pack relation row's own resolved ``direction:``
(``pack_registry.declared_directions`` → ``effective_direction``, the ONE
per-row resolver ``tools/pack_relation_census.py`` asks — a DIFFERENTIATING
declared token outranks the meaning, so ``blocks``/``holds`` (both
``direction: "<-"``) are written ``<-`` and not their meanings' ``->``), then
the row's own ``semantics:`` (``declared_meanings``, the same row that supplies
the mechanism and canonicalised through ``SEMANTICS_TRANSITION``), then the
meaning riding the edge (``label``, which is the story's verb), then the verb
itself, then the record's ``semantics`` gloss, and only for a meaning that
declares NO direction does it fall back to ``_DIRECTION_STATED`` (the model's
one-way token: a stated relation runs ``src → dst``). The row comes first —
its ``direction:`` AND its meaning, in that order — because it is the
DECLARATION that licensed the write — the authority ``_mechanism_for`` already
consults for the mechanism half of the same triple (#7852) — and because
keying on the model's optional gloss made the stored direction
non-deterministic: the same pack verb landed ``-`` when the model restated the
gloss and ``->`` when it did not. ⛔ Reading the meaning but not the row's own
token is the inversion this paragraph used to describe: it wrote ``->`` on the
two shipped rows that declare ``<-`` and left the writer disagreeing with the
census about a row (#11548 review, P1). The value rides
``link_entities(direction=…)`` onto the direct arm, and the written row records
it, so a reader can tell a one-way stated claim from a writer default without
re-deriving it. ``live.direction_flows`` reads it back unchanged.

⚠️ The STRUCTURAL arm (``create_edge``) has no direction slot at all —
``link_entities`` REFUSES ``direction`` on that arm (#4282) rather than
dropping it — so a structural Object→Object edge carries no direction property
and ``direction`` is ``None`` on those rows. That is the writer's contract, not
a default chosen here: no EP belief flows along a structural edge.

WHICH END GOES WHERE IS DECIDED BY THE DECLARATION, NOT BY WORD ORDER (#14304)
----------------------------------------------------------------------------
The stated relation arrives in the order the sentence was written in — ``src``
is the sentence's subject — and that order is NOT the predicate's meaning. For
``ownedBy`` the two disagree: §3.6 and ``SEMANTICS_DIRECTIONS`` read
``x --ownedBy--> y`` as *y owns x*, and every shipped declaration puts the
``:Subject`` (the owner) on the TARGET side (``packs/dev``: ``core:goal ->
Subject``) — the same shape ``projection.edges.create_owned_by(entity_id,
subject_id)`` writes and the side ``SDK._get_owned_entities`` reports as owned.
(That door is one-sided no longer: since #14852 it traverses both orientations
and reports a subject-as-source row as ``direction:"out"``. The redirect below
does not depend on that read either way — the declared sense is §3.6's ruling.)
This leg used to
pass the stated order straight through, so a corpus sentence *"Marta owns the
log"* became an assertion that the LOG owns MARTA — both endpoints legal, so
``#11656``'s pair leg cannot see it, and nothing else asked.

So before any arm is chosen, :func:`_declared_orientation` asks
``relation_guards.orient_declared_pair`` — the ONE reader of the packs'
declarations — which side each end belongs on. A pair the declarations put the
other way round is **REDIRECTED, not dropped** (``docs/ax/ax-principles.md``
§1): the edge is written with the declared orientation, the correction rides
``RelationEdge.orientation`` onto the receipt row and the warnings channel, and
``apply_relation_edges`` counts it in ``reoriented``. Nothing is refused, and no
predicate is substituted — the ENDS move, the meaning does not.

⛔ The abstention is the common case and is deliberate: a predicate whose
declared ends are both KINDS (``hasPart: dev:theme -> dev:epic``) is left to the
pair leg, and a pair with a ``:Subject`` on BOTH ends ("Dev manages Marta") is
not something the declaration can orient. See that function's residuals.

ACCOUNTING
----------
``written + dropped + folded`` reconciles with the stated population, on EVERY
arm — including the four where it did not (#11548 round 3 P2 + review F3) — with
TWO disclosed exceptions, named in the bullets below and repeated here so the
headline cannot be read as unqualified: (a) two statements that the ORIENTATION
leg (``#14304``) folds into one edge, and (b) two CONTAINMENT spellings over one
pair that the containment re-predication leg unifies (``contains`` / ``hasPart``
/ ``partOfSprint``), each report ``written=1`` for a stated population of
``2``.

* a refused edge that carried a fold reports one drop per LOST MEANING (never a
  bare "1 drop" for two statements);
* a second, DIFFERENT stated verb over a declared hierarchy pair is a recorded
  fold on the declared edge rather than a silent ``continue``;
* ONE statement yields at most ONE accounted outcome. A pack that declares a
  kind pair on BOTH legs used to land the structural edge AND record a drop for
  the operator one — the same statement reported written and lost, ``2`` for a
  population of ``1``. The operator declaration is a fact about the PACK
  (``pack_hierarchy.hierarchy_diagnostics`` is its named home), so it is
  reported only when nothing for that statement landed;
* a literal REPEAT of the same statement counts ONCE on every arm. The landing
  arms already deduped it (one edge, no meaning lost —
  ``extractor_v2._assemble_relations`` dedups it upstream as well); the drop
  arms used to append per repetition and report ``dropped=2`` for a population
  the landing arms call ``1``. :func:`_drop_once` applies the same identity to
  them.
* ⚠️ TWO statements that become the SAME edge after the ORIENTATION leg ran
  (``A owns B`` and ``B --ownedBy--> A``, #14304) are the same edge and count
  once, exactly as a literal repeat does — the second one hits the plan's
  identity key AFTER the ends were oriented, so it is deduped rather than
  planned as a second, opposite edge. Before #14304 the two produced two
  mutually-contradicting edges; that was the defect, not the accounting. Named
  here because it is one of two places a reader reconciling ``written + dropped
  + folded`` against the STATED population can see ``1`` for ``2`` statements
  without a fold or a drop to explain it (the other is the effective-spelling
  bullet below), and the explanation is this bullet.
  ⚠️ **THE DECLARATION IS ON THE FIRST STATEMENT OF A PAIR, so it is
  ORDER-DEPENDENT** (measured, #14790 review): the same two statements stated
  ``A owns B`` then ``B --ownedBy--> A`` and stated in the OTHER order write the
  identical edge in the identical orientation, but only the first ordering
  records ``orientation`` on the row (and the ``RE-ORIENTED`` warning / the
  ``reoriented`` count); in the second, the already-correct spelling is kept and
  the reversed one is deduped, so a redirect WAS computed and applied and is
  nowhere in the receipt. Nothing is mis-written — the graph result is identical
  — but a reader auditing "was every correction declared?" must read this
  sentence, not the count.
* ⚠️ THE EFFECTIVE-SPELLING DEDUP IS THE SECOND SUCH CASE, and is
  ORDER-DEPENDENT the same way: two statements that resolve to the SAME
  effective spelling — a re-predicated verb beside a statement already spelled
  the declared way — plan ONE edge. The kept edge carries the effective
  `label`; in the order where the second statement's verb equals that label
  `_fold_onto` records NO fold (`written=1, dropped=0, folded=0` for a
  population of `2`), and in the other order the second verb is recorded as a
  fold of the declared spelling. The graph result is identical in both orders;
  only this receipt's accounting differs. ⚠️ TWO containment spellings over
  one pair (`contains`, `hasPart`, `partOfSprint` …) are ONE containment fact
  once the declaration/orientation leg re-predicates them to the SAME
  effective spelling, so they dedupe with `folded=0` in EITHER input order,
  exactly like a literal repeat — `written=1, dropped=0, folded=0` for two
  stated relations is intended here, not a lost meaning. Two containment verbs
  a declaration NEVER unified (`contains` + `decomposesInto` on unconstrained
  kinds) are a real fold and stay named on `RelationEdge.folded`.

RESIDUALS THIS LEG DOES NOT CLOSE (measured, not assumed)
---------------------------------------------------------
* A pack that declares TWO STRUCTURAL hierarchies over the SAME kind pair
  (``pack_hierarchy._resolve`` does not dedup on the kind pair, so a pack edit
  reaches this) plans two edges for one statement: both are written — the
  declaration licenses both — so ``written`` reads ``2`` against a population
  of ``1``. Not a loss, and not silent (both declared predicates are the pack's
  own record), and unreachable from the shipped catalog today (measured: 6
  declarations, 0 duplicate kind pairs). Named here rather than guessed at.
* ``references`` written structurally is a PLAIN Object→Object edge: its
  anchored writer (``link_source_to_entity``) is Source→Entity, so this leg
  cannot supply a ``sourceVersion`` here. The direction is faithful — only the
  census reading is affected (``derivation_edges.references`` counts anchored
  edges) — and a stated ``references`` between two Objects is a real statement
  that must not be dropped, so it is written unanchored rather than refused.
* A registry read that RAISES is reported as ``None``/``()`` (see
  :func:`_mechanism_for` / :func:`_stated_verdict`), i.e. as "the registry
  declares nothing" rather than "the registry could not be read". Defensive
  only — every current caller is in-process — and recorded here rather than
  left to be rediscovered.
"""

from __future__ import annotations

import dataclasses

from .pack_registry import (
    RELATION_QUALIFIER_REQUIRED,
    declared_directions,
    declared_meanings,
    declared_mechanisms,
    qualifier_subject,
    relation_write_paths,
    validate_relation_qualifier,
)

__all__ = [
    "RELATION_DIRECT",
    "RELATION_OPERATOR",
    "RELATION_REFUSED",
    "RELATION_STRUCTURAL",
    "RelationDrop",
    "RelationEdge",
    "apply_relation_edges",
    "plan_relation_edges",
]

#: The write paths this leg can reach, in the vocabulary of
#: ``pack_hierarchy``'s names (``structural`` is the registry's own word).
RELATION_STRUCTURAL = "structural"
#: The operator path's operator-LESS half — a bare IMPL/NAND edge, used where
#: the endpoints are not Points (see the module docstring, point 1).
RELATION_DIRECT = "direct"
#: Operator-minting carriage for mechanisms with no bare edge type
#: (``coherence`` — Canonical Ontology v3.50 §8 / #12067 / #16956), so every
#: dependency link is mitigable via ``mitigated_by``.
RELATION_OPERATOR = "operator"
#: The registry bound this relation to no path at all.
RELATION_REFUSED = "refused"

#: The two mechanisms an edge can carry without an operator.
_DIRECT_MECHANISMS = ("IMPL", "NAND")
#: Mechanisms carried by minting an operator Point (no bare edge type).
_OPERATOR_MECHANISMS = ("coherence",)
#: All mechanisms this relation writer can carry.
_CARRIABLE_MECHANISMS = _DIRECT_MECHANISMS + _OPERATOR_MECHANISMS

#: Structural predicates whose Canonical Ontology v3.50 §8 ruling
#: (`D3.3b-A`, #16956; Decision `D1-A` / `1a2abe0596d-02bc3a8c764d`, #17125)
#: requires minting a mitigable `coherence` operator rather than a bare
#: structural edge (`serves`, `dependsOn`). `hasPart` stays plain structural
#: by default with lazy `operator=True` promotion to `coherence (<-)`.
#: Non-structural `coherence` pack verbs (`gatedBy`, `blocks`, `decomposesInto`,
#: `partOfSprint`, `constrainedBy`, `boundedBy`, …) reach the operator arm below.
_OPERATOR_FIRST_PREDICATES = frozenset({"serves", "dependsOn"})

#: ⛔ THE DIRECTION FALLBACK FOR A STATED RELATION WHOSE MEANING DECLARES NONE.
#: ``create_direct_edge`` defaults a direction ABSENT to ``bidirectional`` for
#: IMPL (CYCLE-25), so an IMPL edge written without one propagates belief back
#: along a claim the story made one way. A stated relation runs ``src → dst``,
#: so the fallback is the model's own one-way token (``unidirectional``'s
#: canonical form) — but the fallback is only the FALLBACK: every meaning in
#: ONTOLOGY §8 has a RULED direction (``pack_registry.SEMANTICS_DIRECTIONS``,
#: #7852), and writing this constant for a ``mutuallySupportive`` /
#: ``mutuallyExclusive`` edge would record a one-way flow where the ruling says
#: both ways — a regression against the writer's own default (#11548 review
#: round 4, P1; round 8: the pack row's declared meaning was never a candidate
#: either, so ``partOf``/``contains`` (``hasPart``) and
#: ``protects``/``marks``/``funds`` (``related``/``transacts``) wrote ``->``).
#: ``_direction_for`` consults the table — over the DECLARED meaning first —
#: before it ever reaches this token.
_DIRECTION_STATED = "->"

#: Predicates `link_entities` routes AWAY from `create_edge`, so the structural
#: arm cannot write them FAITHFULLY. `wasDerivedFrom` goes to
#: `create_derivation`, which stores `(dst)-[:wasDerivedFrom]->(src)`: the
#: stated direction INVERTED. Writing that is worse than refusing it, so the arm
#: refuses it BY NAME (measured unreachable from shipped packs today — `git grep
#: -n wasDerivedFrom -- packs/ config/` names no relations row — but the arm's
#: gate is `predicate in _VALID_EDGE_PREDICATES`, which ADMITS it).
_ROUTED_AWAY = frozenset({"wasDerivedFrom"})


def _routed_away_reason(predicate: str) -> str:
    """Why this predicate may not be written structurally (``""`` when it may)."""
    if predicate not in _ROUTED_AWAY:
        return ""
    return (
        f"`{predicate}` is routed by `link_entities` to the derivation writer, "
        f"which stores the pair as (dst)-[:{predicate}]->(src) — the OPPOSITE "
        f"of the direction the story stated — so this leg refuses it rather "
        f"than commit an inverted edge (#11237 residual)")


@dataclasses.dataclass(frozen=True)
class RelationEdge:
    """One edge the narrative (or its pack's declaration) licenses."""

    src_id: str
    dst_id: str
    predicate: str          # the predicate actually WRITTEN
    write_path: str         # RELATION_STRUCTURAL | RELATION_DIRECT | RELATION_OPERATOR
    declared_by: str | None  # the pack whose hierarchy fixed the predicate
    stated_predicate: str   # the story's own verb, kept for the record
    mechanism: str | None = None  # the registry's mechanism, when one bound
    label: str | None = None      # the Layer-2 meaning, when it rode one
    #: The endpoint NAMES the story used — carried so a refusal can name the
    #: pair it was about (``RelationDrop`` speaks names, not ids).
    src_name: str = ""
    dst_name: str = ""
    #: Further stated verbs this ONE edge absorbed: ``create_direct_edge`` is a
    #: bare-pattern MERGE ("exactly one edge per (src,tgt,type)"), so two
    #: meanings binding the same mechanism between the same pair cannot be two
    #: edges. They are folded here — and NAMED — instead of vanishing.
    folded: tuple[str, ...] = ()
    #: The direction the edge is WRITTEN with, on the arms whose writer takes
    #: one (``direct``). ``None`` means the writer's default — which for
    #: ``create_edge`` (structural) is the only option: it records no direction
    #: property at all.
    direction: str | None = None
    #: The DECLARED-ORIENTATION correction applied to this edge (#14304), or
    #: ``None`` when this leg made NO correction. ⛔ ``None`` is NOT "verified
    #: correct": it covers BOTH *the statement's own order already matched the
    #: packs' declaration* AND *the leg abstained* — an undeclared predicate, no
    #: label-spelled side, both ends the labelled class, several labels on one
    #: side, a label on both sides, or an unreadable declaration set. A reader
    #: counting ``orientation is None`` as coverage would overstate it; the
    #: abstention reason is on `relation_guards`' verdict, not on this row, so a
    #: count of *corrected* rows is what this field can answer and a count of
    #: *checked* rows is not. ``src_id``/``dst_id`` above are what is WRITTEN; the
    #: payload names what was STATED, so the redirect is provable from the receipt
    #: rather than asserted in prose. `docs/ax/ax-principles.md` Rule 1 makes
    #: carrying it mandatory: a correction the caller did not ask for is a change
    #: to what the graph holds, so it is declared, never silently applied.
    orientation: dict | None = None
    #: The relation's QUALIFIER (#15642) — `access`'s second axis, already
    #: validated against `pack_registry.RELATION_QUALIFIER_VALUES` by the time it
    #: is here. ⛔ It rides the RECORD and the RECEIPT, not the graph edge: the
    #: structural mint takes no property parameter (§9.6 of `projection/edges.py`),
    #: so stamping it would need an SDK surface change. Stated as a residual rather
    #: than dropped silently — the validated value is what the caller asked for and
    #: is what a reader of the receipt can check.
    qualifier: str | None = None
    #: The #15674 meaning family this edge belongs to (`realises`/`produces`
    #: when named by predicate OR by a `semantics` gloss), carried so the
    #: one-fact-one-edge guard can recognise a pack verb whose meaning realises
    #: a capability even when its predicate is not the literal `realises`.
    meaning: str | None = None
    semantics: str | None = None
    direction_basis: str | None = None


@dataclasses.dataclass(frozen=True)
class RelationDrop:
    """One stated relation this leg did NOT write, and why."""

    src: str
    dst: str
    predicate: str
    reason: str


def _entity_kinds(entity_index: dict, name: str) -> tuple[str, tuple[str, ...]]:
    """``(id, kinds)`` for an endpoint name — the CALLER'S PRECONDITION holds.

    ⛔ ``name`` is guaranteed to resolve to exactly ONE id, because every caller
    runs :func:`_endpoint_reason` first and that function is where both
    refusals live (unresolved, and the ``#11235`` name collision). The
    ``if len(ids) != 1: return None`` guard that used to sit here could never
    fire — ``_endpoint_reason`` had already returned ``None`` for every failing
    input — so it was dead code that LOOKED like the collision refusal, and
    ``test_ambiguous_endpoint_is_refused_not_guessed`` named exactly it as its
    mutation. Executed: that mutant leaves every pure-plan case GREEN, because
    ``_endpoint_reason``'s ``len(ids) > 1`` arm masked it. A named mutant that
    reddens nothing is worse than none — it certifies cover the row does not
    have (agent-infra#3442 rule 3; #11548 review F2). The ambiguity decision is
    therefore HERE-absent by design, and a caller that skipped the check fails
    loudly (``StopIteration``) instead of writing an edge to a guessed node.

    ``kinds`` is **every** recorded non-empty kind for that one node, sorted
    (case-folded, then verbatim) so the answer does not depend on the order the
    payload listed them (#11608) — one name written twice with two kinds lands
    on ONE Object node, and picking the first recorded kind made the plan a
    function of payload order. A node recorded with no kind yields ``()``.
    """
    holders = entity_index.get(name) or ()
    hid = next(hid for hid, _kind in holders if hid)
    kinds = tuple(sorted(
        {k.strip() for i, k in holders
         if i == hid and isinstance(k, str) and k.strip()},
        key=lambda k: (k.casefold(), k)))
    return hid, kinds


def _predicate_in_plan(edges: list[RelationEdge], *,
                       predicate: str, src_name: str, dst_name: str) -> bool:
    """Did the stated ``predicate`` on ``src_name -> dst_name`` survive PLANNING?"""
    return any(
        (e.stated_predicate == predicate or predicate in e.folded)
        and e.src_name == src_name and e.dst_name == dst_name
        for e in edges)


def _relation_meaning(predicate: object, semantics: object) -> str | None:
    """The #15674 meaning for the realises/produces family, or ``None``.

    Both the canonical predicate AND a `semantics` gloss count, and a pack's
    passive spelling (`producedBy`, semantics `produces`) is the same meaning
    as the active word — otherwise a twin written through the pack spelling
    bypassed the one-fact-one-edge guard entirely (#15674 review P2).
    """
    p = str(predicate or "").strip().casefold()
    s = (semantics.strip().casefold()
         if isinstance(semantics, str) and semantics.strip() else "")
    if p == "realises" or s == "realises":
        return "realises"
    if p in ("produces", "producedby") or s == "produces":
        return "produces"
    return None


def _produces_is_active(predicate: object) -> bool:
    """Is this the ACTIVE `produces` word (producer -> product as stated)?

    Every other produces-meaning spelling (the pack's passive `producedBy`, or
    a semantics-only gloss) follows the meaning's STATED orientation
    (product -> producer); only the active `produces` word is stated the other
    way, so its stored order is target -> source (ONTOLOGY §8 `<-`).
    """
    return str(predicate or "").strip().casefold() == "produces"


def _meaning_orientation_outcome(predicate: object, semantics: object,
                                 src_kind: str | None,
                                 dst_kind: str | None,
                                 registry: object = None) -> str | None:
    """The meaning's verdict on this STATED pair.

    Returns ``as_asked`` / ``reversed_orientation`` (or ``None`` when nothing
    declares the pair). Mirrors `_declared_orientation`'s meaning fallback so
    the guard can compare the endpoints the planner WILL write, not a
    predicate-word heuristic (#15674 review P2).

    ⛔ THE ACTIVE `produces` WORD IS ALWAYS REVERSED. ONTOLOGY §8 records the
    meaning's edge `<-` (target -> source: "the TARGET is the producer and
    brought the source into existence"), while the only shipped pack row that
    declares the meaning spells it PASSIVE (`venture:producedBy`, semantics
    `produces`, `venture:asset -> venture:program` = product -> producer).
    Feeding that passive kind placement to the active word unswapped stored
    `Asset produces Program` and `Program produces Asset` as ONE edge — two
    opposite assertions collapsing, with the first stored inverted — and made
    the twin guard drop a SAME-DIRECTION `produces` as an "inverse spelling"
    against a planned `realises` (#15674 review P2). The active word states
    producer -> product, so the stored order is the reverse of the stated one
    for EVERY stated order — a voice rule, not a kind-placement one.
    """
    try:
        from .relation_guards import (
            ORIENTATION_AS_ASKED,
            ORIENTATION_REVERSED,
            declared_relation_pairs_by_meaning,
            orient_declared_pair,
        )

        meaning = _relation_meaning(predicate, semantics)
        if meaning is None:
            return None
        if meaning == "produces" and _produces_is_active(predicate):
            return ORIENTATION_REVERSED
        pairs = ((declared_relation_pairs_by_meaning(registry)
                  if registry is not None
                  else declared_relation_pairs_by_meaning()) or {}).get(meaning)
        if not pairs:
            return None
        verdict = orient_declared_pair(
            predicate, src_kind, dst_kind, declared={predicate: pairs})
        if verdict.outcome in (ORIENTATION_AS_ASKED, ORIENTATION_REVERSED):
            return verdict.outcome
        return None
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None


def _meaning_reversal_payload(predicate: str, src_kind: str | None,
                              dst_kind: str | None,
                              pairs: tuple = ()) -> dict | None:
    """The AX echo for a reversal driven by the relation's MEANING.

    Shape-identical to `relation_guards.orient_declared_pair`'s reversal
    payload, so the receipt, the warning and ``reoriented`` cannot tell the two
    legs apart (``__init__``'s warning loop reads ``predicate``/``stated``/
    ``message``; the guard reads ``outcome``).
    """
    try:
        from .relation_guards import ORIENTATION_REVERSED, RULE_ORIENTATION
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    return {
        "outcome": ORIENTATION_REVERSED,
        "predicate": predicate,
        "stated": {"from": src_kind, "to": dst_kind},
        "written": {"from": dst_kind, "to": src_kind},
        "rule": RULE_ORIENTATION,
        "evidence": "meaning-direction",
        "declaredFor": [{"fromKind": one, "toKind": two}
                        for one, two in pairs],
        "message": (
            f"relation {predicate!r} was STATED as {src_kind} -> {dst_kind}; "
            f"the meaning records the edge {dst_kind} -> {src_kind} "
            "(target -> source, ONTOLOGY §8) — the ends were swapped, not the "
            "predicate, and nothing was dropped"),
    }


def _realises_in_plan_by_ids(edges: list[RelationEdge], *,
                             src_id: str, dst_id: str) -> bool:
    """Did a `realises`-meaning edge survive PLANNING with these ORIENTED ids?"""
    return any(
        (getattr(e, "meaning", None) == "realises"
         or e.predicate == "realises" or e.stated_predicate == "realises"
         or "realises" in e.folded or getattr(e, "label", None) == "realises")
        and e.src_id == src_id and e.dst_id == dst_id
        for e in edges)


def _serves_in_plan(edges: list[RelationEdge], *,
                    provider: str, consumer: str) -> bool:
    """Did the `serves` statement ``provider -> consumer`` survive PLANNING?

    #15666 review P2: the inverse-spelling suppression reads the planned edge
    set, never the stated relation list — so it can only fire for a `serves`
    that got past every arm ahead of this one (endpoints, declaration, meaning,
    qualifier, mechanism, write path).

    ⚠️ PLANNED IS NOT WRITTEN (#15737 review P2). The plan is built before a
    single write, so a `serves` the WRITER then refuses — both refusal arms are
    real: the `except` and a `created: False` — is in this set and its inverse
    `dependsOn` is still suppressed. That is why the drop row's reason states
    only what is known HERE and points at the `serves` row for the outcome: the
    writer's verdict, which this function cannot see, is what says whether the
    fact reached the graph. The remaining gap is NAMED rather than papered over
    — deferring the row past the writes was the alternative, and it would move a
    suppression out of the pure, comparable plan into the writer for a fact the
    plan has already validated.

    ⛔ The match is on the STATEMENT's own verb (``stated_predicate``, or a
    ``folded`` meaning), NOT on the predicate WRITTEN: a pack's declared
    hierarchy re-predicates the pair (a `serves` between `dev:epic` and
    `dev:issue` lands as `hasPart`), and a second stated verb over the same pair
    is FOLDED onto the first edge instead of minting one. Matching the written
    predicate would let the inverse `dependsOn` through in both shapes — the
    duplicate fact this arm exists to refuse, with nothing reporting it.

    Matched on the STATEMENT's own endpoint NAMES (``RelationEdge.src_name`` /
    ``dst_name`` are the names as stated), not on the endpoint ids: the #14304
    orientation leg swaps the IDS of a redirected pair and deliberately leaves
    the names as stated, so an id match would have to accept either orientation
    and would then also match a `serves` running the OTHER way — a different
    fact, which must not suppress anything. The names keep the pair identity
    exactly as the story wrote it.
    """
    return _predicate_in_plan(
        edges, predicate="serves", src_name=provider, dst_name=consumer)


def _endpoint_reason(entity_index: dict, name: str) -> str | None:
    """Why this endpoint name cannot become an edge end (``None`` when it can)."""
    holders = entity_index.get(name) or ()
    ids = {hid for hid, _kind in holders if hid}
    if not ids:
        return (
            f"the endpoint {name!r} names no entity this capture wrote — an "
            f"edge to nothing is not written (#11237)")
    if len(ids) > 1:
        kinds = sorted({str(k or "unknown") for _i, k in holders})
        return (
            f"the endpoint {name!r} names {len(ids)} DIFFERENT entities of "
            f"kinds {kinds} — Layer-1 identity is (name, kind) (#11235), so the "
            f"name does not name ONE node and the edge is not guessed through")
    return None


def _drop_once(
    drops: list[RelationDrop],
    seen: set[tuple[str, str, str, str | None]],
    *,
    src: str,
    dst: str,
    predicate: str,
    semantics: str | None,
    reason: str,
) -> None:
    """Record ``reason`` as ONE drop for this stated STATEMENT — at most once.

    ⛔ The landing arms dedup a literal repeat of the same statement (it is one
    edge and no meaning was lost), so the drop arms must dedup it the same way
    or the accounting breaks in the other direction: two identical un-writable
    statements reported ``dropped=2`` for a population the landing arms count
    as **1** (`transacts ×2` → ``written 0, dropped 2, folded 0`` against a
    stated population of 1 — #11548 review F3(b)).

    The key is the statement's own identity — ``(src, dst, predicate,
    semantics)`` — because the ``semantics`` gloss can decide which mechanism
    BINDS (``_mechanism_for`` reads it), so two statements that read the same
    but carry different glosses are genuinely two statements.
    """
    key = (src, dst, predicate, semantics)
    if key in seen:
        return
    seen.add(key)
    drops.append(RelationDrop(src, dst, predicate, reason))


def _registry_seam(registry: object) -> dict:
    """``{"registry": …}`` when the caller NAMED a catalog, else ``{}``.

    ⛔ The two seams' ``None`` conventions are OPPOSITE, and passing one through
    to the other silently disables the pack half of the declaration:
    ``plan_relation_edges(registry=None)`` means "read the process-wide catalog"
    (``pack_hierarchy``'s convention), while
    ``declared_mechanisms(registry=None)`` means "already known ABSENT" — its
    third state is :data:`pack_registry._UNSET`, spelled by OMITTING the kwarg.
    So the plan's ``None`` becomes "no kwarg" here, never ``registry=None``.
    """
    return {} if registry is None else {"registry": registry}


def _declared_mechanism_for(predicate: str, semantics: str | None,
                            registry: object = None) -> str | None:
    """The mechanism this verb/semantics declares FIRST, carriable or not.

    ``pack_registry.declared_mechanisms`` returns the declarations in authority
    order — the pack row named by ``predicate`` first (its own ``mechanism`` is
    AUTHORITATIVE for that verb, up to and including the case where it differs
    from what its ``semantics`` maps to), then the ONTOLOGY §8 meaning legs.
    This returns that FIRST mechanism whatever it is, so a caller can tell
    "declares nothing" apart from "declares something the bare-edge leg cannot
    carry yet".
    """
    if predicate in _CARRIABLE_MECHANISMS:
        return predicate
    try:
        found = declared_mechanisms(label=predicate, semantics=semantics,
                                    **_registry_seam(registry))
    except Exception:  # noqa: BLE001, RUF100 — a registry read must never abort a write
        return None
    for mechanism, _source in found or ():
        return mechanism
    return None


def _mechanism_for(predicate: str, semantics: str | None,
                   registry: object = None) -> str | None:
    """The mechanism this verb/semantics DECLARES **and this leg can carry**.

    A verb that IS a mechanism (``IMPL``/``NAND``) declares itself. Otherwise
    ``pack_registry.declared_mechanisms`` answers — one lookup over the pack
    rows and ONTOLOGY §8's map, so a second table here would be exactly the
    re-derivation the issue forbids. Deterministic: the first declaration the
    registry returns, in its own order.

    ⛔ THE FIRST DECLARATION IS THE ONLY CANDIDATE (#12067 review). This used to
    scan the whole list for the first CARRRIABLE mechanism, which meant a pack
    row declaring ``mechanism: coherence`` — the authoritative declaration for
    its predicate — was silently replaced by whatever its ``semantics`` mapped
    to, i.e. ``IMPL``. Measured on a pack row `{predicate: gatedBy, mechanism:
    coherence, semantics: dependsOn}`: the plan produced a direct **``IMPL``**
    edge with no drop and no warning, so a package's stated NECESSITY relation
    was priced as SUPPORT — the silent inheritance of another mechanism's arm
    that #12067's closed set exists to make impossible. A fallback to a
    DIFFERENT mechanism is not a fallback, it is a substitution, so it is
    refused here and the outcome is named by ``_uncarriable_reason``. WHICH
    outcome depends on the arm (#12067 review round 16 — this paragraph used to
    promise a drop unconditionally): a verb with NO write path is DROPPED with
    that reason, while a verb that also has a STRUCTURAL path keeps its own bare
    edge — whose rel type is the predicate, which carries no mechanism and is
    never priced — and records nothing, because the drop channel's receipt
    ("relation not written") cannot describe a write.

    ``registry`` is the SAME catalog ``plan_relation_edges`` was given (see
    :func:`_registry_seam`), so the leg reads ONE catalog — the mechanism and
    the hierarchy cannot answer from different ones.
    """
    declared = _declared_mechanism_for(predicate, semantics, registry)
    if declared is None:
        return None
    return declared if declared in _CARRIABLE_MECHANISMS else None


def _uncarriable_reason(predicate: str, semantics: str | None,
                        registry: object = None) -> str | None:
    """The reason to report for a verb whose OWN declaration this leg cannot carry.

    ``None`` when the declaration is carriable (or absent) — the caller then
    falls back to its generic reason. Exists so the silence names the real
    cause: the old text said the verb "is neither in the structural writer's
    predicate set nor bound to a mechanism", which is FALSE for a row that
    declares ``coherence`` — it IS bound to a mechanism, just not to one a bare
    edge can carry.

    ⛔ ONE ARM CONSUMES THIS: the ``not paths`` arm, where NOTHING could carry the
    relation, so it is DROPPED with this text and every clause above is true of
    it (#12067 review round 15, VGATE). The STRUCTURAL arm writes its own bare
    edge and records NOTHING — that edge's rel type IS the predicate, it carries
    no mechanism and is never priced, and the drop channel's receipt
    (``written + dropped + folded``) plus the "relation not written" prefix make
    it the wrong place to describe a write. Bare-edge carriage is the open
    follow-up on #12067; until then the mechanism is simply not carried there.
    """
    declared = _declared_mechanism_for(predicate, semantics, registry)
    if declared is None or declared in _CARRIABLE_MECHANISMS:
        return None
    return (
        f"`{predicate}` declares mechanism {declared!r}, which this relation "
        f"writer cannot carry (supported: IMPL, NAND, coherence)."
    )


def _declared_meaning_for(predicate: str, registry: object = None) -> str | None:
    """The MEANING the pack relation for ``predicate`` DECLARES, else ``None``.

    The other half of the same row :func:`_mechanism_for` reads
    (``pack_registry.declared_meanings``, canonicalised through
    ``SEMANTICS_TRANSITION`` there): ``predicate: partOf`` with
    ``semantics: hasPart`` means ``hasPart``, whatever the model did or did not
    restate. A second derivation of that row here — or of the retired-spelling
    transition — is what this module's header forbids, so the registry answers and
    this leg consumes.

    ⛔ A registry read that RAISES is reported as ``None``, i.e. as "the
    declaration was not obtained" rather than aborting a capture that was
    otherwise fine (the same defensive arm as :func:`_mechanism_for`; every
    current caller is in-process). Deterministic: the first declaration in the
    registry's own order.
    """
    try:
        found = declared_meanings(label=predicate, **_registry_seam(registry))
    except Exception:  # noqa: BLE001, RUF100 — a registry read must never abort a write
        return None
    for meaning, _source in found or ():
        return meaning
    return None


def _canonical_label_for_direction(raw: object) -> str:
    """Canonical spelling of a label for direction/neutrality lookups.

    Declared pack predicates fold through ``canonical_predicate``; the closed
    Layer-2 semantics vocabulary (e.g. ``transacts``, which has no pack row)
    folds case-insensitively against ``SEMANTICS_DIRECTIONS`` too, so a
    case/whitespace variant cannot bypass a neutral-direction ruling. Retired
    spellings are NOT rewritten here — the result is also the operator's label
    identity, and retired spellings keep their own spelling (and warning).
    """
    text = str(raw) if raw is not None else ""
    stripped = text.strip()
    if not stripped:
        return text
    from .relation_guards import canonical_predicate

    canon = canonical_predicate(stripped)
    if canon is not None:
        return canon
    from .pack_registry import SEMANTICS_DIRECTIONS

    folded = stripped.casefold()
    for key in SEMANTICS_DIRECTIONS:
        if key.casefold() == folded:
            return key
    return text


def _label_direction(raw: object) -> str | None:
    """Direction a label records: declared pack row, else Layer-2 semantics.

    Retired spellings fold through ``SEMANTICS_TRANSITION`` for this direction
    lookup only; the label's own identity is never rewritten.
    """
    canon = _canonical_label_for_direction(raw)
    if not canon:
        return None
    declared_dir = _declared_direction_for(canon)
    if declared_dir is not None:
        return declared_dir
    from .pack_registry import SEMANTICS_DIRECTIONS, SEMANTICS_TRANSITION

    meaning = canon
    folded = canon.casefold()
    for key, target in SEMANTICS_TRANSITION.items():
        if key.casefold() == folded:
            meaning = target
            break
    return SEMANTICS_DIRECTIONS.get(canon) or SEMANTICS_DIRECTIONS.get(meaning)


def _declared_direction_for(predicate: str, registry: object = None) -> str | None:
    """The DIRECTION the pack relation for ``predicate`` RECORDS, else ``None``.

    The third leg of the same row :func:`_mechanism_for` and
    :func:`_declared_meaning_for` read, and the one this leg used to skip: the
    row's own ``direction:`` token. ``pack_registry.declared_directions`` walks
    the same rows and asks the SAME resolver the census asks
    (``effective_direction``), whose precedence — a DIFFERENTIATING declared
    token outranks the meaning — is indicator (c) of #11083. Consuming it here is
    therefore the module's own rule ("the registry decides, this leg does not
    re-derive") rather than a second opinion.

    ⛔ The bug this closes was measured on the shipped catalog: ``blocks``
    (``semantics: dependsOn, direction: "<-"``) and ``holds`` (``mechanism:
    IMPL, direction: "<-"``) both declare ``<-`` and were written ``->``, while
    ``tools/pack_relation_census.py`` reports ``<-`` for the same rows — *the
    census and the writer disagreeing about a row*, which is the exact sentence
    :func:`pack_registry.effective_direction` exists to prevent (#11548 review,
    P1). ONTOLOGY §3.6 carries the sense per declaration; §8's ``ownedBy`` row
    says the declared token wins over the default.

    A registry read that RAISES is reported as ``None`` ("the declaration was
    not obtained"), never an aborted capture — the same defensive arm as its two
    siblings.
    """
    try:
        found = declared_directions(label=predicate, **_registry_seam(registry))
    except Exception:  # noqa: BLE001, RUF100 — a registry read must never abort a write
        return None
    for direction, _source in found or ():
        return direction
    return None


def _direction_for(label: str | None, predicate: str,
                   semantics: str | None = None,
                   declared: str | None = None,
                   declared_direction: str | None = None) -> str:
    """The direction the edge's MEANING records — the ruled table, not a guess.

    ``pack_registry.SEMANTICS_DIRECTIONS`` is ONTOLOGY §8's ruled mapping from a
    meaning to the direction it records (``->`` / ``<-`` / ``<->`` / ``-``), and
    ``TortoiseSDK._direction_from_semantics`` is the SDK's one reader of it.
    Consuming it here is the same rule as the write path's own: the registry
    decides, this leg does not re-derive.

    The candidates, in the order the meaning is DECLARED, strongest first:

    0. ``declared_direction`` — the DIRECTION the pack relation row itself
       records (:func:`_declared_direction_for` →
       ``pack_registry.declared_directions`` → ``effective_direction``). The row
       is the declaration: ONTOLOGY §3.6 carries the sense per declaration and
       §8's ``ownedBy`` row says a declared token outranks the default, so this
       is not a fifth candidate but the ruling's own precedence, resolved by the
       ONE resolver the census reads. Its value is already a final token, so it
       returns before the meaning table is consulted.
    1. ``declared`` — the MEANING the pack relation row fixes for this verb
       (:func:`_declared_meaning_for`). The row is what licensed the write: it
       is the declaration ``_mechanism_for`` reads for the mechanism half of the
       same triple, so it is the authority on the meaning half too. It also
       makes the result DETERMINISTIC: keyed on the model's optional gloss
       instead, ``marks`` wrote ``-`` when the model happened to restate
       ``semantics: related`` and ``->`` when it did not — one declaration, two
       graphs (#11548 review round 8).
    2. ``label`` — the story's verb, when it is not itself a mechanism.
    3. ``predicate`` — the verb as stated, a mechanism included.
    4. ``semantics`` — the RECORD's own gloss, the last candidate: it is the
       model's restatement, and it still rules where nothing declares the verb
       (a verb outside the declared vocabulary glossed ``mutuallySupportive``).

    Every candidate is CANONICALIZED through ``SEMANTICS_TRANSITION`` first, the
    way ``declared_mechanisms`` canonicalizes both spellings: a retired word
    (``funds`` → ``transacts``, ``opposes`` → ``mutuallyExclusive``) is ruled by
    the canonical meaning's direction, and reading the pre-canonical spelling
    would compare nothing (that is how ``funds`` was stored one-way where the
    ruling is ``-``).

    ⚠️ The fallback (``_DIRECTION_STATED``) is reached only by a meaning that
    declares NO direction: a bare ``IMPL``/``NAND`` verb, or a verb and gloss
    and declaration all outside the table. It is deliberately NOT the writer's
    CYCLE-25 default (``bidirectional`` for IMPL): a stated relation runs
    ``src → dst``.

    ⚠️ A FOLD keeps the FIRST verb's label and direction (``create_direct_edge``
    is one edge per (src, tgt, type)), so the surviving meaning's direction is the
    one written; the absorbed verb is still NAMED on ``collapsed``, so nothing
    about it is silent.
    """
    from .pack_registry import SEMANTICS_DIRECTIONS, SEMANTICS_TRANSITION

    # ⛔ 0. The row's OWN ``direction:`` — the declaration that licensed the
    # write, already resolved to a final token by
    # :func:`pack_registry.effective_direction` (which applies the ruling's own
    # precedence: a DIFFERENTIATING declared token outranks the meaning). It is
    # therefore NOT a meaning and must NOT be fed through the transition table
    # below — it is the answer, not an input. Skipping it wrote ``->`` on
    # ``blocks``/``holds``, whose rows declare ``<-`` (#11548 review, P1).
    if isinstance(declared_direction, str) and declared_direction:
        return declared_direction

    for meaning in (declared, label, predicate, semantics):
        if not isinstance(meaning, str) or not meaning:
            continue
        try:
            ruled = SEMANTICS_DIRECTIONS.get(
                SEMANTICS_TRANSITION.get(meaning, meaning))
        except Exception:  # noqa: BLE001, RUF100 — a `str` SUBCLASS may raise
            # on `__hash__`; a meaning this lookup cannot read declares nothing,
            # and it must not abort the caller's write (same rule as the
            # registry reads above).
            continue
        if ruled:
            return ruled
    return _DIRECTION_STATED


def _operator_direction_and_semantics(
    label: str | None,
    predicate: str,
    semantics: str | None = None,
    declared: str | None = None,
    declared_direction: str | None = None,
) -> tuple[str, str | None, str]:
    """Resolve ``(direction, canonical_semantics, direction_basis)`` for operator writes."""
    from .pack_registry import SEMANTICS_DIRECTIONS, SEMANTICS_TRANSITION, SEMANTICS_VALUES

    op_semantics: str | None = None
    for candidate in (declared, label, predicate, semantics):
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            canon = SEMANTICS_TRANSITION.get(candidate, candidate)
        except Exception:  # noqa: BLE001, RUF100
            continue
        if canon in SEMANTICS_VALUES:
            op_semantics = canon
            break
    planned_dir = _direction_for(
        label, predicate, semantics, declared, declared_direction
    ) or "->"
    sem_dir = SEMANTICS_DIRECTIONS.get(op_semantics) if op_semantics else None
    if isinstance(declared_direction, str) and declared_direction:
        dir_basis = "semantics" if sem_dir == declared_direction else "explicit"
    elif sem_dir is not None and sem_dir == planned_dir:
        dir_basis = "semantics"
    else:
        dir_basis = "default"
    return planned_dir, op_semantics, dir_basis


def _declared_orientation(predicate, src_kind, dst_kind, declared=None, **kwargs) -> dict | None:
    """Extractor and dispatch callers treat any non-None return as a swap."""
    match = _declared_orientation_match(predicate, src_kind, dst_kind, declared, **kwargs)
    return match[0] if match is not None else None


def _declared_orientation_match(predicate: str, src_kind: str | None,
                          dst_kind: str | None,
                          declared: dict | None = None,
                          *,
                          semantics: str | None = None,
                          stated_kinds: tuple[str | None, str | None] | None = None,
                          stated_names: tuple[str | None, str | None] | None = None,
                          pair_names: tuple[str | None, str | None] | None = None,
                          registry: object = None,
                          include_active_voice: bool = True,
                          ) -> tuple[dict | None, str] | None:
    """Return (correction or None, predicate) for a match, None for no match.

    The predicate's own declared pairs are read first; when it has none (a
    core meaning predicate such as `produces` that no pack spells directly),
    the SAME declarations are read keyed by the Layer-2 MEANING (#15674), so a
    pack row `producedBy` with `semantics: produces` still states which kinds
    the meaning pairs and a reversed statement is redirected to the declared
    order (mirroring `ownedBy`).

    ⛔ The step this closes (#14304): the statement arrives in the WORD ORDER it
    was stated in — ``src`` is the sentence's subject — and every arm below used
    to turn that order straight into the edge's direction. For ``ownedBy`` the
    two disagree: `ONTOLOGY §3.6` and `pack_registry.SEMANTICS_DIRECTIONS` read
    ``x --ownedBy--> y`` as *y owns x*, and every shipped declaration puts the
    ``:Subject`` (the owner) on the TARGET side (`packs/dev`: `core:goal ->
    Subject`), which is also what ``projection.edges.create_owned_by(entity_id,
    subject_id)`` writes and the side ``SDK._get_owned_entities(subject_id)``
    reports as owned. ⛔ That door is no longer one-sided: since #14852 it reads
    BOTH orientations and reports a subject-as-source row as `direction:"out"`.
    The redirect still stands, and it never rested on that row being invisible —
    the sense it enforces is ONTOLOGY §3.6's ruling on the predicate. So a corpus sentence *"Marta owns the log"* emitted as
    ``src=Marta, dst=log`` landed as an assertion that the LOG owns MARTA — the
    meaning inverted, both endpoints legal, and no endpoint check can see it
    (``#11656`` passes on it by construction).

    The decision itself is `relation_guards.orient_declared_pair`'s — ONE reader,
    shared with the pair leg's declarations, so the two cannot disagree about
    what a pack declares. This function only consumes it and never raises: an
    unreadable declaration set answers ``None``, which keeps the caller's own
    order (a write must not depend on a read this leg could not make).
    """
    try:
        from .relation_guards import (
            ORIENTATION_AS_ASKED,
            ORIENTATION_REVERSED,
            declared_relation_pairs_by_meaning,
            orient_declared_pair,
        )

        active_produces = (_produces_is_active(predicate)
                           and _relation_meaning(predicate, semantics) == "produces")
        # The extractor has already applied the active voice to these endpoints.
        if (active_produces
                and stated_names is not None and pair_names is not None
                and pair_names != stated_names and pair_names == stated_names[::-1]):
            return None, predicate
        verdict = orient_declared_pair(
            predicate, src_kind, dst_kind, declared=declared)
        if verdict.outcome == ORIENTATION_REVERSED:
            return verdict.payload, predicate
        # #15674 — the MEANING's declared pairs (mirroring `ownedBy`). The
        # fallback is keyed on the direct verdict ABSTAINING, not on whether
        # the predicate has any direct rows at all: packs declare `produces`
        # directly for other kind pairs (dev:issue -> dev:code), so an
        # unrelated pair would otherwise skip the meaning leg and store an
        # active `produces` in the stated order (and let the hierarchy arm
        # re-predicate it `hasPart`). An undeclared meaning has no pairs and
        # this falls through to the caller's own order.
        gloss = (semantics.strip()
                 if isinstance(semantics, str) and semantics.strip()
                 else "")
        pred = str(predicate or "").strip()
        canonical_meaning = next(
            (known for known in ("realises", "produces")
             if (gloss or pred).casefold() == known), None)
        if canonical_meaning is None:
            canonical_meaning = next(
                (known for known in ("realises", "produces")
                 if pred.casefold() == known), None)
        if (canonical_meaning is not None
                and verdict.outcome != ORIENTATION_AS_ASKED):
            if not include_active_voice and active_produces:
                return None
            # The MEANING's verdict is computed from the STATED order — the
            # extractor already emits the ORIENTED order plus
            # `stated_src`/`stated_dst`, so re-applying a voice rule to the
            # emitted order would flip an already-oriented pair back. Compare
            # the desired STORED order with the CURRENT one and return a
            # correction only when they differ (idempotent across the two
            # doors).
            _st_src, _st_dst = (
                stated_kinds if stated_kinds is not None
                else (src_kind, dst_kind))
            outcome = _meaning_orientation_outcome(
                predicate, semantics, _st_src, _st_dst, registry)
            if outcome == ORIENTATION_REVERSED:
                # The current pair is either the STATED order (the usual case)
                # or the already-swapped one (an extractor-preoriented record
                # carrying `stated_src`/`stated_dst`): flip only the former.
                # ⛔ Decide this on endpoint IDENTITIES, never on their KINDS:
                # two same-kind endpoints have equal kinds under EITHER
                # orientation, so a kind comparison read an
                # already-preoriented same-kind pair as STATED and reversed it
                # a second time, undoing the extractor's orientation
                # (#16469 review P2).
                _in_stated_order = (
                    stated_names is None
                    or pair_names is None
                    or tuple(pair_names) == tuple(stated_names))
                if _in_stated_order:
                    pairs = ((declared_relation_pairs_by_meaning(registry)
                              if registry is not None
                              else declared_relation_pairs_by_meaning()) or {}) \
                        .get(canonical_meaning) or ()
                    if active_produces:
                        # the passive row's pair is stated product -> producer;
                        # the active word places producer -> product.
                        pairs = tuple((to, frm) for frm, to in pairs)
                    return _meaning_reversal_payload(
                        predicate, src_kind, dst_kind, pairs), predicate
                return None, predicate
            if outcome == ORIENTATION_AS_ASKED:
                return None, predicate
        if verdict.outcome == ORIENTATION_AS_ASKED:
            return None, predicate
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    return None


_UNRESOLVED_OWNERSHIP_KINDS = frozenset({"other", "core:other", "unclassified"})


def _subject_kind_folded() -> frozenset[str] | None:
    """Case-folded declared §5 Subject kinds (bare and ``core:``-prefixed) + ``subject``."""
    try:
        from .kind_layers import subject_kind_names

        names = subject_kind_names()
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    subj_folded = {"subject"}
    for _sk in names:
        _sk_fold = str(_sk).strip().casefold()
        if not _sk_fold:
            continue
        subj_folded.add(_sk_fold)
        if _sk_fold.startswith("core:"):
            subj_folded.add(_sk_fold.split(":", 1)[1])
    return frozenset(subj_folded)


def _canonical_ownership_predicate(predicate: str) -> str:
    """Normalise declared, snake-case, or case-folded ``ownedBy`` / ``managedBy`` / ``authoredBy`` spellings."""
    try:
        from .relation_guards import canonical_predicate

        canon = canonical_predicate(predicate)
        if canon in ("managedBy", "ownedBy", "authoredBy"):
            return canon
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        pass
    folded = str(predicate or "").strip().casefold().replace("_", "").replace("-", "")
    if folded == "managedby":
        return "managedBy"
    if folded == "ownedby":
        return "ownedBy"
    if folded == "authoredby":
        return "authoredBy"
    return str(predicate or "").strip()


def _subject_or_unresolved_ownership_abstain(
    predicate: str, src_kind: str | None, dst_kind: str | None,
) -> bool:
    """True when ``ownedBy``/``managedBy``/``authoredBy`` ends are Subject↔Subject or unresolved/catch-all."""
    canon = _canonical_ownership_predicate(predicate)
    if canon not in ("managedBy", "ownedBy", "authoredBy"):
        return False
    if not (isinstance(src_kind, str) and src_kind.strip()
            and isinstance(dst_kind, str) and dst_kind.strip()):
        return False
    src_norm = src_kind.strip().casefold()
    dst_norm = dst_kind.strip().casefold()
    if src_norm in _UNRESOLVED_OWNERSHIP_KINDS or dst_norm in _UNRESOLVED_OWNERSHIP_KINDS:
        return True
    subj_folded = _subject_kind_folded()
    if subj_folded is None:
        return False
    return src_norm in subj_folded and dst_norm in subj_folded


def _managed_by_orientation(
    predicate: str, src_kind: str | None, dst_kind: str | None,
    *, allow_owned: bool = False,
) -> dict | None:
    """ONTOLOGY §3.6 orientation for ``managedBy`` / ``authoredBy`` (and readable ``ownedBy`` fallback).

    ``relation_guards.orient_declared_pair`` intentionally abstains on
    ``managedBy`` and ``authoredBy`` until a pack declares a row (`#14304` pin),
    and checks subject ends case-sensitively for ``ownedBy``. That left
    word-order emissions like ``Person --managedBy--> Customer`` or
    ``Person --authoredBy--> Design Doc`` reaching the writer unflipped.
    ``ONTOLOGY §3.5–§3.6`` defines all three senses as ``Entity -> Subject``.
    Only flips when ``src_kind`` is a declared Subject kind (case-folded) and
    ``dst_kind`` is a concrete non-Subject kind; abstains on Subject↔Subject or
    unresolved / catch-all ends (``other``, ``core:other``, ``unclassified``),
    and skips ``ownedBy`` unless ``allow_owned`` is True (so unreadable
    declaration sets stay fail-closed per ``#14304``).
    """
    canon = _canonical_ownership_predicate(predicate)
    allowed = ("managedBy", "ownedBy", "authoredBy") if allow_owned else ("managedBy", "authoredBy")
    if canon not in allowed:
        return None
    if not (isinstance(src_kind, str) and src_kind.strip()
            and isinstance(dst_kind, str) and dst_kind.strip()):
        return None
    if _subject_or_unresolved_ownership_abstain(canon, src_kind, dst_kind):
        return None
    try:
        from .relation_guards import ORIENTATION_REVERSED, RULE_ORIENTATION
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    subj_folded = _subject_kind_folded()
    if subj_folded is None:
        return None
    src_norm = src_kind.strip().casefold()
    dst_norm = dst_kind.strip().casefold()
    src_is_subj = src_norm in subj_folded
    dst_is_subj = dst_norm in subj_folded
    if not (src_is_subj and not dst_is_subj):
        return None
    return {
        "outcome": ORIENTATION_REVERSED,
        "predicate": predicate,
        "stated": {"from": src_kind, "to": dst_kind},
        "written": {"from": dst_kind, "to": src_kind},
        "rule": RULE_ORIENTATION,
        "evidence": f"ontology-3.6-{canon}",
        "declaredFor": [{"fromKind": "Entity", "toKind": "Subject"}],
        "message": (
            f"{predicate} ({src_kind} -> {dst_kind}) is re-oriented to "
            "Entity -> Subject (ONTOLOGY §3.6)"),
    }


def _event_kind_folded() -> frozenset[str] | None:
    """Case-folded declared §5 Event kinds (bare and ``core:``-prefixed) + ``event``.

    Also folds every kind the compiled kind-index spec puts in the ``events``
    section — the PACK-declared Event kinds (e.g. ``venture:disbursement``,
    ``pm:cardCreated``), whose bare form is accepted too, exactly as the
    write-gate does (``extractor_v2._event_kind_forms``). Without them
    ``participatesIn`` orientation silently abstained on every pack Event.
    """
    try:
        from .pack_registry import CANONICAL_EVENT_KINDS
        from .value_extractor import kind_index_sections
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    event_folded = {"event"}
    for _ek in CANONICAL_EVENT_KINDS:
        _ek_fold = str(_ek).strip().casefold()
        if not _ek_fold:
            continue
        event_folded.add(_ek_fold)
        event_folded.add(f"core:{_ek_fold}")
    try:
        sections = kind_index_sections()
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        sections = {}
    for _kind, _section in sections.items():
        if _section != "events":
            continue
        _kind_fold = str(_kind).strip().casefold()
        if not _kind_fold:
            continue
        event_folded.add(_kind_fold)
        event_folded.add(_kind_fold.rsplit(":", 1)[-1])
    return frozenset(event_folded)


def _participates_in_orientation(
    predicate: str, src_kind: str | None, dst_kind: str | None,
) -> dict | None:
    """ONTOLOGY §3.6 orientation for ``participatesIn`` (``Subject -> Event``).

    Only flips when ``src_kind`` is a declared Event kind and ``dst_kind`` is a
    declared Subject kind; abstains on all other kind combinations.
    """
    folded = str(predicate or "").strip().casefold().replace("_", "").replace("-", "")
    if folded != "participatesin":
        return None
    if not (isinstance(src_kind, str) and src_kind.strip()
            and isinstance(dst_kind, str) and dst_kind.strip()):
        return None
    try:
        from .kind_layers import declares_subject
        from .relation_guards import ORIENTATION_REVERSED, RULE_ORIENTATION
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    subj_folded = _subject_kind_folded()
    event_folded = _event_kind_folded()
    if subj_folded is None or event_folded is None:
        return None
    src_norm = src_kind.strip().casefold()
    dst_norm = dst_kind.strip().casefold()
    # Preserve legacy layer labels, and orient declared pack subtypes using
    # the same namespace-aware check as the SDK Subject writer.
    if src_norm not in event_folded:
        return None
    if dst_norm not in subj_folded and not declares_subject(dst_kind):
        return None
    return {
        "outcome": ORIENTATION_REVERSED,
        "predicate": predicate,
        "stated": {"from": src_kind, "to": dst_kind},
        "written": {"from": dst_kind, "to": src_kind},
        "rule": RULE_ORIENTATION,
        "evidence": "ontology-3.6-participatesIn",
        "declaredFor": [{"fromKind": "Subject", "toKind": "Event"}],
        "message": (
            f"{predicate} ({src_kind} -> {dst_kind}) is re-oriented to "
            "Subject -> Event (ONTOLOGY §3.6)"),
    }


def _kind_spelling_eq(left: object, right: object) -> bool:
    """One kind spelling, tolerating ONLY a bare vs namespaced spelling.

    ``product`` matches ``product-strategy:product``; ``core:Product`` does NOT
    (two different namespaces are different kinds even when the local name
    collides — matching it re-predicated a real ``core:Product`` capture).
    Case-insensitive: the write gate admits case variants of a declared kind and
    the projection stores the spelling verbatim.
    """
    a = str(left or "").strip().casefold()
    b = str(right or "").strip().casefold()
    if not a or not b:
        return False
    if a == b:
        return True
    if ":" in a and ":" in b:
        return False
    return a.rpartition(":")[2] == b.rpartition(":")[2]


def _containment_kind_eq(left: object, right: object) -> bool:
    """One kind spelling, tolerating ONLY a bare vs namespaced spelling.

    ``product`` matches ``product-strategy:product``; ``core:Product`` does NOT
    (two different namespaces are different kinds even when the local name
    collides — matching it re-predicated a real ``core:Product`` capture).
    Delegates to :func:`_kind_spelling_eq` — ONE rule, kept under this name for
    the containment arm and its existing callers.
    """
    return _kind_spelling_eq(left, right)


def _declared_kind_spellings(kinds: tuple[str, ...],
                             declared) -> tuple[str, ...]:
    """The DECLARED hierarchy kind spellings ``kinds`` can denote, sorted.

    ``pack_hierarchy.plan_hierarchy_edges`` matches on the declared side's own
    namespaced lowerCamel spelling (``dev:theme``), while a payload kind arrives
    in any spelling the write gate admits — namespaced, bare (``theme``) or a
    case variant (``dev:Theme``) — and a one-node/many-kinds endpoint carries
    several (#11608). Each candidate kind is mapped onto the declared kinds it
    is equivalent to under :func:`_kind_spelling_eq` (bare vs namespaced,
    case-folded, never across namespaces), so the ORACLE still does the
    matching and no second kind table is introduced: the declared spellings come
    from ``declared`` itself.
    """
    declared_kinds: list[str] = []
    for entry in declared or ():
        for dk in (entry.from_kind, entry.to_kind):
            if dk and dk not in declared_kinds:
                declared_kinds.append(dk)
    out: list[str] = []
    for kind in kinds:
        for dk in declared_kinds:
            if _kind_spelling_eq(kind, dk) and dk not in out:
                out.append(dk)
    return tuple(sorted(out))


#: Sentinel for `_containment_orientation(..., declarations=...)`: OMITTED means
#: "read the process-wide catalog" (the legacy 3-arg callers, notably
#: ``extractor_v2``), while an explicit ``None``/``[]`` ABSTAINS — so a caller
#: that scoped its own catalog seam never silently falls back to the global one.
_CONTAINMENT_DECLARATIONS_UNSET: object = object()


def _containment_orientation(
    predicate: str, src_kind: str | None, dst_kind: str | None,
    declarations: object = _CONTAINMENT_DECLARATIONS_UNSET,
    *, include_unchanged: bool = False,
) -> tuple[dict | None, str] | None:
    """Declaration-driven orientation for a CONTAINMENT statement.

    The same rule #14304 applies to ``ownedBy``, extended to the containment
    family (``contains`` / ``hasPart`` / ``partOf`` / ...): the packs declare
    which KIND is the container and which is the part for a pair
    (:func:`connection_dispatch.containment_declarations`, the ONE table the
    stage-3 dispatch also reads). A stated containment whose kinds are the
    REVERSE of the declaration is redirecting the pair *and* re-predicating it
    to the declared containment spelling; a statement already in the declared
    direction keeps its order (or is re-predicated by the hierarchy arm).

    Returns ``(orientation_payload_or_None, effective_predicate)`` when a
    declaration reaches the pair, ``None`` when it does not (a non-containment
    predicate, an unreadable declaration set, or kinds no pack constrains).
    The orientation payload is present only when the ENDS move — a
    predicate-only rewrite is the same re-predication the hierarchy arm already
    performs, and does not inflate ``reoriented``.

    Measured (#14910, 2026-12-14): the extractor wrote ``Quickstart --hasPart-->
    Harbor`` beside the dispatch's ``Harbor --contains--> Quickstart`` for the
    same product/feature pair; the declaration puts the product first, so both
    were one edge and the reversed one survived only because no containment
    orientation leg existed.
    """
    try:
        from .connection_dispatch import (
            CONTAINER_FIRST,
            CONTAINMENT_DIRECTION,
            PART_FIRST,
        )
        from .relation_guards import ORIENTATION_REVERSED, RULE_ORIENTATION
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        return None
    direction = CONTAINMENT_DIRECTION.get(predicate)
    if direction is None:
        return None
    if not (isinstance(src_kind, str) and src_kind.strip()
            and isinstance(dst_kind, str) and dst_kind.strip()):
        return None
    if declarations is _CONTAINMENT_DECLARATIONS_UNSET:
        try:
            from .connection_dispatch import containment_declarations

            declarations = containment_declarations()
        except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
            return None
    if not declarations:
        return None
    # What the STATED spelling claims: container end and part end.
    if direction == CONTAINER_FIRST:
        claimed_container_kind, claimed_part_kind = src_kind, dst_kind
        claimed_container_is_src = True
    else:
        claimed_container_kind, claimed_part_kind = dst_kind, src_kind
        claimed_container_is_src = False
    match = None
    reversed_vs_decl = False
    for decl in declarations:
        if (_containment_kind_eq(claimed_container_kind, decl.container_kind)
                and _containment_kind_eq(claimed_part_kind, decl.part_kind)):
            match, reversed_vs_decl = decl, False
            break
        if (_containment_kind_eq(claimed_container_kind, decl.part_kind)
                and _containment_kind_eq(claimed_part_kind, decl.container_kind)):
            match, reversed_vs_decl = decl, True
            break
    if match is None:
        return None
    # Which ORIGINAL end is the declared container?
    if reversed_vs_decl:
        declared_container_is_src = not claimed_container_is_src
    else:
        declared_container_is_src = claimed_container_is_src
    # The declaration's OWN written order fixes which end is written first —
    # read from the declaration row (which stage 3 also reads), never re-derived
    # from a second lookup that can disagree with a `partOf` hierarchy row.
    want_src_is_container = match.written_as == CONTAINER_FIRST
    swap = want_src_is_container != declared_container_is_src
    if not include_unchanged and not swap and predicate == match.predicate:
        return None
    payload = None
    if swap:
        payload = {
            "outcome": ORIENTATION_REVERSED,
            "predicate": match.predicate,
            "stated": {"from": src_kind, "to": dst_kind},
            "written": {"from": dst_kind, "to": src_kind},
            "rule": RULE_ORIENTATION,
            "evidence": ("declared-containment"
                         if not reversed_vs_decl
                         else "declared-containment-reversed"),
            # `declaredFor` carries the declaration in its own WRITTEN order —
            # a `partOf` row is (part, container) exactly as the pack row spells
            # it, never re-ordered to container-first.
            "declaredFor": (
                [{"fromKind": match.part_kind, "toKind": match.container_kind}]
                if match.written_as == PART_FIRST
                else [{"fromKind": match.container_kind,
                       "toKind": match.part_kind}]),
            "message": (
                f"containment '{predicate}' ({src_kind} -> {dst_kind}) is "
                f"re-oriented to the declared containment "
                f"'{match.predicate}' ({match.container_kind} contains "
                f"{match.part_kind}) (#14910)"),
        }
    return payload, match.predicate


def _pair_orientation(
    predicate, src_kind, dst_kind, *, declared_pairs, semantics,
    stated_names, pair_names, registry, containment_rows, include_active_voice=True,
) -> tuple[dict | None, str] | None:
    """Keep an affirmative unchanged order distinct from a nonmatching pair."""
    if _subject_or_unresolved_ownership_abstain(predicate, src_kind, dst_kind):
        return None
    if declared_pairs is not None:
        stated = ((dst_kind, src_kind) if stated_names == pair_names[::-1]
                  and stated_names != pair_names else (src_kind, dst_kind))
        match = _declared_orientation_match(
            predicate, src_kind, dst_kind, declared_pairs, semantics=semantics,
            stated_kinds=stated, stated_names=stated_names,
            pair_names=pair_names, registry=registry,
            include_active_voice=include_active_voice)
        if match is not None:
            return match
    allow_owned = declared_pairs is not None
    correction = (_managed_by_orientation(
        predicate, src_kind, dst_kind, allow_owned=allow_owned)
        or _participates_in_orientation(predicate, src_kind, dst_kind))
    if correction is not None:
        return correction, predicate
    # These two readers report corrections only. A correction in the opposite
    # direction is positive evidence for keeping the stated order.
    if (_managed_by_orientation(predicate, dst_kind, src_kind, allow_owned=allow_owned)
            or _participates_in_orientation(predicate, dst_kind, src_kind)):
        return None, predicate
    if (declared_pairs is not None and containment_rows
            and (not semantics or semantics.strip().casefold() in ("", "haspart"))):
        return _containment_orientation(
            predicate, src_kind, dst_kind, containment_rows, include_unchanged=True)
    return None


def _fold_onto(
    edges: list[RelationEdge], kept_at: int, stated_predicate: str,
    *, stated_qualifier: str | None = None,
    effective_predicate: str | None = None,
) -> None:
    """Record a second, DIFFERENT stated verb absorbed by the edge at ``kept_at``.

    One edge, two stated meanings, and the second one is NAMED on the edge that
    absorbed it — the arms that dedup by an edge identity (mechanism for the
    direct writer, declared predicate for the structural writer) share this.
    A literal repeat of the SAME verb is not a fold: it is the same statement
    and no meaning was lost.

    ⛔ #15642 — the QUALIFIER is part of the statement's identity here. The
    structural writer MERGEs on the edge TYPE, so an `access` that reads a thing
    and an `access` that writes it over one pair are ONE edge — but they are not
    one fact, so a differing qualifier is a NAMED fold (`access:write`) rather
    than a silent duplicate. Without this the second qualifier vanished with
    ``dropped == 0``, which is the accounting hole the fold channel exists to
    close. (Holding both on the edge needs a property slot the structural mint
    does not have — an SDK surface change; `relation_write.RelationEdge.qualifier`
    states that residual.)
    """
    kept = edges[kept_at]
    if stated_predicate == kept.stated_predicate \
            and stated_qualifier == kept.qualifier:
        return
    label = (stated_predicate if stated_qualifier is None
             else f"{stated_predicate}:{stated_qualifier}")
    # An incoming verb equal to the edge's OWN effective spelling is not a second
    # meaning: after a containment re-predication the edge is written `partOfSprint`
    # while its `stated_predicate` is the caller's `contains`, so a second statement
    # spelled `partOfSprint` used to fold `partOfSprint` onto `partOfSprint`.
    if kept.write_path in (RELATION_DIRECT, RELATION_OPERATOR):
        kept_base = kept.label or kept.stated_predicate
    else:
        kept_base = kept.predicate or kept.stated_predicate
    kept_label = (kept_base if kept.qualifier is None
                  else f"{kept_base}:{kept.qualifier}")
    if label == kept_label or label in kept.folded:
        return
    # Two CONTAINMENT spellings over the same pair (`contains` / `hasPart` /
    # `partOfSprint`) are ONE fact once the declaration or the orientation leg
    # has re-predicated them to the SAME effective spelling: then it is not a
    # lost second meaning. Without this the plan was input-order dependent —
    # `[card contains S, S partOfSprint card]` recorded no fold, the reverse
    # order recorded `contains` as folded.
    # ⛔ Only when they actually resolve to the same effective spelling. Two
    # undeclared containment verbs over one pair (`contains` +
    # `decomposesInto` on unconstrained kinds) were NEVER unified by a
    # declaration: the second is a distinct stated verb folded onto the first
    # edge and must be NAMED, or the receipt reads `written=1, dropped=0,
    # folded=0` for two statements with an input-order-dependent keeper.
    try:
        from .connection_dispatch import CONTAINMENT_DIRECTION
        both_containment = (stated_predicate in CONTAINMENT_DIRECTION
                            and kept.stated_predicate in CONTAINMENT_DIRECTION)
    except Exception:  # noqa: BLE001, RUF100 — a cue read must not raise
        both_containment = False
    effective = (effective_predicate
                 if effective_predicate is not None else stated_predicate)
    if (both_containment and stated_qualifier == kept.qualifier
            and effective == kept_base):
        return
    edges[kept_at] = dataclasses.replace(
        kept, folded=(*kept.folded, label))


def _folded_meaning_drops(
    drops: list[RelationDrop], edge: RelationEdge, why: str,
) -> None:
    """Name every MEANING a refused edge had absorbed — ONE helper, every channel.

    ⛔ A REFUSAL MUST ACCOUNT FOR EVERY MEANING IT LOSES, ON EVERY CHANNEL. An edge
    can carry ``folded`` verbs (`_fold_onto`), and the ``written + dropped + folded``
    reconciliation this module promises (:docstring ACCOUNTING) counts a fold only on
    an edge that LANDED, so a refusal arm that names the STATED verb alone makes that
    promise false for a two-statement population — the absorbed verb appears in no
    edge and in no drop row. The writer-refusal arm has done this since #11548 round
    3; the cardinality guard's arm was measured losing the same meaning (#15075
    review, P2: `protects` refusing the edge that carried `producedBy` reported
    ``written=1, dropped=1, folded=0`` for a stated population of **3**).

    ⛔ ONE HELPER, NOT TWO COPIES. Two channels already existed and drifted; a third
    refusal site must not be able to repeat the omission by not knowing about it.
    """
    for folded_verb in edge.folded:
        drops.append(RelationDrop(
            edge.src_name, edge.dst_name, folded_verb,
            f"this meaning was folded onto {edge.stated_predicate!r} "
            f"({edge.predicate!r}), whose write was refused ({why}) — "
            f"the fold lost the meaning with the edge"))


def _stated_verdict(predicate: str, mechanism: str | None) -> tuple[str, ...]:
    """The registry's declared write paths for this verb, consumed verbatim."""
    try:
        return tuple(relation_write_paths(
            {"predicate": predicate, "mechanism": mechanism}) or ())
    except Exception:  # noqa: BLE001, RUF100 — same rule: never abort on a read
        return ()


def _single_valued_violations(edges: list[RelationEdge],
                              drops: list[RelationDrop],
                              entity_index: dict | None = None,
                              ) -> tuple[list[RelationEdge], list[RelationDrop]]:
    """Refuse a SECOND value for a slot a pack declared single-valued (#14924).

    `packs/*/manifest.yaml` declares a relation's `cardinality`
    (`one_to_one` / `one_to_many` / `many_to_one` / `many_to_many`), the registry
    validates it at load, and until now NOTHING read it: two narratives could say
    "Priya owns the account" and "Marcus owns the account" and the capture wrote both
    edges, so a disagreement looked exactly like two independent facts.

    ⛔ THREE RULES, each one because its absence was measured:

    1. **The declarations must AGREE for that predicate AND that kind pair.** The
       shipped packs declare `addresses` twice with different cardinalities
       (`dev:epic -> core:goal many_to_many`, `dev:indicator -> core:goal many_to_one`),
       so collapsing them into one dict per predicate lets registry ORDER decide — and
       a permutation of the same list then drops a true many-valued edge. A predicate
       whose declarations disagree for the pair in hand answers NOTHING here, which is
       the same fail-closed rule `declared_relations.cardinality_for_predicate` keeps.
    2. **The KIND PAIR decides which rule applies**, resolved from `entity_index`
       (`{name: [(graph_id, kind), …]}`). One verb's rule is not applied to every pair
       that shares the verb.
    3. **Each end has its own guard, and both run.** `many_to_one` (A→B) means each A
       has ONE B, so a second edge out of the same A is the violation; `one_to_many`
       means each B has ONE A, so a second edge into the same B is; `one_to_one` is
       BOTH — an `elif` ordering that claimed `one_to_one` in the first branch left the
       target end unguarded (measured).
    4. **The slot's identity is the DECLARED RELATION, and only a guarded edge fills
       it.** The direct arm writes `predicate="IMPL"`, so keying on the written
       predicate made one slot out of every IMPL verb sharing a source, and an edge no
       declaration covered could be the `first` a later one disagreed with (#15075
       review, P1).

    ⛔ WHY A NAMED DROP AND NOT A SILENT REPLACE OR A CONFLICT EDGE. The first value is
    kept and every later one is reported through the channel this path already uses for
    every other refusal — so the claim is not lost, it is RECORDED as seen-and-refused
    with the pack rule that refused it. A silent replace would delete a stated claim; a
    conflict edge between the two VALUES would be false (both people exist).
    """
    if not edges:
        return edges, drops
    try:
        from .declared_relations import declared_relations

        declarations = list(declared_relations() or ())
    except Exception:
        return edges, drops
    if not declarations:
        return edges, drops

    def _bare(kind: str) -> str:
        return str(kind or "").split(":")[-1].replace("_", " ").lower()

    def _kinds_of(node_id: str) -> set[str]:
        if not entity_index:
            return set()
        out: set[str] = set()
        for entries in entity_index.values():
            for gid, kind in entries or ():
                if str(gid) == str(node_id):
                    out.add(_bare(kind))
        return out

    def _declared_relation(edge: RelationEdge) -> str:
        """The predicate a PACK declares the cardinality on — never the mechanism.

        ⛔ THE MECHANISM IS NOT THE RELATION (#15075 review, P1). On the direct arm
        `create_direct_edge` writes `predicate="IMPL"` (or `"NAND"`) and the story's
        own verb rides `stated_predicate` alone — so keying the slot on
        `edge.predicate` gave EVERY IMPL-bound verb out of one source ONE slot. Two
        independent true facts (`A protects P`, `A is produced by Q`, both
        `venture:asset → venture:program`, both `many_to_one` in
        `packs/venture/manifest.yaml`) then collapsed into a disagreement, and the
        refusal named a declaration that does not exist ("the packs declare 'IMPL'").

        The declared relation is the identity on BOTH arms, but it lives in different
        fields: the direct arm's `predicate` is the MECHANISM (`IMPL`/`NAND`), its
        `label` is the effective meaning (the declared spelling after a containment
        re-predication, else the stated verb), and its `stated_predicate` is the verb
        the caller wrote, while a structural edge writes its own predicate. So the
        field is chosen by the WRITE PATH, never by guessing which one “looks like” a
        verb — and `or` keeps an edge that carries no stated verb from keying a slot
        on the empty string. Reading `stated_predicate` FIRST on the direct arm keyed
        a re-predicated `contains` edge on `contains` instead of the declared
        `partOfSprint` it was written as, so the declared cardinality guard never ran.
        """
        if edge.write_path in (RELATION_DIRECT, RELATION_OPERATOR):
            return edge.label or edge.stated_predicate or edge.predicate
        return edge.predicate or edge.stated_predicate

    def _cardinality_for(edge: RelationEdge, declared_relation: str) -> str:
        """The agreed cardinality for THIS edge's relation and kind pair, or ''."""
        src_kinds, dst_kinds = _kinds_of(edge.src_id), _kinds_of(edge.dst_id)
        found: set[str] = set()
        for decl in declarations:
            if decl.predicate != declared_relation:
                continue
            if not decl.cardinality:
                continue
            # the declaration's ends must match the pair, when both are resolvable
            ends_from = _bare(decl.from_kind) if decl.from_kind else ""
            ends_to = _bare(decl.to_kind) if decl.to_kind else ""
            if ends_from and src_kinds and ends_from not in src_kinds:
                continue
            if ends_to and dst_kinds and ends_to not in dst_kinds:
                continue
            found.add(decl.cardinality)
        # ⛔ one answer or NOTHING: two declarations disagreeing is not a rule to apply,
        # it is a question this guard cannot answer.
        return found.pop() if len(found) == 1 else ""

    kept: list[RelationEdge] = []
    seen_src: dict[tuple[str, str], RelationEdge] = {}
    seen_dst: dict[tuple[str, str], RelationEdge] = {}
    for edge in edges:
        declared_relation = _declared_relation(edge)
        card = _cardinality_for(edge, declared_relation)
        guard_src = card in ("many_to_one", "one_to_one")
        guard_dst = card in ("one_to_many", "one_to_one")
        refused = None
        if guard_src:
            first = seen_src.get((declared_relation, edge.src_id))
            if first is not None and first.dst_id != edge.dst_id:
                refused = first
        if refused is None and guard_dst:
            first = seen_dst.get((declared_relation, edge.dst_id))
            if first is not None and first.src_id != edge.src_id:
                refused = first
        if refused is not None:
            why = (
                f"the packs declare {declared_relation!r} {card} for this kind "
                f"pair — one value per slot — so this is a DISAGREEMENT with "
                f"{refused.src_name!r} → {refused.dst_name!r}, not a second fact; "
                "the first stands and this one is recorded rather than written")
            drops.append(RelationDrop(
                edge.src_name, edge.dst_name, edge.stated_predicate, why))
            # ⛔ THE MEANINGS THIS EDGE ABSORBED ARE LOST WITH IT TOO (#15075
            # review, P2). A planned edge can carry folds (`_fold_onto` runs at
            # PLANNING time, before this guard), and `folded` is counted by
            # `apply_relation_edges` only from edges that LANDED — so naming the
            # stated verb alone leaves every folded verb in no edge and no drop
            # row, and the receipt under-counts the stated population.
            _folded_meaning_drops(drops, edge, why)
            continue
        # ⛔ ONLY AN EDGE ITS OWN RULE GUARDS MAY OCCUPY A SLOT (#15075 review, P1).
        # Registering EVERY kept edge let one this guard could not decide (no
        # declaration for its kind pair, or `many_to_many`) be the `first` that
        # refused a later, genuinely single-valued one — a disagreement invented
        # against an edge no pack rule spoke about.
        if guard_src:
            seen_src.setdefault((declared_relation, edge.src_id), edge)
        if guard_dst:
            seen_dst.setdefault((declared_relation, edge.dst_id), edge)
        kept.append(edge)
    return kept, drops


def plan_relation_edges(
    relations,
    entity_index: dict,
    registry=None,
    *,
    event_index: dict | None = None,
    declared=None,
) -> tuple[list[RelationEdge], list[RelationDrop]]:
    """``(edges, drops)`` for the narrative's relations — the plan, no writes.

    ``entity_index`` is ``{name: [(graph_id, kind), …]}``: every entity THIS
    capture wrote, keyed by the name the story used. When provided,
    ``event_index`` supplies only the destination of oriented participation
    edges, keyed by Event content in the same format. ``registry``/``declared``
    are the ``pack_hierarchy`` seams (a test passes its own catalog).

    Pure: same inputs → same plan, so the plan is comparable across runs (the
    producer's half of idempotence; the writers' ``MERGE`` is the other half).
    """
    from .pack_hierarchy import (
        HIERARCHY_STRUCTURAL,
        declared_hierarchy,
        plan_hierarchy_edges,
    )
    from .projection.edges import _VALID_EDGE_PREDICATES

    declared_edges = (declared if declared is not None
                      else declared_hierarchy(registry))
    edges: list[RelationEdge] = []
    drops: list[RelationDrop] = []
    #: The edge identity the STRUCTURAL arms dedup on — ``(predicate, src,
    #: dst)`` — mapped to the index of the edge it planned, so a second, DIFFERENT
    #: stated verb over the same pair is recorded as a FOLD on that edge instead
    #: of vanishing through a bare ``continue`` (#11548 round 3, P2).
    structural_at: dict[tuple[str, str, str], int] = {}
    #: The DIRECT arm's edge identity is the MECHANISM, not the predicate (see
    #: the fold comment below) — kept apart from ``structural_at`` so a
    #: structural ``IMPL`` and a direct ``IMPL`` between one pair can never be
    #: read as the same edge.
    direct_at: dict[tuple[str, str, str], int] = {}
    #: Operator-arm identity: ``(mechanism, label, src_id, dst_id)`` so distinct
    #: verbs sharing ``coherence`` stay distinct mitigable operators while
    #: literal repeats dedup cleanly.
    operator_at: dict[tuple[str, str | None, str, str], int] = {}
    #: The STATEMENTS already reported as dropped. A literal repeat of an
    #: un-writable statement is one statement, exactly as it is on the landing
    #: arms (see :func:`_drop_once`).
    seen_drops: set[tuple[str, str, str, str | None]] = set()
    #: The packs' declared relation pairs, read ONCE per plan (#14304) — the
    #: same lazy read the pair leg makes per door write, hoisted so a capture
    #: with thirty relations does not rebuild the table thirty times.
    #: ``None`` = the declarations could not be read, in which case the
    #: orientation leg abstains for EVERY relation rather than re-reading per
    #: row and answering differently for two rows of one capture.
    declared_pairs: dict | None = None
    declared_pairs_read = False
    #: The containment declarations, read ONCE against the SAME catalog seams
    #: (`declared`/`registry`) the rest of the plan reads — the leg must not
    #: consult the process-wide catalog when the caller named another one.
    containment_rows: list | None = None
    containment_rows_read = False
    #: #15642 — the pairs the narrative states as `serves`, as ``(provider,
    #: consumer)``. `"Y serves X"` and `"X dependsOn Y"` are ONE fact from
    #: opposite ends, so the second spelling must not be written as well: it
    #: would count the fact twice in retrieval AND in belief propagation. Built
    #: from the WHOLE stated list BEFORE the loop, so the refusal does not depend
    #: on the order the story happened to list the two statements in.
    #: ⛔ Only the INVERSE of a stated `serves` is refused. `dependsOn` itself is
    #: untouched — a prerequisite that is not a service ("the deploy cannot run
    #: until the build passes") writes exactly as it always did.
    served_pairs: set[tuple[str, str]] = set()
    realised_pairs: set[tuple[str, str]] = set()
    for _rel in relations or ():
        if not isinstance(_rel, dict):
            continue
        _p = str(_rel.get("predicate") or "").strip()
        _s = str(_rel.get("src") or "").strip()
        _d = str(_rel.get("dst") or "").strip()
        if not (_s and _d):
            continue
        _meaning = _relation_meaning(_p, _rel.get("semantics"))
        if _p == "serves":
            served_pairs.add((_s, _d))
        elif _meaning == "realises":
            # Both orders, so a `produces` twin is deferred for the oriented
            # identity check below whichever way the orientation leg flips the
            # stated realises pair (#15674 review P2).
            realised_pairs.add((_s, _d))
            realised_pairs.add((_d, _s))
    #: #15666 review P2 / #15674 — inverse-spelling rows (`dependsOn` mirroring
    #: `serves`, and `produces` mirroring `realises`) held back until the twin's
    #: fate is known. ⛔ The suppression below is decided from the PLANNED edge
    #: set, never from the mere presence of the statement: if the twin is refused
    #: by any arm, the deferred row survives rather than dropping both halves of
    #: one fact. Order-independence is preserved by PLANNING deferred rows last.
    inverse_spelling: list[dict] = []
    _in_order: list[dict] = []
    for _rel in relations or ():
        if not isinstance(_rel, dict):
            continue
        _pred = str(_rel.get("predicate") or "").strip()
        _src = str(_rel.get("src") or "").strip()
        _dst = str(_rel.get("dst") or "").strip()
        _pred_meaning = _relation_meaning(_pred, _rel.get("semantics"))
        if ((_pred == "dependsOn" and _src and _dst and (_dst, _src) in served_pairs)
                or (_pred_meaning == "produces" and _src and _dst
                    and (_dst, _src) in realised_pairs)):
            inverse_spelling.append(_rel)
        else:
            _in_order.append(_rel)
    # The deferred rows are planned LAST, after every statement whose fate they
    # depend on — which is what keeps the refusal order-independent without
    # guessing: whether the twin was PLANNED is read from `edges`, not from the
    # stated list.
    _in_order.extend(inverse_spelling)
    for rel in _in_order:
        src = str(rel.get("src") or "").strip()
        dst = str(rel.get("dst") or "").strip()
        predicate = str(rel.get("predicate") or "").strip()
        if not src or not dst or not predicate:
            continue
        _carried_stated = rel.get("stated_predicate")
        stated_predicate = (
            _carried_stated.strip()
            if isinstance(_carried_stated, str) and _carried_stated.strip()
            else predicate)
        semantics = rel.get("semantics")
        semantics = semantics if isinstance(semantics, str) else None
        raw_qualifier = rel.get("qualifier")
        # ── #15674 (owner decision 2026-12-10): `uses` is an alias/synonym of
        # `access(read)`, never a separate competing edge type. Normalising here
        # preserves `stated_predicate="uses"` on the receipt and lets `uses` and
        # an explicit `access` on the same pair fold onto ONE edge instead of
        # double-counting in retrieval and belief propagation.
        _pred_fold = predicate.strip().casefold()
        _sem_fold = (semantics.strip().casefold()
                     if isinstance(semantics, str) and semantics.strip()
                     else "")
        if _pred_fold == "uses" or _sem_fold == "uses":
            predicate = "access"
            semantics = "access"
            if raw_qualifier is None or (
                isinstance(raw_qualifier, str) and not raw_qualifier.strip()
            ):
                raw_qualifier = "read"
        # ── #14936 (Owner Decision 1, 2026-12-16): align `memberOf` and
        # `hasMember` onto `hasPart` with defined direction
        # (`group -[:hasPart]-> member`). `memberOf` (`member -> group`)
        # reverses its endpoints below; `hasMember` (`group -> member`) keeps
        # its order. Preserves `stated_predicate` on the receipt and lets
        # `memberOf`, `hasMember`, and explicit `hasPart` on the same pair
        # fold onto ONE edge instead of double-counting.
        _member_of_pred = _pred_fold == "memberof" or _sem_fold == "memberof"
        _has_member_pred = _pred_fold == "hasmember" or _sem_fold == "hasmember"
        if _member_of_pred or _has_member_pred:
            predicate = "hasPart"
            if semantics is None or isinstance(semantics, str):
                semantics = "hasPart"
        # v2 has already oriented participation. Keep Event IDs private to
        # its destination, even if a stored product has the very same name.
        endpoints = entity_index
        if predicate == "participatesIn" and event_index is not None:
            endpoints = {src: entity_index.get(src), dst: event_index.get(dst)}
        reason = _endpoint_reason(endpoints, src) \
            or _endpoint_reason(endpoints, dst)
        if reason is not None:
            _drop_once(drops, seen_drops, src=src, dst=dst, predicate=predicate,
                       semantics=semantics, reason=reason)
            continue
        # ── #15642 — the QUALIFIER, validated HERE as well as at the extractor
        # (ONE rule, `pack_registry.validate_relation_qualifier`, so the two
        # doors cannot disagree). A missing/invalid qualifier on a meaning that
        # REQUIRES one REFUSES the relation and says why — never written
        # unqualified, because an unqualified `access` asserts no more than the
        # `dependsOn` collapse this relation exists to undo.
        # #15737 review P2 — asked about the DECLARED MEANING when the record
        # states a recognised one, else the verb (`qualifier_subject`): the rule
        # is declared over meanings, and keying on the verb refused
        # `predicate: reads, semantics: access, qualifier: read` while letting
        # `semantics: access` through with no qualifier at all.
        qualifier, qualifier_refusal = validate_relation_qualifier(
            qualifier_subject(semantics, predicate), raw_qualifier)
        if qualifier_refusal is not None:
            _drop_once(drops, seen_drops, src=src, dst=dst, predicate=predicate,
                       semantics=semantics, reason=qualifier_refusal)
            continue
        # ── #15642 / #15674 — ONE FACT, ONE EDGE.
        if (predicate == "dependsOn" and (dst, src) in served_pairs
                and _serves_in_plan(edges, provider=dst, consumer=src)):
            _drop_once(
                drops, seen_drops, src=src, dst=dst, predicate=predicate,
                semantics=semantics,
                reason=(
                    f"`{src} dependsOn {dst}` is the INVERSE SPELLING of "
                    f"the stated `{dst} serves {src}` — one fact, one edge "
                    f"(#15642): `serves` records provider -> consumer and "
                    f"the consumer's dependency is IMPLIED, never written. "
                    f"`{dst} serves {src}` is the spelling PLANNED for this "
                    f"fact, and whether it reached the graph is reported on "
                    f"that edge's own row — this leg cannot know it yet "
                    f"(#15737 review P2)"))
            continue
        _stated_src = rel.get("stated_src")
        _stated_dst = rel.get("stated_dst")
        _guard_src = (_stated_src.strip()
                      if isinstance(_stated_src, str) and _stated_src.strip()
                      else src)
        _guard_dst = (_stated_dst.strip()
                      if isinstance(_stated_dst, str) and _stated_dst.strip()
                      else dst)
        _is_produces = _relation_meaning(predicate, semantics) == "produces"
        _stated_predicate = predicate
        src_id, src_kinds = _entity_kinds(endpoints, src)
        dst_id, dst_kinds = _entity_kinds(endpoints, dst)

        # #14936 (Owner Decision 1, 2026-12-16): `memberOf` (member -> group)
        # normalises onto `hasPart` (group -> member) by reversing its endpoints
        # and declaring the reversal on `RelationEdge.orientation`.
        _member_of_orientation: dict | None = None
        if _member_of_pred:
            _orig_src_kind = src_kinds[0] if src_kinds else None
            _orig_dst_kind = dst_kinds[0] if dst_kinds else None
            src_id, dst_id = dst_id, src_id
            src_kinds, dst_kinds = dst_kinds, src_kinds
            try:
                from .relation_guards import ORIENTATION_REVERSED, RULE_ORIENTATION
            except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
                ORIENTATION_REVERSED = "reversed_orientation"
                RULE_ORIENTATION = "relation_orientation"
            _member_of_orientation = {
                "outcome": ORIENTATION_REVERSED,
                "predicate": "hasPart",
                "stated": {"from": _orig_src_kind or src, "to": _orig_dst_kind or dst},
                "written": {"from": _orig_dst_kind or dst, "to": _orig_src_kind or src},
                "rule": RULE_ORIENTATION,
                "evidence": "ontology-14936-memberOf-to-hasPart",
                "declaredFor": [{"fromKind": "Group", "toKind": "Member"}],
                "message": (
                    f"memberOf ({src} -> {dst}) is normalised to hasPart "
                    f"({dst} -> {src}) (#14936)"
                ),
            }

        # ── 0. the DECLARED orientation of the pair outranks the WORD ORDER
        # (#14304). This is BEFORE the hierarchy arm on purpose: the declaration
        # is the pack's statement about how the two ENDS relate, so it governs
        # which pair the hierarchies below are even asked about. A reversed pair
        # is REDIRECTED, never dropped (`docs/ax/ax-principles.md` §1) — the
        # correction rides ``RelationEdge.orientation`` onto the receipt and the
        # warnings channel, so it is DECLARED rather than silently applied.
        # ``src``/``dst`` NAMES are deliberately left as STATED: they identify
        # the statement (a drop row quotes them back to the caller), while
        # ``src_id``/``dst_id`` are what the graph is asked to hold.
        if not declared_pairs_read:
            declared_pairs_read = True
            try:
                from .relation_guards import declared_relation_pairs

                declared_pairs = (declared_relation_pairs(registry)
                                  if registry is not None
                                  else declared_relation_pairs())
            except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
                declared_pairs = None
        if not containment_rows_read:
            containment_rows_read = True
            try:
                from .connection_dispatch import containment_declarations

                containment_rows = containment_declarations(
                    declared_pairs if declared_pairs is not None else {},
                    hierarchy=declared_edges)
            except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
                containment_rows = None
        # #18034: receipts may differ in their witness kinds. Only a change
        # in written direction or predicate constitutes a competing outcome.
        matches = {}
        for src_kind in src_kinds or (None,):
            for dst_kind in dst_kinds or (None,):
                match = _pair_orientation(
                    predicate, src_kind, dst_kind, declared_pairs=declared_pairs,
                    semantics=semantics, stated_names=(_guard_src, _guard_dst),
                    pair_names=(src, dst), registry=registry,
                    containment_rows=containment_rows, include_active_voice=False)
                if match is not None:
                    payload, verb = match
                    matches.setdefault((payload is not None, verb), match)
        orientation = None
        if not matches and _is_produces and _produces_is_active(predicate):
            # Voice is a fallback for the whole statement, independent of kinds.
            match = _pair_orientation(
                predicate, next(iter(src_kinds), None), next(iter(dst_kinds), None),
                declared_pairs=declared_pairs, semantics=semantics,
                stated_names=(_guard_src, _guard_dst), pair_names=(src, dst),
                registry=registry, containment_rows=containment_rows)
            if match is not None:
                payload, verb = match
                matches[(payload is not None, verb)] = match
        if len(matches) == 1:
            orientation, predicate = next(iter(matches.values()))
            if orientation is not None:
                src_id, dst_id = dst_id, src_id
                src_kinds, dst_kinds = dst_kinds, src_kinds

        # The twin identity is the STORED direction the produces MEANING
        # records for its STATED endpoints — not the planner's oriented ids.
        # A directly-declared `produces` pair resolves `as_asked` on the
        # orientation leg, while the active word still records target -> source
        # (`_meaning_orientation_outcome`, ONTOLOGY §8), so comparing the leg's
        # oriented ids kept an inverse `produces` twin beside the planned
        # `realises` edge (and dropped a same-direction one) for those pairs.
        if _is_produces and (dst, src) in realised_pairs:
            _guard_src_id, _guard_src_kinds = _entity_kinds(endpoints, _guard_src)
            _guard_dst_id, _guard_dst_kinds = _entity_kinds(endpoints, _guard_dst)
            _twin_outcomes = {
                _outcome
                for _src_kind in _guard_src_kinds or (None,)
                for _dst_kind in _guard_dst_kinds or (None,)
                if (_outcome := _meaning_orientation_outcome(
                    _stated_predicate, semantics, _src_kind, _dst_kind,
                    registry)) is not None}
            if ("reversed_orientation" in _twin_outcomes
                    and "as_asked" in _twin_outcomes):
                # Conflicting kind-pair witnesses: never guess a stored order.
                _expected_realises = None
            elif "reversed_orientation" in _twin_outcomes:
                _expected_realises = (_guard_dst_id, _guard_src_id)
            else:
                _expected_realises = (_guard_src_id, _guard_dst_id)
            if (_expected_realises is not None
                    and _realises_in_plan_by_ids(
                        edges, src_id=_expected_realises[0],
                        dst_id=_expected_realises[1])):
                _drop_once(
                    drops, seen_drops, src=src, dst=dst,
                    predicate=_stated_predicate,
                    semantics=semantics,
                    reason=(
                        f"`{src} produces {dst}` and a planned `realises` over the "
                        f"same pair are ONE fact from opposite ends — one fact, one "
                        f"edge (#15674): `realises` records concrete thing -> "
                        f"capability and the competing `produces` edge is not "
                        f"written alongside it. `realises` is the spelling PLANNED "
                        f"for this fact"))
                continue
        if orientation is None and _member_of_orientation is not None:
            orientation = _member_of_orientation

        # ── 1. a DECLARED hierarchy over the stated pair wins ──────────────
        # ⛔ `#11608`: the ORACLE matches on the declared side's exact namespaced
        # spelling, while the candidate kinds carry whatever spelling the payload
        # landed with (namespaced, bare, any case — all admitted by the write
        # gate) and a one-node/many-kinds endpoint carries more than one. Passing
        # one kind straight through silently missed the declaration on a legal
        # spelling AND made the plan a function of payload order. Every recorded
        # kind is therefore mapped onto the declared spellings it can denote; the
        # declared kind PAIRS those candidates denote are read from the
        # declarations, and only when exactly ONE pair matched is that pair's
        # candidate set handed to the oracle (which then decides which
        # declaration(s) over that pair apply). Two declared pairs through
        # spelling ambiguity are never guessed through — the plan falls through
        # to the story's own verb.
        planned = []
        # A forward-only hierarchy lookup cannot settle competing orientations.
        if declared_edges and len(matches) <= 1:
            _src_spellings = _declared_kind_spellings(src_kinds, declared_edges)
            _dst_spellings = _declared_kind_spellings(dst_kinds, declared_edges)
            # Which declared kind PAIRS these candidates denote — read from the
            # declarations, not from the oracle's output, because the oracle
            # dedups two declarations of the same predicate before returning and
            # a spelling ambiguity would then look like a single match. Pairs
            # are compared under the same kind-equivalence rule as the candidates
            # (`_kind_spelling_eq`): two declarations of ONE pair that differ only
            # in case are one pair, not an ambiguity.
            _matched_pairs: list[tuple[str, str]] = []
            for _d in declared_edges:
                if not (_d.from_kind in _src_spellings
                        and _d.to_kind in _dst_spellings):
                    continue
                pair = (_d.from_kind, _d.to_kind)
                if not any(_kind_spelling_eq(_d.from_kind, fk)
                           and _kind_spelling_eq(_d.to_kind, tk)
                           for fk, tk in _matched_pairs):
                    _matched_pairs.append(pair)
            if len(_matched_pairs) == 1:
                _candidates = [
                    (fk, src_id, tk, dst_id)
                    for fk in _src_spellings for tk in _dst_spellings
                    if _kind_spelling_eq(fk, _matched_pairs[0][0])
                    and _kind_spelling_eq(tk, _matched_pairs[0][1])]
                planned = plan_hierarchy_edges(
                    _candidates, registry, declared=declared_edges)
        if planned:
            # ⛔ ONE statement, at most ONE accounted outcome. A pack may declare
            # a kind pair on BOTH legs, and `plan_hierarchy_edges` returns one
            # entry per DECLARATION (not one per pair) — so the old loop landed
            # the structural edge and appended a drop row for the operator one,
            # reporting the SAME statement as written AND lost:
            # `written + dropped == 2` for a stated population of 1 (#11548
            # review F3(a)). The operator declaration is a fact about the PACK —
            # `pack_hierarchy.hierarchy_diagnostics` is its named home — not a
            # loss of the story's statement, so it is reported only when
            # nothing for this statement landed.
            landed = False
            lost_reason = ""
            for edge in planned:
                if edge.write_path != HIERARCHY_STRUCTURAL:
                    if not lost_reason:
                        operator_paths = ", ".join(sorted({
                            e.predicate for e in planned
                            if e.write_path != HIERARCHY_STRUCTURAL}))
                        lost_reason = (
                            f"the pack {edge.pack!r} declares "
                            f"{edge.from_kind} → {edge.to_kind} on the OPERATOR "
                            f"path ({operator_paths}) — this leg writes Object "
                            f"endpoints and does not mint a carrying operator")
                    continue
                key = (edge.predicate, src_id, dst_id)
                kept_at = structural_at.get(key)
                if kept_at is not None:
                    # A second statement over the same DECLARED pair plans the
                    # same edge. A different verb is a second meaning folded
                    # onto it and is NAMED; a literal repeat is the same
                    # statement and is deduped silently.
                    _fold_onto(edges, kept_at, stated_predicate,
                               stated_qualifier=qualifier,
                               effective_predicate=edge.predicate)
                    landed = True
                    continue
                routed = _routed_away_reason(edge.predicate)
                if routed:
                    if not lost_reason:
                        lost_reason = routed
                    continue
                structural_at[key] = len(edges)
                edges.append(RelationEdge(
                    src_id=src_id, dst_id=dst_id, predicate=edge.predicate,
                    write_path=RELATION_STRUCTURAL, declared_by=edge.pack,
                    stated_predicate=stated_predicate,
                    src_name=src, dst_name=dst, orientation=orientation,
                    qualifier=qualifier,
                    meaning=_relation_meaning(predicate, semantics)))
                landed = True
            if not landed:
                _drop_once(drops, seen_drops, src=src, dst=dst,
                           predicate=predicate, semantics=semantics,
                           reason=lost_reason)
            continue

        # ── 2. the story's own verb, through the registry's verdict ────────
        mechanism = _mechanism_for(predicate, semantics, registry)
        paths = _stated_verdict(predicate, mechanism)
        if not paths:
            _drop_once(
                drops, seen_drops, src=src, dst=dst, predicate=predicate,
                semantics=semantics,
                reason=(
                    # #12067 review: a verb whose OWN declaration names a
                    # mechanism this leg cannot carry must say so. The generic
                    # text below claims it is "not bound to a mechanism", which
                    # is false for a `coherence` row — and a false reason sends
                    # the pack author to fix the one thing that is already right.
                    _uncarriable_reason(predicate, semantics, registry)
                    or (
                        f"`{predicate}` binds no declared write path "
                        f"(relation_write_paths() -> ()) — it is neither in the "
                        f"structural writer's predicate set nor bound to a "
                        f"mechanism, so nothing is written and nothing is "
                        f"inferred in its place")))
            continue
        if (RELATION_STRUCTURAL in paths and predicate in _VALID_EDGE_PREDICATES
                and predicate not in _OPERATOR_FIRST_PREDICATES):
            # ⛔ THE STRUCTURAL ARM KEEPS THE EDGE AND RECORDS NOTHING (#12067
            # review rounds 14 and 15). Round 14 made it DROP a verb whose
            # declaration is uncarriable; round 15 measured two reasons that is
            # wrong, and one reason a DISCLOSURE on the drop channel is wrong too:
            #
            #   * this arm writes the PREDICATE's own structural edge, whose rel
            #     type IS the predicate (`dependsOn`, `hasPart`). It carries no
            #     mechanism and is never priced (`ep._factor_pairs` reads operator
            #     points and `:IMPL|:NAND` only), so nothing is "re-spelled as
            #     IMPL" that a drop would be protecting us from;
            #   * dropping made the DECLARATION decide whether a structural FACT
            #     is recorded, for a difference that changes no belief — and the
            #     fact has no other carrier (entity→entity relations have no
            #     operator route). `mechanism: IMPL`/`NAND` over the same
            #     predicate still write the edge (measured), so the drop was the
            #     only asymmetry;
            #   * ⛔ AND THE DROP CHANNEL CANNOT SAY "WRITTEN" (review round 15,
            #     VGATE). `plan_relation_edges`' receipt counts `written +
            #     dropped + folded` against the stated population on EVERY arm
            #     (:136, :907), and the capture path prefixes every drop row with
            #     "narrative relation not written (#11237)". Recording a WRITTEN
            #     edge there made the receipt `written=1, dropped=1` for one
            #     statement, and emitted a warning asserting both "not written"
            #     and "EDGE WRITTEN" — the same false-record failure this was
            #     fixing, moved rather than removed.
            #
            # So the edge lands, the mechanism is not carried, and nothing is
            # recorded per write: the mechanism's absence is an OPEN FOLLOW-UP
            # (bare-edge carriage, #12067), disclosed once where a pack author
            # reads it (`packs/_template/manifest.yaml`), not as a per-write drop.
            key = (predicate, src_id, dst_id)
            kept_at = structural_at.get(key)
            if kept_at is not None:
                _fold_onto(edges, kept_at, stated_predicate,
                           stated_qualifier=qualifier,
                           effective_predicate=predicate)
                continue
            routed = _routed_away_reason(predicate)
            if routed:
                _drop_once(drops, seen_drops, src=src, dst=dst,
                           predicate=predicate, semantics=semantics,
                           reason=routed)
                continue
            structural_at[key] = len(edges)
            edges.append(RelationEdge(
                src_id=src_id, dst_id=dst_id, predicate=predicate,
                write_path=RELATION_STRUCTURAL, declared_by=None,
                stated_predicate=stated_predicate,
                src_name=src, dst_name=dst, orientation=orientation,
                qualifier=qualifier,
                meaning=_relation_meaning(predicate, semantics)))
            continue
        if mechanism in _OPERATOR_MECHANISMS:
            # Operator-minting carriage for `coherence` (Canonical Ontology
            # v3.50 §8 / D3.3b-A / #12067): `serves`, `"coherence"`, and
            # non-structural pack-declared `coherence` verbs (`gatedBy`,
            # `blocks`, `decomposesInto`, `partOfSprint`, `constrainedBy`, …)
            # mint a mitigable operator Point instead of a bare edge.
            label = predicate if predicate not in _OPERATOR_MECHANISMS else None
            if label is None and semantics and semantics != mechanism:
                label = semantics
            key = (mechanism, label, src_id, dst_id)
            if key in operator_at:
                continue
            operator_at[key] = len(edges)
            planned_dir, op_semantics, dir_basis = _operator_direction_and_semantics(
                label, predicate, semantics,
                _declared_meaning_for(predicate, registry),
                _declared_direction_for(predicate, registry),
            )
            edges.append(RelationEdge(
                src_id=src_id, dst_id=dst_id, predicate=mechanism,
                write_path=RELATION_OPERATOR, declared_by=None,
                stated_predicate=stated_predicate, mechanism=mechanism,
                label=label, src_name=src, dst_name=dst,
                orientation=orientation, qualifier=qualifier,
                meaning=_relation_meaning(predicate, semantics),
                direction=planned_dir,
                semantics=op_semantics,
                direction_basis=dir_basis))
            continue
        if mechanism in _DIRECT_MECHANISMS:
            # The operator-less half of the declared mechanism. The MEANING
            # rides `label` so the two layers stay separate (#7852): the edge
            # type is the mechanism, the label is what the story meant.
            label = predicate if predicate not in _DIRECT_MECHANISMS else None
            if label is None and semantics and semantics != mechanism:
                label = semantics
            # ⛔ The identity here is the MECHANISM, and that is the writer's
            # own contract, not a choice made here: ``create_direct_edge`` is a
            # bare-pattern MERGE — "exactly one edge per (src,tgt,type),
            # last-writer-wins on attribute change". So two stated verbs that
            # bind the SAME mechanism between the SAME pair CANNOT be two
            # edges. The second meaning is FOLDED onto the first and recorded
            # on ``RelationEdge.folded``, because the module's own rule is
            # "a refusal is NAMED, never silent" and an uncounted fold makes a
            # session that stated three relations report ``written=2,
            # dropped=0`` with the third meaning nowhere (#11548 review, P2).
            key = (mechanism, src_id, dst_id)
            kept_at = direct_at.get(key)
            if kept_at is not None:
                _fold_onto(edges, kept_at, stated_predicate,
                           stated_qualifier=qualifier,
                           effective_predicate=label)
                continue
            direct_at[key] = len(edges)
            edges.append(RelationEdge(
                src_id=src_id, dst_id=dst_id, predicate=mechanism,
                write_path=RELATION_DIRECT, declared_by=None,
                stated_predicate=stated_predicate, mechanism=mechanism,
                label=label, src_name=src, dst_name=dst,
                orientation=orientation, qualifier=qualifier,
                meaning=_relation_meaning(predicate, semantics),
                # The meaning's RULED direction, not the writer's IMPL default
                # and not a blanket one-way (see ``_direction_for``): the pack
                # row's declared MEANING first, then the verb, and the record's
                # ``semantics`` gloss only where nothing declares one.
                direction=_direction_for(
                    label, predicate, semantics,
                    _declared_meaning_for(predicate, registry),
                    _declared_direction_for(predicate, registry))))
            continue
        # ── 3. NOTHING this leg can write — and the reason must be the real one
        #
        # ⛔ `relation_write_paths` answers for the UNION of three structural
        # writers (`STRUCTURAL_WRITE_PREDICATES` = `create_edge` +
        # `create_about_edge` + `ingest`), while this leg reaches exactly ONE of
        # them (`create_edge`, whose own set is `_VALID_EDGE_PREDICATES`). The
        # two sets differ by exactly `aboutPoint` and `extractedFrom`, so those
        # two arrived here with ``paths = ('structural',)`` and were told they
        # bind "only the operator path (('structural',))" — a sentence that
        # contradicts its own parenthetical, and one that would send a lane off
        # to build a writer the graph already has
        # (`docs/evidence/7949-capstone/RECONCILE-A1-A2-A5.md` records that
        # cost). Each state gets the sentence that is true of it (#11548 review
        # F1).
        if RELATION_STRUCTURAL in paths:
            reason = (
                f"`{predicate}` binds the STRUCTURAL path {paths} through a "
                f"writer this leg does not call: `relation_write_paths` "
                f"answers for the UNION of `create_edge`, `create_about_edge` "
                f"and `ingest`, and the linking verb this leg uses reaches "
                f"`create_edge` alone, whose own predicate set refuses "
                f"`{predicate}` — so the edge is not written here and no "
                f"second writer is minted for it")
        else:
            reason = (
                f"`{predicate}` binds only the operator path "
                f"({paths}) and declares no mechanism this leg can write "
                f"without an operator — the endpoints are Objects, so no "
                f"operator is licensed (ONTOLOGY §3.9)")
        _drop_once(drops, seen_drops, src=src, dst=dst, predicate=predicate,
                   semantics=semantics, reason=reason)
    edges, drops = _single_valued_violations(edges, drops, entity_index)
    return edges, drops


def apply_relation_edges(
    sdk,
    relations,
    entity_index: dict,
    registry=None,
    *,
    event_index: dict | None = None,
    declared=None,
    warn=None,
    filter_undeclared_kinds: bool = False,
) -> dict:
    """Write the planned edges through the ONE linking verb.

    Returns ``{"edges": [...], "drops": [...], "written": n, "dropped": n,
    "collapsed": [...], "folded": n, "write_paths": {...}, "reoriented": n}``
    — the counts ride the capture receipt, the lists are the per-relation record.
    ``reoriented`` is ADDITIVE and sits outside the reconciliation: an edge whose
    ends were swapped to match the packs' declared orientation (#14304) is a
    WRITE and is already counted in ``written``. Every drop AND
    every fold is reported through ``warn`` (the caller's warnings channel), so
    a stated relation that produced no edge of its own is never silent — and
    ``written + dropped + folded`` reconciles with the stated population
    (``folded`` counts MEANINGS, so one edge that absorbed two verbs counts 2).
    ⚠️ TWO EXCEPTIONS, stated rather than left to be found: (a) two statements
    that become the SAME edge after the ORIENTATION leg ran (“A owns B” and
    “B --ownedBy--> A”, #14304) are one edge and are deduped — silently, and
    for the orientation pair only the FIRST spelling's correction reaches
    ``orientation``/``warnings``/``reoriented``; the module header's two
    order-dependence bullets are the full disclosure; and (b) two containment
    spellings over one pair (``contains`` / ``hasPart`` / ``partOfSprint``)
    re-predicated onto the declared spelling are one fact and also dedupe
    silently with ``folded=0``. Two statements can therefore yield
    ``written=1, dropped=0, folded=0`` with one of them unaccounted, and that is
    intended, not a lost meaning.
    That holds on the REFUSAL arm too: a refused edge that had absorbed a
    meaning yields one drop row per lost MEANING, so a refused fold is counted
    as the loss it is rather than reported as ``written=0, dropped=1`` for a
    two-statement population (#11548 round 3, P2).

    ``direction`` rides the DIRECT arm only, from ``SEMANTICS_DIRECTIONS``; the
    structural arm's writer has no slot for it (`link_entities` refuses it
    there, #4282), so those edges carry none and the row records ``None``.

    ⛔ A writer failure on ONE edge never aborts the rest: `#11237`'s channel is
    fail-open exactly as its producer is (`_assemble_relations` keeps what it
    validated and counts what it lost), so a single refusal is named and the
    next relation is still attempted.
    """
    plan, drops = plan_relation_edges(
        relations, entity_index, registry, event_index=event_index, declared=declared)
    written: list[dict] = []
    collapsed: list[dict] = []

    # #17068: in DOCUMENT capture an undeclared kind pair is refused by the
    # write door anyway; stop it just before the writer so extraction refusal
    # counts measure nothing the pack model already forbids. The underlying
    # statement Point still holds the assertion (making a product is not
    # ownership, so never translate). Opt-in so non-document callers keep their
    # existing plan/writer refusal semantics.
    _kind_by_id: dict[str, str] = {}
    _bound_ns = None
    if filter_undeclared_kinds:
        for _holders in (entity_index or {}).values():
            for _holder in _holders or ():
                if (isinstance(_holder, (list, tuple)) and len(_holder) >= 2
                        and _holder[0] and _holder[1]):
                    _kind_by_id[str(_holder[0])] = str(_holder[1])
        try:
            _proj = sdk._get_proj() if hasattr(sdk, "_get_proj") else None
            _ns_fn = getattr(_proj, "get_installed_pack_namespaces", None)
            if callable(_ns_fn):
                _bound_ns = _ns_fn()
        except Exception:  # noqa: BLE001, RUF100 — a guard read must not raise
            _bound_ns = None

    def _refused(edge: RelationEdge, why: str) -> None:
        """Name a refused edge, and every meaning it was carrying.

        ONE shape for BOTH refusal channels: the writer raising AND the writer
        answering that it created nothing. ``link_entities`` returns *whatever
        the chosen writer returns* (`sdk.py:17957-17964`), and the two arms
        disagree about how they report failure — the STRUCTURAL arm reaches
        ``TortoiseSDK.create_edge``, which wraps the projection's bool in an
        envelope (``{"created": False}``, `sdk.py:49406-49412`), while
        ``create_direct_edge`` RAISES and reports a dedup hit as
        ``{"created": False, "deduped": True}`` on an edge that exists. Reading
        only the exception made the leg exception-shaped on one arm and
        return-value-shaped on the other, so a structural refusal was counted as
        a WRITE: a receipt claiming an edge the graph does not hold, with no
        drop row and no warning (#11548 review, ISSUE 1). One function, so the
        two channels cannot drift apart again.
        """
        drops.append(RelationDrop(
            edge.src_name, edge.dst_name, edge.stated_predicate,
            f"the writer refused {edge.predicate!r} ({why}) — the relation "
            f"stays uncommitted"))
        _folded_meaning_drops(drops, edge, why)

    for edge in plan:
        op_created = False
        try:
            if (edge.qualifier is not None
                    and edge.predicate not in RELATION_QUALIFIER_REQUIRED):
                raise ValueError(
                    f"{edge.predicate!r} carries a qualifier no rule declares "
                    f"({', '.join(sorted(RELATION_QUALIFIER_REQUIRED))}) — "
                    f"refusing rather than guessing which field it qualifies")
            if _kind_by_id:
                _kind_predicate = (
                    edge.predicate
                    if edge.write_path == RELATION_STRUCTURAL
                    else (edge.label or edge.stated_predicate or edge.predicate)
                )
                # `tests` is a structural predicate whose verdict depends on
                # the endpoint labels/operator flags the create_edge door
                # carries; leave it to that door rather than checking a
                # stripped predicate here (#18036 review).
                if _kind_predicate == "tests":
                    _kind_predicate = ""
                try:
                    from .kind_pair_binding import kind_pair_verdict as _kind_pair_verdict
                    from .kind_pair_binding import (
                        resolve_kind_pair_severity as _kind_pair_severity,
                    )

                    _from_kind = _kind_by_id.get(str(edge.src_id))
                    _to_kind = _kind_by_id.get(str(edge.dst_id))
                    _filter_dir = edge.direction
                    if edge.write_path == RELATION_OPERATOR:
                        try:
                            from .sdk import TortoiseSDK

                            eff_sem = edge.semantics or edge.meaning
                            eff_dir = edge.direction or "->"
                            _sem_dir = (
                                TortoiseSDK._direction_from_semantics(eff_sem)
                                if eff_sem else None
                            )
                            _use_sem_dir = (
                                edge.direction_basis == "semantics"
                                or (
                                    edge.direction_basis is None
                                    and _sem_dir is not None
                                    and _sem_dir == eff_dir
                                )
                            )
                            _filter_dir = (
                                None
                                if _use_sem_dir
                                or (edge.direction_basis == "default" and eff_dir == "->")
                                else eff_dir
                            )
                        except Exception:  # noqa: BLE001, RUF100
                            _filter_dir = edge.direction
                    elif edge.write_path == RELATION_STRUCTURAL:
                        _filter_dir = None
                    _verdict = (
                        _kind_pair_verdict(
                            predicate=_kind_predicate,
                            from_kind=_from_kind,
                            to_kind=_to_kind,
                            direction=_filter_dir,
                            bound_ns=_bound_ns,
                            registry=registry,
                            surface="relation_write",
                        )
                        if (_from_kind and _to_kind) else None
                    )
                    _severity_predicate = (
                        (_verdict.predicate if _verdict is not None else "")
                        or _kind_predicate
                    )
                    _severity = (
                        _kind_pair_severity(
                            _severity_predicate,
                            bound_ns=_bound_ns,
                            registry=registry,
                        )
                        if _severity_predicate else "block"
                    )
                except Exception:  # noqa: BLE001, RUF100 — a guard read must not raise
                    _verdict = None
                    _severity = "block"
                if (_verdict is not None and _verdict.verdict == "mismatch"
                        and _severity == "block"):
                    _why = (
                        f"undeclared kind pair {_from_kind} -> {_to_kind} "
                        f"for {_kind_predicate!r}: {_verdict.message}"
                    )
                    drops.append(RelationDrop(
                        edge.src_name, edge.dst_name, edge.stated_predicate, _why))
                    _folded_meaning_drops(drops, edge, _why)
                    continue
            if edge.write_path == RELATION_OPERATOR:
                from .sdk import TortoiseSDK

                eff_sem = edge.semantics or edge.meaning
                eff_dir = edge.direction or "->"
                _sem_dir = TortoiseSDK._direction_from_semantics(eff_sem) if eff_sem else None
                _use_semantics_dir = (
                    edge.direction_basis == "semantics"
                    or (
                        edge.direction_basis is None
                        and _sem_dir is not None
                        and _sem_dir == eff_dir
                    )
                )
                _op_dir_arg = (
                    None
                    if _use_semantics_dir or (edge.direction_basis == "default" and eff_dir == "->")
                    else eff_dir
                )
                existing_op_id = (
                    sdk._find_live_binary_operator(
                        edge.predicate,
                        edge.src_id,
                        edge.dst_id,
                        label=edge.label,
                        direction=_op_dir_arg,
                        semantics=eff_sem,
                    )
                    if hasattr(sdk, "_find_live_binary_operator")
                    else None
                )
                if existing_op_id:
                    result = {"id": existing_op_id, "created": False, "deduped": True}
                    op_created = False
                else:
                    result = sdk._create_operator(
                        edge.predicate, edge.src_id, [edge.dst_id],
                        label=edge.label,
                        direction=_op_dir_arg,
                        semantics=eff_sem)
                    op_created = bool(isinstance(result, dict) and result.get("id"))
            elif edge.write_path == RELATION_DIRECT:
                # ``direction`` is passed ONLY on this arm: ``link_entities``
                # refuses a parameter the reached writer does not honour, and
                # ``create_edge`` (structural) records no direction at all.
                # The RETURN is read: ``False`` is a refusal, not a write.
                result = sdk.link_entities(edge.predicate, edge.src_id,
                                           edge.dst_id,
                                           label=edge.label,
                                           direction=edge.direction)
            elif edge.qualifier is not None:
                # ── #14936 review P1-C: THE QUALIFIED STRUCTURAL ARM ──────────
                # A predicate in `RELATION_QUALIFIER_REQUIRED` (`access`) may not
                # be written BARE — `link_entities` refuses it, because the
                # qualifier has no home on that verb and an unqualified `access`
                # is `uses` under another name (ONTOLOGY §8). This leg is the
                # ONE channel that HAS the qualifier, already validated by
                # `plan_relation_edges`; it reaches the private mint
                # (`TortoiseSDK._create_edge` → `projection.create_edge`), the
                # same writer the public verb would have called, so the edge is
                # the same edge. Bypassing the public verb is deliberate and is
                # the only way to write the fact at all without an SDK surface
                # change (a `qualifier=` parameter on `link_entities`).
                #
                # ⛔ The guard above the arm dispatch (and reachable via
                # meaning-divergent or re-predicated qualifiers such as
                # `epic access(read) issue -> hasPart`, #15737 review P2-5)
                # refuses rather than dropping the qualifier on ANY write path.
                result = sdk._create_edge(edge.predicate, edge.src_id,
                                          edge.dst_id)
            else:
                result = sdk.link_entities(edge.predicate, edge.src_id,
                                           edge.dst_id)
        except Exception as exc:  # noqa: BLE001, RUF100 — fail-open per relation
            # ⛔ ``RelationDrop`` is ``(src, dst, predicate, reason)`` — the two
            # NAMES, then the verb. This arm used to pass the stated verb as
            # ``src`` and an empty ``dst``, so a refused pair lost both of its
            # endpoints and every drop row in a receipt no longer had one
            # shape (#11548 review, P2).
            _refused(edge, f"{type(exc).__name__}: {exc}")
            continue
        # ⛔ Read the refusal channel PER ARM — the two arms do NOT answer in
        # the same shape, and reading one shape on both is how a structural
        # refusal was counted as a WRITE (#11548 review, P1/E2's false PASS).
        #
        # STRUCTURAL: ``link_entities`` dispatches to
        # :meth:`TortoiseSDK.create_edge` on this arm, and that door does NOT
        # return the projection's bare ``bool`` — it WRAPS it
        # (``sdk.py:49406-49412``): ``{"edge": …, "created": created,
        # "nudges": […]}``. So ``is False`` was DEAD here, and a write the
        # projection declined (it resolved no endpoint) was appended to
        # ``written`` with no drop row and no warning.
        #
        # DIRECT: ``create_direct_edge`` answers ``{"created": …, "deduped":
        # not created}`` (``sdk.py:29278-29279``), and a MERGE dedup hit is
        # ``created: False`` on an edge the graph DOES hold — so ``created is
        # False`` must NOT be read on this arm, or every idempotent re-capture
        # would be reported as a refusal.
        if edge.write_path == RELATION_OPERATOR:
            refused = result is False or (
                not isinstance(result, dict) or not result.get("id"))
        else:
            refused = result is False or (
                edge.write_path != RELATION_DIRECT
                and isinstance(result, dict)
                and result.get("created") is False)
        if refused:
            _refused(edge, "the writer answered that it created NOTHING for "
                           "this edge, so the relation stays uncommitted")
            continue
        if edge.folded:
            # ⛔ Recorded ONLY for an edge that actually LANDED. Building this
            # from the PLAN reported "the meaning was folded onto 'causes'" for
            # an edge the writer had just refused — a lost meaning described as
            # safely absorbed, and one short on the loss count (#11548 review
            # round 2, BLOCKER).
            kept_meaning = edge.stated_predicate or edge.label or edge.predicate
            written_detail = (f" (written as {edge.label!r})"
                              if edge.label and edge.label != kept_meaning else "")
            collapsed.append({
                "src": edge.src_name,
                "dst": edge.dst_name,
                "predicate": edge.predicate,
                "kept": kept_meaning,
                "folded": list(edge.folded),
                "reason": (
                    f"{', '.join(repr(v) for v in edge.folded)} bound the same "
                    f"mechanism {edge.predicate!r} between this pair, and "
                    f"create_direct_edge is one edge per (src, tgt, type) — the "
                    f"meaning was folded onto "
                    f"{kept_meaning!r}{written_detail} (#11237; ONTOLOGY "
                    f"§3.9 gives an Object→Object pair no carrying operator to "
                    f"hold a second one)"),
            })
        written_row = {
            "src_id": edge.src_id,
            "dst_id": edge.dst_id,
            "predicate": edge.predicate,
            "write_path": edge.write_path,
            "stated_predicate": edge.stated_predicate,
            "declared_by": edge.declared_by,
            "mechanism": edge.mechanism,
            "label": edge.label,
            # What the graph should hold for this edge — carried on the receipt
            # so a reader can tell a one-way stated claim from the writer's
            # IMPL default without re-deriving it (#11548 review, P2).
            "direction": edge.direction,
            # The DECLARED-orientation correction (#14304): ``None`` when the
            # statement's own order matched the packs' declaration, else the AX
            # block naming what was STATED and what is WRITTEN. ``src_id``/
            # ``dst_id`` above are the written pair, so a reviewer can verify the
            # redirect from this row alone.
            "orientation": edge.orientation,
            "folded": list(edge.folded),
            # #15642 — `access`'s qualifier, VALIDATED. It rides the receipt (and
            # the plan) rather than the graph edge, because the structural mint
            # takes no property parameter; this row is therefore the read side of
            # the round trip the qualifier has today.
            "qualifier": edge.qualifier,
        }
        if edge.write_path == RELATION_OPERATOR and isinstance(result, dict):
            written_row["operator_id"] = result.get("id")
            written_row["created"] = op_created
        written.append(written_row)
    by_path: dict[str, int] = {}
    for row in written:
        by_path[row["write_path"]] = by_path.get(row["write_path"], 0) + 1
    if warn is not None:
        for drop in drops:
            warn(
                f"narrative relation not written (#11237): "
                f"{drop.predicate} {drop.src!r} → {drop.dst!r} — {drop.reason}")
        for fold in collapsed:
            warn(
                f"narrative relation folded (#11237): "
                f"{fold['folded']} {fold['src']!r} → {fold['dst']!r} — "
                f"{fold['reason']}")
        # ⛔ A REDIRECT IS DECLARED, NOT SILENT (#14304, `docs/ax/ax-principles.md`
        # Rule 1). The edge was written with the ends the packs' declaration puts
        # them in, which is not the order the caller stated — a change to what
        # the graph now holds, so the caller is told, on the channel that already
        # carries every other non-obvious outcome of this leg, and the AX block
        # itself says why and what IS declared.
        for row in written:
            orientation = row.get("orientation")
            if not orientation:
                continue
            warn(
                f"narrative relation RE-ORIENTED (#14304): "
                f"{orientation.get('predicate')} "
                f"{orientation.get('stated', {}).get('from')!r} → "
                f"{orientation.get('stated', {}).get('to')!r} — "
                f"{orientation.get('message', '')}")
    return {
        "edges": written,
        "drops": [dataclasses.asdict(d) for d in drops],
        "collapsed": collapsed,
        "written": len(written),
        "dropped": len(drops),
        # MEANINGS folded, not edges carrying a fold: one edge can absorb two
        # verbs, so counting edges made `written + dropped + folded` understate
        # the stated population (#11548 review round 2, nit).
        "folded": sum(len(row["folded"]) for row in collapsed),
        "write_paths": by_path,
        # Edges whose ends were SWAPPED to match the packs' declared orientation
        # (#14304). Additive: it is not part of the `written + dropped + folded`
        # reconciliation — a re-oriented edge is a WRITE and is counted there
        # once — so a reader counting population must ignore this row.
        "reoriented": sum(1 for row in written if row.get("orientation")),
    }
