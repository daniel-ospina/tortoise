"""Domain integrity validators — import-time registrations (issue #405).

This module is the single registration point for production domain
validators (scoping bullet 1): it is imported by the CLI (__main__.py), the
MCP server (mcp_server.py → sdk.validate_domain) and the SDK path
(sdk.check_structure delegation) so every process sees the same registry —
a missing import would make ``tortoise validate`` report a false-clean.

Registered surfaces:
  - ``graph`` (on-demand): ``validate_chain_integrity`` for `product-strategy` — a
    mechanism-complete, batched migration of the legacy ``sdk.check_structure``
    (all 5 rule types: orphan_use_case, dangling_use_case_ref,
    dangling_jtbd_ref, dangling_workflow_ref, orphaned_draft). Runs from
    ``tortoise validate --domain`` and the MCP tool. Never runs at commit
    (the commit path has no graph state by construction).
  - ``graph`` (on-demand): ``validate_portfolio_shape`` for `portfolio` (#9663) —
    rules ``undeclared_object_status`` and ``orphaned_valuation_mark``, derived
    from the overlay pack's own declarations. Without a rule, a domain's
    ``validate`` verdict is ``([], [])`` — a green light over nothing — which is
    why this list exists.
  - ``payload_local`` (commit path): **no domain registers one at this head.**
    `product-strategy` lost the only one it carried in #15147 S11
    (``validate_payload_intra_chain``, the deterministic intra-payload leapfrog
    check), and no other domain ever registered one — measured at that head,
    the only registered validators are the two ``SURFACE_GRAPH`` rules below.
    So ``validate_domain_rules``, ``_infer_payload_domain`` and
    ``domain_block_warnings`` are inert everywhere until a domain registers a
    rule; the dispatcher still exists and still runs, which is why the surface
    needs a pin (``test_no_payload_local_validator_is_registered``) rather than
    a reader's assumption that something is watching. The retired rule read
    ``payload.points[].pointKind`` against the `productDelivery` chain — and
    that population no longer exists: the chain's kinds
    (`jobToBeDone`/`useCase`/`userJourney`/`feature`/`requirement`/…)
    are all OBJECT kinds, and a `CommitPayload`'s `Entity` carries no id, so
    an operator in the same payload cannot reference one and no intra-payload
    chain edge over entities is expressible. The rule was RETIRED rather than
    left registered: a registered validator whose population cannot exist
    returns ``[]`` for ever while looking like a guard — the no-op-gate class.
    Chain integrity is enforced where the chain now lives, by
    ``validate_chain_integrity`` (graph surface), which reads both labels.

Draft semantics (#405 guardrails): chain rules run on LIVE points only
(status NULL = live, mirroring the EP ``_live_only`` convention) — orphaned
drafts are the ``orphaned_draft`` rule's job (a draft with zero edges is
already flagged there; draft points with edges are in-progress work, not
chain violations).
"""
from __future__ import annotations

import logging
from typing import Any  # noqa: F401

from .domain_loader import (
    SURFACE_GRAPH,
    domain_chain_spec,
    domain_validator,
    domain_validators,
    known_domains,
)

logger = logging.getLogger(__name__)

# Product-strategy chain steps (manifest productDelivery, JTBD step-0 — the
# decision 2026-08-15). Read live from the manifest at call time; this
# constant is the fallback when the pack registry is unavailable.
_PRODUCT_DELIVERY_CHAIN = "productDelivery"


# ── kind helpers ──────────────────────────────────────────────────────────

def _expand(kind: str) -> list[str]:
    """Read-filter kind expansion (descendants + equivalents) for Cypher IN
    clauses — mirrors sdk._read_filter_kinds via the same cached registry.

    ⛔ NOT ``expand_kind``: that is the MEMBERSHIP set and it carries a child's
    ANCESTORS, so a vocabulary built from it would accept a broader kind than
    the rule names (#11679).

    ⚠️ That means this is NOT identical to the legacy ``check_structure``
    reference in ``tests/test_domain_validators.py``, which resolves through
    ``expand_kind``. Measured, the two agree for the rule kinds with no
    ancestors (``useCase``/``jobToBeDone``/``userJourney``) and DIVERGE for the
    two that have one: ``workflow`` gains ``Object`` under the legacy set, and
    ``requirement`` gains ``Object`` and ``WorkItem``. Those are exactly the
    over-wide matches #11679 removes, so the divergence is the fix, not a
    regression — but a lane auditing #405 behaviour-equivalence must not read
    the two as identical. Falls back to [kind] when packs are unavailable
    (ponytail)."""
    try:
        from .sdk import _get_kind_expander
        return _get_kind_expander().read_filter_kinds(kind)
    except Exception:
        return [kind]


def _live_clause(var: str) -> str:
    """Status-NULL-is-live filter (mirrors EP _live_only)."""
    return f"({var}.status IS NULL OR {var}.status <> 'draft')"


def _dangling_workflow_ref_query() -> str:
    """Cypher for rule 4 (`dangling_workflow_ref`), kept in one place so the
    anchoring property is testable (#7848).

    ⛔ `wf_id` MUST stay INSIDE each workflow node pattern. FalkorDB cannot
    anchor a bare `MATCH (w) WHERE w.wf_id = …`: that leg degrades to
    ``|req| × |V|``, and on a ~3 000-node graph it exceeds the default 1000 ms
    ``GRAPH.CONFIG TIMEOUT``. ``run_domain_graph_validators`` swallows the
    exception, so the timeout surfaces as a FALSE CLEAN — 300 genuine dangling
    requirements reported as none (measured on PR #8173). Point and Object are
    separate legs precisely so each one stays anchored; a workflow is a core
    Object kind, and the legacy `dev:requirement` spelling is a stored Point.
    """
    return (
        "MATCH (req) WHERE (req:Point OR req:Object) "
        "AND (req.pointKind IN $req_kinds OR req.objectKind IN $req_kinds) "
        f"AND {_live_clause('req')} "
        "AND req.enabled_workflow IS NOT NULL AND req.enabled_workflow <> '' "
        "AND req.enabled_workflow <> 'ALL' "
        "OPTIONAL MATCH (wp:Point {wf_id: req.enabled_workflow}) "
        "WHERE wp.pointKind IN $wf_kinds "
        "OPTIONAL MATCH (wo:Object {wf_id: req.enabled_workflow}) "
        "WHERE wo.objectKind IN $wf_kinds "
        "WITH req, wp, wo WHERE wp IS NULL AND wo IS NULL "
        "RETURN req.id, req.enabled_workflow"
    )


# ── declared chain links (read from the shipped manifest, never hardcoded) ─

def _chain_steps(domain: str = "product-strategy",
                 chain_id: str = _PRODUCT_DELIVERY_CHAIN) -> list[str]:
    """The ``productDelivery`` chain steps as the loaded manifest declares them.

    Falls back to the canonical list only when the pack registry is unavailable
    (the same degradation :func:`_expand` accepts). The rules keep the canonical
    step names; this list tells the validator which step spellings the shipped
    manifest actually declares for relation lookup (a manifest rename would
    also need the rule's canonical name updated).
    """
    try:
        spec = domain_chain_spec(domain).get(chain_id) or {}
        steps = [str(s).strip() for s in (spec.get("steps") or []) if str(s).strip()]
        if steps:
            return steps
    except Exception:
        pass
    return ["jobToBeDone", "useCase", "feature", "userJourney", "workflow",
            "requirement", "component"]


def _local_kind(kind: object) -> str:
    """Bare local kind name for comparison across ``ns:kind`` / ``core:kind``."""
    text = str(kind or "").strip()
    return text.rsplit(":", 1)[-1] if ":" in text else text


def _step_expansion(step: str) -> list[str]:
    """Read-filter expansion for one chain step, resolved through the manifest.

    The canonical rule step name is matched case-insensitively against the
    ``productDelivery`` steps the shipped pack declares, normalising case and
    namespace spelling only (this does not rename-follow a genuinely different
    manifest step name; fallback: the canonical name).
    """
    resolved = step
    for declared in _chain_steps():
        if _local_kind(declared).casefold() == step.casefold():
            resolved = _local_kind(declared)
            break
    return _expand(resolved)


def _declared_chain_relations(
    step_a: str, step_b: str, *,
    domain: str = "product-strategy",
    chain_id: str = _PRODUCT_DELIVERY_CHAIN,
) -> list[dict]:
    """Pack-declared relations whose endpoints are the two chain steps.

    ``productDelivery``'s checks must follow the predicates the shipped pack
    actually declares rather than a private list of legacy mechanisms. The pair
    is matched on the DECLARED fields only (``fromKind``/``toKind`` local kind
    names, either orientation), so the rule cannot invent a link the manifest
    does not declare. An empty list means the manifest declares no relation for
    that step pair yet (the gap tracked by #16667); the rule then falls back to
    the canonical ontology predicate (``hasPart``) / the legacy stored shape.
    """
    try:
        from .domain_loader import _get_registry
        reg = _get_registry()
        pack = reg.get_pack(domain) if reg is not None else None
    except Exception:
        return []
    if pack is None:
        return []
    steps = {_local_kind(s).casefold() for s in _chain_steps(domain, chain_id)}
    want = {_local_kind(step_a).casefold(), _local_kind(step_b).casefold()}
    if not want <= steps:
        return []
    out: list[dict] = []
    for rel in (pack.relations or []):
        if not isinstance(rel, dict):
            continue
        fk = _local_kind(rel.get("fromKind")).casefold()
        tk = _local_kind(rel.get("toKind")).casefold()
        if not fk or not tk or fk not in steps or tk not in steps:
            continue
        if {fk, tk} == want:
            out.append(rel)
    return out


def _split_chain_relations(
    relations: list[dict], source_step: str, target_step: str,
) -> tuple[list[dict], list[dict]]:
    """Split declared relations by orientation relative to the rule's pair.

    ``(forward, reverse)``: forward declarations run source→target, reverse run
    target→source (e.g. canonical ``hasPart`` is whole→part, so a parent target
    → child source is reverse). An undecidable orientation is returned in both
    lists rather than silently choosing one.
    """
    source = _local_kind(source_step).casefold()
    target = _local_kind(target_step).casefold()
    forward: list[dict] = []
    reverse: list[dict] = []
    for rel in relations:
        if not isinstance(rel, dict):
            continue
        fk = _local_kind(rel.get("fromKind")).casefold()
        tk = _local_kind(rel.get("toKind")).casefold()
        if fk == source and tk == target:
            forward.append(rel)
        elif fk == target and tk == source:
            reverse.append(rel)
        else:
            forward.append(rel)
            reverse.append(rel)
    return forward, reverse


def _chain_link_predicates(relations: list[dict], *,
                           extra: tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    """``(predicates, semantics)`` a declared chain-link pair binds.

    A rule matches a graph link when its edge type (direct edge) or its
    operator label/semantics agrees with the DECLARED relation. ``extra`` names
    canonical ontology predicates to keep accepting when no pack relation has
    been declared for the pair yet (e.g. ``hasPart`` for composition).
    """
    preds = {str(r.get("predicate")).strip() for r in relations
             if isinstance(r, dict) and str(r.get("predicate") or "").strip()}
    sems = {str(r.get("semantics")).strip() for r in relations
            if isinstance(r, dict) and str(r.get("semantics") or "").strip()}
    if not relations:
        # EXTRA is a fallback for the undeclared case only; a declared relation
        # is authoritative about which predicate it binds.
        for token in extra:
            if token:
                preds.add(token)
                sems.add(token)
    return sorted(preds), sorted(sems)


def _linked_chain_ids(graph, source_kinds: list[str], target_kinds: list[str],
                      preds: list[str], sems: list[str],
                      reverse_preds: list[str] | None = None,
                      reverse_sems: list[str] | None = None) -> set[str]:
    """Ids of live ``source`` nodes DIRECTEDLY linked to a ``target`` kind.

    ``preds``/``sems`` describe links running source→target; the optional
    ``reverse_preds``/``reverse_sems`` run target→source (canonical ``hasPart``
    is whole→part, so a parent target → child source is a reverse link). A bare
    inverted edge/operator therefore does NOT satisfy the rule.

    Reads BOTH the structural/direct edge lane (``type(r) IN preds``) and the
    operator lane (``op.label IN preds OR op.label IN sems OR op.semantics IN
    sems``), because a pack relation with ``mechanism: IMPL`` is persisted as an
    operator bridge (:9750) while a predicate in ``_VALID_EDGE_PREDICATES`` may
    land as a bare edge. The operator's INPUT slot index carries orientation:
    ``idx 0`` is the operator's source, ``idx > 0`` its targets. The
    label/semantics pair covers both spellings a writer stores: the Layer-3
    label and the Layer-2 meaning persisted on the operator node (#16665).
    Every label/kind filter reads both ``:Point`` and ``:Object`` (#15147 S11).
    """
    linked: set[str] = set()
    reverse_preds = list(reverse_preds or [])
    reverse_sems = list(reverse_sems or [])

    def _direct(forward: bool, tokens: list[str], token_sems: list[str]) -> None:
        if not tokens and not token_sems:
            return
        pattern = "(s)-[r]->(t)" if forward else "(t)-[r]->(s)"
        rows = graph.g.query(
            f"MATCH {pattern} WHERE (s:Point OR s:Object) "
            "AND (s.pointKind IN $sk OR s.objectKind IN $sk) "
            f"AND {_live_clause('s')} "
            "AND (t:Point OR t:Object) "
            "AND (t.pointKind IN $tk OR t.objectKind IN $tk) "
            # A structural predicate lands as type(r); a Layer-3 verb or
            # semantics lands on an operator-less :IMPL/:NAND direct edge whose
            # meaning rides `r.label` (relation_write -> link_entities).
            "AND (type(r) IN $preds OR r.label IN $preds OR r.label IN $sems) "
            "RETURN DISTINCT s.id",
            params={"sk": source_kinds, "tk": target_kinds,
                    "preds": tokens or ["__none__"],
                    "sems": token_sems or ["__none__"]},
        ).result_set
        linked.update(str(row[0]) for row in rows if row and row[0])

    def _operator(forward: bool, op_preds: list[str], op_sems: list[str]) -> None:
        if not op_preds and not op_sems:
            return
        # The operator's SOURCE is slot 0; every target is slot > 0. Forward
        # means `s` is the source slot and `t` a target; reverse is the inverse.
        order = ("ri.idx = 0 AND ro.idx > 0" if forward
                 else "ro.idx = 0 AND ri.idx > 0")
        rows = graph.g.query(
            "MATCH (s)-[ri:INPUT]->(op:Point {is_operator:true})-[ro]-(t) "
            "WHERE (s:Point OR s:Object) "
            "AND (s.pointKind IN $sk OR s.objectKind IN $sk) "
            f"AND {_live_clause('s')} "
            "AND (t:Point OR t:Object) "
            "AND (t.pointKind IN $tk OR t.objectKind IN $tk) "
            "AND (op.label IN $preds OR op.label IN $sems "
            "OR op.semantics IN $sems) "
            f"AND (ri.idx IS NULL OR ro.idx IS NULL OR ({order})) "
            "RETURN DISTINCT s.id",
            params={"sk": source_kinds, "tk": target_kinds,
                    "preds": op_preds or ["__none__"],
                    "sems": op_sems or ["__none__"]},
        ).result_set
        linked.update(str(row[0]) for row in rows if row and row[0])

    _direct(True, preds, sems)
    _direct(False, reverse_preds, reverse_sems)
    _operator(True, preds, sems)
    _operator(False, reverse_preds, reverse_sems)
    return linked


# ── graph-surface validator: product-strategy chain integrity ─────────────

@domain_validator("product-strategy", chain_id=_PRODUCT_DELIVERY_CHAIN,
                  surface=SURFACE_GRAPH)
def validate_chain_integrity(graph) -> list[dict]:
    """Product-strategy chain-integrity rules (issue #405) — the
    mechanism-complete migration of ``sdk.check_structure``, batched.

    Rules (legacy order preserved for wrapper equivalence):
      1. orphan_use_case        — live useCase with no JTBD parent (canonical
                                  ``hasPart`` direct/operator link, or a
                                  manifest-declared link between the chain steps)
      2. dangling_use_case_ref  — userJourney.covered_use_cases → missing useCase
      3. dangling_jtbd_ref      — workflow.enables_jtbd → missing JTBD
      4. dangling_workflow_ref  — requirement.enabled_workflow → missing workflow
      5. orphaned_draft         — draft point with zero edges (#131)

    ⛔ DECLARED-MANIFEST ALIGNMENT (#16665). The chain steps are read from the
    shipped pack's ``productDelivery`` declaration, and each rule's link
    mechanism comes from the pack's own ``relations[]`` for that step pair
    (:func:`_declared_chain_relations` / :func:`_chain_link_predicates`). Where
    the manifest declares a relation for a pair the rule checks graph links of
    that declared predicate/semantics (direct edge or operator bridge); where
    it declares none yet (the missing spine links tracked by #16667), the
    canonical ontology predicate (``hasPart``) and the legacy string-property
    shape are kept so stored pre-declaration data is still covered. This
    validator invents no relation the manifest does not declare.

    Output shape (enriched, actionable — guardrails): {rule, kind, ref,
    message, fix}. ``sdk.check_structure`` maps this to the legacy
    {type, id, message} contract via :func:`to_legacy_shape`.

    ⛔ EVERY RULE READS BOTH LABELS, BOTH KIND PROPERTIES (#15147 S11). Since
    the pack amendment promoted `jobToBeDone`/`useCase`/`userJourney`/
    `valueProposition` to OBJECT kinds, the whole `productDelivery` chain is
    object-shaped, and a Point-only leg (`MATCH (n:Point) WHERE n.pointKind IN
    …`) would keep reporting clean over exactly the nodes the rule exists for
    — the silent-death `#7848` pinned for `requirement`, now applying to every
    step. The same clause still matches a stored Point carrying the old
    `pointKind`, so pre-promotion data is not dropped from the verdict.

    Performance: one batched Cypher per rule (single OPTIONAL MATCH / UNWIND)
    — fixes the legacy N+1 (one query per useCase/userJourney/workflow).
    Reference lookups stay PATTERN-ANCHORED per label (`_dangling_workflow_ref_query`
    documents the measured timeout that a bare `WHERE x.id = …` produces).
    """
    violations: list[dict] = []
    uc_kind = _step_expansion("useCase")
    jtbd_kind = _step_expansion("jobToBeDone")
    uj_kind = _step_expansion("userJourney")
    wf_kind = _step_expansion("workflow")
    req_kind = _step_expansion("requirement")

    # 1. orphan_use_case — batched: per useCase, count composedOf parents that
    # also reach a JTBD hasPart child. Live nodes only (draft orphans are the
    # orphaned_draft rule's job).
    #
    # ⛔ BOTH LABELS, BOTH KIND PROPERTIES (#15147 S11). `useCase`,
    # `jobToBeDone`, `userJourney` and `valueProposition` are OBJECT kinds since
    # the pack amendment, so a `MATCH (uc:Point) WHERE uc.pointKind IN …` leg
    # would go SILENTLY DEAD for the kinds the rule exists for — the failure
    # #7848 already pinned for `requirement` (rule 4), now applied to every
    # chain step. Stored Points carrying the old `pointKind` (pre-promotion
    # data) stay covered by the same clause, so nothing already in a graph is
    # dropped from the verdict.
    rows = graph.g.query(
        "MATCH (uc) WHERE (uc:Point OR uc:Object) "
        "AND (uc.pointKind IN $uc_kinds OR uc.objectKind IN $uc_kinds) "
        f"AND {_live_clause('uc')} "
        "OPTIONAL MATCH (uc)<-[:hasPart]-(op:Point {is_operator:true, "
        "op_type:'composedOf'})-[:hasPart]->(jtbd) "
        "WHERE (jtbd:Point OR jtbd:Object) "
        "AND (jtbd.pointKind IN $jtbd_kinds OR jtbd.objectKind IN $jtbd_kinds) "
        "RETURN uc.id, uc.uc_id, count(jtbd) AS parented",
        params={"uc_kinds": uc_kind, "jtbd_kinds": jtbd_kind},
    ).result_set
    # The canonical §3.7 ``hasPart`` direct/operator link, plus any relation the
    # shipped manifest declares between the JTBD and useCase chain steps.
    jtbd_uc_rels = _declared_chain_relations("useCase", "jobToBeDone")
    if jtbd_uc_rels:
        fwd_rels, rev_rels = _split_chain_relations(
            jtbd_uc_rels, "useCase", "jobToBeDone")
        jtbd_preds, jtbd_sems = _chain_link_predicates(fwd_rels)
        rev_preds, rev_sems = _chain_link_predicates(rev_rels)
    else:
        jtbd_preds, jtbd_sems = [], []
        # Canonical §3.7 hasPart is Whole/JTBD → Part/useCase (reverse of the
        # rule's source=useCase → target=JTBD direction).
        rev_preds, rev_sems = _chain_link_predicates([], extra=("hasPart",))
    linked_parents = _linked_chain_ids(
        graph, uc_kind, jtbd_kind, jtbd_preds, jtbd_sems,
        rev_preds, rev_sems)
    for uc_id, uc_ref, parented in rows:
        if not parented and str(uc_id) not in linked_parents:
            violations.append({
                "rule": "orphan_use_case",
                "kind": "useCase",
                "ref": uc_id,
                "message": f"useCase {uc_ref or uc_id} has no parent JTBD",
                "fix": "wire the useCase under a jobToBeDone: "
                       "create_operator('composedOf', jtbd_id, [uc_id]) "
                       "or a declared hasPart link",
            })

    # 2. dangling_use_case_ref — batched (split/trim/UNWIND). Both labels on
    # both ends (#15147 S11; rule 1's note explains why). The lookup stays
    # PATTERN-ANCHORED per label, as rule 4's helper documents: a bare
    # `MATCH (u) WHERE u.uc_id = …` degrades to |refs| × |V| and overruns the
    # graph timeout, which `run_domain_graph_validators` swallows into a FALSE
    # CLEAN.
    uj_uc_rels = _declared_chain_relations("userJourney", "useCase")
    rows = graph.g.query(
        "MATCH (uj) WHERE (uj:Point OR uj:Object) "
        "AND (uj.pointKind IN $uj_kinds OR uj.objectKind IN $uj_kinds) "
        f"AND {_live_clause('uj')} "
        "AND uj.covered_use_cases IS NOT NULL AND uj.covered_use_cases <> '' "
        "WITH uj, [r IN split(uj.covered_use_cases, ',') | trim(r)] AS refs "
        "UNWIND refs AS ref "
        "OPTIONAL MATCH (ucp:Point {uc_id: ref}) "
        "WHERE ucp.pointKind IN $uc_kinds "
        "OPTIONAL MATCH (uco:Object {uc_id: ref}) "
        "WHERE uco.objectKind IN $uc_kinds "
        "WITH uj, ref, ucp, uco WHERE ucp IS NULL AND uco IS NULL "
        "RETURN uj.id, ref",
        params={"uj_kinds": uj_kind, "uc_kinds": uc_kind},
    ).result_set
    flagged: set[str] = set()
    for uj_id, uc_ref in rows:
        flagged.add(str(uj_id))
        violations.append({
            "rule": "dangling_use_case_ref",
            "kind": "userJourney",
            "ref": uj_id,
            "message": f"userJourney {uj_id} refs non-existent useCase {uc_ref}",
            "fix": "create the referenced useCase (with uc_id matching) or "
                   "fix the userJourney's covered_use_cases property",
        })
    if uj_uc_rels:
        fwd_rels, rev_rels = _split_chain_relations(
            uj_uc_rels, "userJourney", "useCase")
        preds, sems = _chain_link_predicates(fwd_rels)
        rev_preds, rev_sems = _chain_link_predicates(rev_rels)
        shown = sorted(set(preds) | set(rev_preds))
        linked = _linked_chain_ids(
            graph, uj_kind, uc_kind, preds, sems, rev_preds, rev_sems)
        rows = graph.g.query(
            "MATCH (uj) WHERE (uj:Point OR uj:Object) "
            "AND (uj.pointKind IN $uj_kinds OR uj.objectKind IN $uj_kinds) "
            f"AND {_live_clause('uj')} "
            "RETURN uj.id",
            params={"uj_kinds": uj_kind},
        ).result_set
        for (uj_id,) in rows:
            if str(uj_id) not in linked and str(uj_id) not in flagged:
                violations.append({
                    "rule": "dangling_use_case_ref",
                    "kind": "userJourney",
                    "ref": uj_id,
                    "message": (
                        f"userJourney {uj_id} has no declared "
                        f"{'/'.join(shown)} link to a useCase"
                    ),
                    "fix": "wire the userJourney to a useCase with one of the "
                           f"manifest-declared predicates: {', '.join(shown)}",
                })

    # 3. dangling_jtbd_ref — batched. Both labels on both ends (#15147 S11).
    # `workflow` was ALREADY a core Object kind, so this leg's Point-only form
    # was already dead for every legal write; it is corrected here with the
    # rest of the chain rather than left as a second silent hole.
    wf_jtbd_rels = _declared_chain_relations("workflow", "jobToBeDone")
    rows = graph.g.query(
        "MATCH (wf) WHERE (wf:Point OR wf:Object) "
        "AND (wf.pointKind IN $wf_kinds OR wf.objectKind IN $wf_kinds) "
        f"AND {_live_clause('wf')} "
        "AND wf.enables_jtbd IS NOT NULL AND wf.enables_jtbd <> '' "
        "WITH wf, [r IN split(wf.enables_jtbd, ',') | trim(r)] AS refs "
        "UNWIND refs AS ref "
        "OPTIONAL MATCH (jp:Point {jtbd_id: ref}) "
        "WHERE jp.pointKind IN $jtbd_kinds "
        "OPTIONAL MATCH (jo:Object {jtbd_id: ref}) "
        "WHERE jo.objectKind IN $jtbd_kinds "
        "WITH wf, ref, jp, jo WHERE jp IS NULL AND jo IS NULL "
        "RETURN wf.id, ref",
        params={"wf_kinds": wf_kind, "jtbd_kinds": jtbd_kind},
    ).result_set
    flagged = set()
    for wf_id, jtbd_ref in rows:
        flagged.add(str(wf_id))
        violations.append({
            "rule": "dangling_jtbd_ref",
            "kind": "workflow",
            "ref": wf_id,
            "message": f"workflow {wf_id} refs non-existent JTBD {jtbd_ref}",
            "fix": "create the referenced JTBD (with jtbd_id matching) or "
                   "fix the workflow's enables_jtbd property",
        })
    if wf_jtbd_rels:
        fwd_rels, rev_rels = _split_chain_relations(
            wf_jtbd_rels, "workflow", "jobToBeDone")
        preds, sems = _chain_link_predicates(fwd_rels)
        rev_preds, rev_sems = _chain_link_predicates(rev_rels)
        shown = sorted(set(preds) | set(rev_preds))
        linked = _linked_chain_ids(
            graph, wf_kind, jtbd_kind, preds, sems, rev_preds, rev_sems)
        rows = graph.g.query(
            "MATCH (wf) WHERE (wf:Point OR wf:Object) "
            "AND (wf.pointKind IN $wf_kinds OR wf.objectKind IN $wf_kinds) "
            f"AND {_live_clause('wf')} "
            "RETURN wf.id",
            params={"wf_kinds": wf_kind},
        ).result_set
        for (wf_id,) in rows:
            if str(wf_id) not in linked and str(wf_id) not in flagged:
                violations.append({
                    "rule": "dangling_jtbd_ref",
                    "kind": "workflow",
                    "ref": wf_id,
                    "message": (
                        f"workflow {wf_id} has no declared "
                        f"{'/'.join(shown)} link to a JTBD"
                    ),
                    "fix": "wire the workflow to a jobToBeDone with one of the "
                           f"manifest-declared predicates: {', '.join(shown)}",
                })

    # 4. dangling_workflow_ref — batched; 'ALL' is a sentinel, not a ref.
    # #7848: `requirement` is an OBJECT kind (owner ruling), so the node may be
    # an Object, not a Point — match both labels and both kind properties, or
    # the rule goes silently dead for the kind it exists for. `_expand` also
    # carries the legacy `dev:requirement` point spelling as a read alias
    # (LEGACY_KIND_ALIASES), so stored Points stay covered. The workflow lookup
    # stays PATTERN-ANCHORED per label — see `_dangling_workflow_ref_query`.
    req_wf_rels = _declared_chain_relations("requirement", "workflow")
    rows = graph.g.query(
        _dangling_workflow_ref_query(),
        params={"req_kinds": req_kind, "wf_kinds": wf_kind},
    ).result_set
    flagged = set()
    for req_id, wf_ref in rows:
        flagged.add(str(req_id))
        violations.append({
            "rule": "dangling_workflow_ref",
            "kind": "requirement",
            "ref": req_id,
            "message": f"requirement {req_id} refs non-existent workflow {wf_ref}",
            "fix": "create the referenced workflow (with wf_id matching) or "
                   "fix the requirement's enabled_workflow property",
        })
    if req_wf_rels:
        fwd_rels, rev_rels = _split_chain_relations(
            req_wf_rels, "requirement", "workflow")
        preds, sems = _chain_link_predicates(fwd_rels)
        rev_preds, rev_sems = _chain_link_predicates(rev_rels)
        shown = sorted(set(preds) | set(rev_preds))
        linked = _linked_chain_ids(
            graph, req_kind, wf_kind, preds, sems, rev_preds, rev_sems)
        rows = graph.g.query(
            "MATCH (req) WHERE (req:Point OR req:Object) "
            "AND (req.pointKind IN $req_kinds OR req.objectKind IN $req_kinds) "
            f"AND {_live_clause('req')} "
            # `enabled_workflow='ALL'` is the legacy sentinel for every
            # workflow (see `_dangling_workflow_ref_query`); keep accepting it.
            "AND (req.enabled_workflow IS NULL OR req.enabled_workflow <> 'ALL') "
            "RETURN req.id",
            params={"req_kinds": req_kind},
        ).result_set
        for (req_id,) in rows:
            if str(req_id) not in linked and str(req_id) not in flagged:
                violations.append({
                    "rule": "dangling_workflow_ref",
                    "kind": "requirement",
                    "ref": req_id,
                    "message": (
                        f"requirement {req_id} has no declared "
                        f"{'/'.join(shown)} link to a workflow"
                    ),
                    "fix": "wire the requirement to a workflow with one of the "
                           f"manifest-declared predicates: {', '.join(shown)}",
                })

    # 5. orphaned_draft — drafts with zero domain edges (#131).
    for row in graph.g.query(
        "MATCH (n:Point {status:'draft'}) "
        "WHERE n.is_operator = false "
        "OPTIONAL MATCH (n)-[r]-() "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "WITH n, count(r) AS deg "
        "WHERE deg = 0 "
        "RETURN n.id, n.content, n.pointKind, n.createdAt "
        "ORDER BY n.createdAt"
    ).result_set:
        violations.append({
            "rule": "orphaned_draft",
            "kind": row[2] or "unknown",
            "ref": row[0],
            "message": (
                f"Draft point '{row[1][:80] if row[1] else ''}' "
                f"of kind '{row[2] or 'unknown'}' has no edges "
                f"(created {row[3] or 'unknown'})"
            ),
            "fix": "wire the draft point into the graph (create an operator "
                   "targeting it) or promote it via the reviewer gate "
                   "(promote_point)",
        })

    return violations


# ── payload-local validator: RETIRED for product-strategy (#15147 S11) ────
#
# `validate_payload_intra_chain` lived here: an intra-payload leapfrog check
# that read `payload.points[].pointKind` against the `productDelivery` chain and
# warned when an IMPL operator skipped a step.
#
# ⛔ IT IS GONE BECAUSE ITS POPULATION IS GONE, and leaving it registered would
# have been a no-op gate — a validator that returns `[]` for ever while the
# registry, the docstring and `domain_validators(... surface="payload_local")`
# all report it as present. When #15147 S11 promoted `jobToBeDone`, `useCase`,
# `userJourney` and `valueProposition` to OBJECT kinds (ONTOLOGY §5's queued
# pack amendment), every kind in the chain stopped being a point kind:
#
#   * a payload Point carrying one of them is now REFUSED at Layer-1 (the
#     closed pointKind vocabulary is compiled from the pack's `pointKinds`), so
#     the rule cannot see a chain point at all; and
#   * the chain cannot be walked over `payload.entities` either — `Entity`
#     carries `name` + `kind` and NO id, while `Operator.src`/`.dst` are point
#     ids, so an operator in the same payload cannot reference an entity. There
#     is no intra-payload signal left to join on; inventing one (a name-keyed
#     operator) would be a new contract, not a repair.
#
# Chain integrity is enforced where the chain now lives — on the graph, by
# `validate_chain_integrity`, which since #15147 reads BOTH labels for each
# chain kind (the `requirement`/#7848 precedent, now applied to every step).
#
# The removal is pinned by
# `tests/test_domain_validators.py::TestPayloadLocalRules::test_no_payload_local_validator_is_registered`,
# so re-adding a rule to this surface has to say what it reads.


# `_product_delivery_steps()` went with the rule it served (#15147 review P3):
# its only consumer was the retired payload rule, and the chain test reads
# `domain_chain_spec` directly — so it was a definition with no caller, which is
# a trap for the next reader who assumes it is the one declaration of the list.


# ── orchestration helpers (CLI / MCP / SDK) ───────────────────────────────

def run_domain_graph_validators(
    domain: str, graph, *, include_drift: bool = True
) -> tuple[list[dict], list[dict]]:
    """Run every graph-surface validator registered for ``domain`` against a
    live projection (``graph`` needs ``.g.query(cypher, params=...)``).

    Returns ``(violations, drift_warnings)`` — enriched, actionable dicts
    ({rule, kind, ref, message, fix}).

    Raises ValueError for an unknown domain (no loaded pack AND no registered
    validators) — the CLI maps this to exit 2. A validator exception is
    logged and skipped: validation is advisory and a broken rule must never
    crash the tool (guardrails).
    """
    specs = domain_validators(domain, surface=SURFACE_GRAPH)
    if not specs and domain not in known_domains():
        known = ", ".join(known_domains()) or "none"
        raise ValueError(f"unknown domain {domain!r} (known: {known})")
    violations: list[dict] = []
    for spec in specs:
        try:
            violations.extend(spec["fn"](graph))
        except Exception:
            logger.exception(
                "domain validator failed (domain=%s chain=%s) — skipped",
                domain, spec.get("chain_id"),
            )
            continue
    drift = _drift_warnings(domain) if include_drift else []
    return violations, drift


# ── graph-surface validator: the portfolio overlay (#9663) ────────────────

_PORTFOLIO_DOMAIN = "portfolio"

#: Statuses that mean "no lifecycle state was written", not "a state outside the
#: kind's vocabulary" — so a freshly-minted mandate is not reddened until someone
#: sets a status, which is not a graph defect. Named here (not inlined) because
#: the exemption is a decision, not a test.
#:
#: ⛔ TWO different reasons carry `live` in this exemption, and they are no longer
#: the same one (#9974 R1 review P3). The node scan below filters
#: `o.status IS NOT NULL` (:569), so a node born without an explicit status
#: — which since R1 is the ORDINARY shape, the fold seeds `status=$st` rather
#: than the deleted `coalesce($st, 'live')` — is SKIPPED, not exempted. This set
#: therefore covers only the LEGACY / caller-supplied shape: a node that already
#: CARRIES the literal `live` (a pre-R1 mandate, or `create_object(…,
#: status='live')`). The older text here claimed the fold filled `live` in; it
#: does not, and a reader trusting it would think this set is what keeps new
#: nodes out of the warning.
_OBJECT_UNSET_STATUSES = frozenset({"live"})

#: The mark's kind, and the FALLBACK contract used only when the pack registry
#: cannot be read (the same degradation `_portfolio_declared_statuses` accepts).
#: The live contract is read off the pack's own declarations at call time
#: (`_portfolio_mark_contract`) — a hardcoded copy is the drift this pack exists
#: to avoid, so these two values are pinned against the manifest by
#: ``tests/test_investment_portfolio_manager_pack.py::
#: test_the_mark_contract_is_pinned_to_the_manifest``.
MARK_KIND = "portfolio:valuationMark"
POSITION_KIND = "venture:investment"
MARK_RELATION = "marks"


def _pack_relations() -> list[dict]:
    """The loaded portfolio pack's declared relations (``[]`` when unreadable)."""
    try:
        from .domain_loader import _get_registry
        reg = _get_registry()
        pack = reg.get_pack(_PORTFOLIO_DOMAIN) if reg is not None else None
    except Exception:  # noqa: BLE001, RUF100 — advisory surface, see docstring
        return []
    if pack is None:
        return []
    return [r for r in (pack.relations or []) if isinstance(r, dict)]


def _portfolio_mark_contract() -> tuple[str, str, str]:
    """``(mark_kind, position_kind, relation)`` for the valuation-mark rule.

    Read from the loaded pack at call time — the ``marks`` relation whose
    ``fromKind`` is this pack's ``valuationMark`` — so a manifest edit to
    ``toKind`` or a predicate rename moves the rule with it instead of silently
    desynchronising it (the orphan rule then flags every correctly-wired mark,
    or goes blind, with nothing red in CI). Falls back to the module constants
    when the registry is unavailable, which is the same fail-open-but-visible
    degradation ``_portfolio_declared_statuses`` takes: a validator that raised
    here would be swallowed by ``run_domain_graph_validators`` and read CLEAN.
    """
    forms = {MARK_KIND.lower(), MARK_KIND.partition(":")[2].lower()}
    for rel in _pack_relations():
        from_kind = str(rel.get("fromKind") or "").lower()
        to_kind = rel.get("toKind")
        predicate = rel.get("predicate")
        if from_kind in forms and to_kind and predicate:
            return MARK_KIND, str(to_kind), str(predicate)
    return MARK_KIND, POSITION_KIND, MARK_RELATION


def _admitted_kind_forms(namespaced_kind: str) -> list[str]:
    """Every case-folded spelling the write gate admits for a pack kind.

    ``portfolio:valuationMark`` → ``["portfolio:valuationmark",
    "valuationmark"]``. Both spellings matter here for two INDEPENDENT reasons,
    and missing either is a false CLEAN (or a false violation) on the shape the
    rule exists to report:

      * the write gate admits ``ns:local`` AND bare ``local``
        (``extractor_v2._object_kind_forms``/``_event_kind_forms`` lowercase
        both) and the projection stores the spelling VERBATIM;
      * the extraction pipeline's own event commit STRIPS the namespace
        (``sdk.py`` ``_extract_session_v2`` writes ``ekind.rsplit(":", 1)[-1]``),
        so every mark minted by extraction is stored bare — the #2729 review
        P1 that widened ``StatusFoldIndex``'s keys, and the reason the rule
        must read the same map rather than re-derive it.

    The spellings come from that canonical seam
    (``StatusFoldIndex.kind_forms_for``); the inline pair is the registry-less
    fallback, identical to what the index returns.
    """
    try:
        from .domain_loader import _get_registry
        reg = _get_registry()
        fold_index = reg.status_fold_index if reg is not None else None
    except Exception:  # noqa: BLE001, RUF100 — advisory surface, see docstring
        fold_index = None
    if fold_index is not None:
        try:
            return [str(f).lower() for f in
                    fold_index.kind_forms_for(namespaced_kind)]
        except Exception:  # advisory surface — fall through to the pair below
            pass
    forms = [namespaced_kind.lower()]
    local = namespaced_kind.partition(":")[2]
    if local and local.lower() not in forms:
        forms.append(local.lower())
    return forms


def _portfolio_declared_states() -> tuple[dict[str, frozenset[str]], frozenset[str]]:
    """``({case-folded kind spelling: declared states}, migrated spellings)``.

    Read from the registry at call time (never a hardcoded copy — that is the
    map `#2729` exists to remove). ``({}, frozenset())`` when the pack machinery
    is unavailable: the same degradation ``_expand`` accepts, since a validator
    that raised here would be swallowed by ``run_domain_graph_validators`` and
    read as CLEAN.

    Keyed on EVERY spelling the write gate admits for the kind — the namespaced
    ``portfolio:mandate`` AND the bare ``mandate`` — because the gate admits both
    (``extractor_v2._object_kind_forms`` lowercases every form) and the
    projection stores ``objectKind`` verbatim. Keyed on the namespaced spelling
    alone, the rule is BLIND to a bare-spelled Object the gate produced: an
    out-of-vocabulary status on it is never reported, i.e. a false CLEAN. The
    spellings come from the canonical seam
    (``StatusFoldIndex.kind_forms_for`` — the same map the declared fold uses,
    #2729) instead of being re-derived here.

    ⛔ ``#11824 S0`` — THE SECOND RETURN VALUE IS THE POINT OF THE REPAIR.
    The migrated kinds' own words (``adopted``/``proposed``/``breached``/
    ``retired`` …) moved from ``statuses`` to ``pipeline`` STAGES. The first
    version of this function replaced them with the four-word lifecycle set,
    which NARROWED a validator's accepted set in the same slice whose acceptance
    says *"nothing is dropped from any filter"*: with no backfill (#11824 §1)
    every pre-S0 row still holding a stage word was reported as a violation, and
    the refusal's ``fix`` pointed at a ``statuses`` key the migration deleted.
    The accepted set is now the union — the lifecycle vocabulary the write door
    accepts for the kind **OR** the stages it declares — so a legacy row is
    legal and a genuinely undeclared word is still reported.
    """
    try:
        from .domain_loader import _get_registry
        reg = _get_registry()
        pack = reg.get_pack(_PORTFOLIO_DOMAIN) if reg is not None else None
    except Exception:  # noqa: BLE001, RUF100 — advisory surface, see docstring
        return {}, frozenset()
    if pack is None:
        return {}, frozenset()
    try:
        fold_index = reg.status_fold_index
    except Exception:  # advisory surface, see docstring — never raise into the swallow
        fold_index = None
    out: dict[str, frozenset[str]] = {}
    migrated: set[str] = set()
    for kind, spec in (pack.kind_defs or {}).items():
        if not isinstance(spec, dict):
            continue
        statuses = spec.get("statuses")
        pipeline = spec.get("pipeline")
        if isinstance(statuses, list) and statuses:
            allowed = frozenset(s for s in statuses if isinstance(s, str))
            on_stage_axis = False
        elif isinstance(pipeline, dict):
            # ── #11824 S0: a MIGRATED kind's accepted states ──
            # The kind's own words are pipeline STAGES, and the two axes are
            # both READABLE state: `status` carries the four lifecycle words
            # the write door accepts (`lifecycle_vocabulary`), `pipelineStageId`
            # carries the kind's position. A row may hold EITHER, because S0
            # does not backfill: dropping the stage words from this set would
            # report every pre-S0 row as undeclared on its own pack. Returning
            # nothing here instead would make this rule grade ZERO rules and
            # report `portfolio_rules_unavailable`, i.e. turn a real clean
            # verdict into "not evidence" for the pack's own acceptance.
            from .lifecycle_vocabulary import LIFECYCLE_STATUS_SET
            stages = frozenset(
                s["id"] for s in (pipeline.get("stages") or ())
                if isinstance(s, dict) and isinstance(s.get("id"), str))
            allowed = LIFECYCLE_STATUS_SET | stages
            on_stage_axis = True
        else:
            continue
        namespaced = f"{_PORTFOLIO_DOMAIN}:{kind}"
        if fold_index is not None:
            forms = fold_index.kind_forms_for(namespaced)
        else:  # registry without a fold index — the same two admitted forms
            forms = [namespaced.lower(), str(kind).lower()]
        for form in forms:
            out[str(form).lower()] = allowed
            if on_stage_axis:
                migrated.add(str(form).lower())
    return out, frozenset(migrated)


def _portfolio_declared_statuses() -> dict[str, frozenset[str]]:
    """The first half of :func:`_portfolio_declared_states` (see it for why)."""
    return _portfolio_declared_states()[0]


@domain_validator(_PORTFOLIO_DOMAIN, surface=SURFACE_GRAPH)
def validate_portfolio_shape(graph) -> list[dict]:
    """The portfolio overlay's own graph-surface rules (issue #9663).

    The pack's acceptance asks for ``tortoise_validate_domain`` to be CLEAN, and
    a validator that does not exist cannot be clean:
    ``run_domain_graph_validators`` returns ``([], [])`` for a known namespace
    with no rules registered, so the check would pass on ANY graph. These two
    rules come from the manifest's own declarations:

      1. ``undeclared_object_status`` — a `portfolio:mandate` /
         `portfolio:allocationTarget` whose ``status`` is outside its kind's
         declared ``statuses``. A declared-statuses kind OWNS its state (the
         connector fold no longer applies to it), so an out-of-vocabulary status
         is a state nothing declared — and every "what is the current position?"
         read misses it. The rule reads the BARE kind spelling too (the write
         gate admits `mandate` as well as `portfolio:mandate`), because an
         address the gate accepts but the rule cannot see is a false CLEAN.
      2. ``orphaned_valuation_mark`` — a `portfolio:valuationMark` Event not
         attached to a POSITION (a `venture:investment`), by the declared
         relation (`marks`, an operator edge) or by the structural
         ``aboutObject`` form some callers use. An unattached one records that a
         mark happened and can never be joined back to what it marked; one
         attached to the WRONG thing (a `producedBy` operator pointing at a
         mandate) answers the wrong question and is just as unusable.

    One batched query per rule (no N+1), each anchored on a LABEL — and the
    claim stops there. ``objectKind``/``eventKind`` are properties with no index,
    so the kind filter is a label scan within the anchored walk. That is the
    honest residual: a query slow enough to time out is swallowed by
    ``run_domain_graph_validators`` and reads as CLEAN (#8173), and this rule
    does not design that away — it keeps the walk label-anchored so it cannot
    degrade to a whole-graph scan.
    """
    violations: list[dict] = []

    # The framework's terminal vocabulary (``superseded`` / ``deprecated`` /
    # ``archived`` / ``retracted``) is written by the ENGINE, never by a caller:
    # ``commit_ops.apply_supersessions`` folds a superseded Object to
    # ``superseded``. Supersession is exactly how a mandate or target changes
    # state, so treating that status as undeclared would redden
    # `validate_domain portfolio` on every graph that ever superseded one — the
    # pack's own acceptance would forbid its own write path. Exempt, from the
    # one definition (never a second literal).
    from .commit_ops import OBJECT_TERMINAL_STATUSES

    declared, migrated_forms = _portfolio_declared_states()
    if not declared:
        # Fail-open but NAMED — on the channel the CALLER reads, not only here.
        # With no readable `portfolio` pack there is nothing for the
        # undeclared-status rule to grade, and the verdict stays `ok=True`
        # (there is no violation to report, only a rule that graded nothing).
        # A `logger.warning` alone is not enough: a caller of
        # `tortoise_validate_domain` (MCP or CLI) never sees the server log, so
        # it would receive an unqualified CLEAN over an EMPTY rule set — a
        # green light over nothing. `_drift_warnings` therefore adds a
        # `portfolio_rules_unavailable` entry to the payload the caller
        # receives, and this line is the operator-facing half of the same fact.
        logger.warning(
            "portfolio validator: no readable `portfolio` pack declarations — "
            "the undeclared-status rule graded nothing")
    if declared:
        # BOTH sides case-folded. The vocabulary keys are the write gate's
        # lowercased forms, while `objectKind` is stored VERBATIM
        # (`portfolio:allocationTarget` keeps its capital) — a case-sensitive
        # `IN` over lowercased forms would miss the namespaced spelling
        # entirely, which is the wider half of the same blindness.
        rows = graph.g.query(
            "MATCH (o:Object) WHERE toLower(o.objectKind) IN $kinds "
            "AND o.status IS NOT NULL "
            "RETURN o.id, o.objectKind, o.name, o.status",
            params={"kinds": sorted(declared)},
        ).result_set
        exempt = OBJECT_TERMINAL_STATUSES | _OBJECT_UNSET_STATUSES
        for node_id, object_kind, name, status in rows:
            valid = declared.get((object_kind or "").lower())
            if not valid or status in valid or status in exempt:
                continue
            violations.append({
                "rule": "undeclared_object_status",
                "kind": object_kind,
                "ref": node_id,
                "message": (
                    f"{object_kind} '{name}' carries status '{status}', which "
                    f"its kind does not declare (declared: "
                    f"{', '.join(sorted(valid))})"
                ),
                "fix": (
                    "write the state the kind declares, or amend its "
                    "declaration in packs/investment-portfolio-manager/"
                    "manifest.yaml — "
                    + (
                        "this kind's own states are `pipeline:` STAGES, so "
                        "either advance the stage (`advance_stage`) or write "
                        "one of the four lifecycle words as its `status`"
                        if (object_kind or "").lower() in migrated_forms else
                        "a declared-statuses kind OWNS its state, so add the "
                        "word to the kind's `statuses`"
                    )
                ),
            })

    mark_kind, position_kind, mark_relation = _portfolio_mark_contract()
    # A mark is attached when it reaches a POSITION either way round:
    #   * the DECLARED relation. The manifest declares `marks` with
    #     ``mechanism: IMPL``, and a mechanism resolves to the OPERATOR write
    #     path (``pack_registry.relation_write_paths``) —
    #     ``create_operator(op_type='IMPL', label='marks', ...)`` writes
    #     ``(e)-[:INPUT]->(op:Point)-[:IMPL]->(o)``, NOT ``aboutObject``.
    #     Checking only ``aboutObject`` would call a mark wired exactly as
    #     declared an orphan. The operator's own ``label`` is REQUIRED here
    #     (``create_operator`` writes it, ``sdk.create_operator`` →
    #     ``label:$label``): otherwise any IMPL operator — ``producedBy`` to a
    #     mandate — would pass and the rule would only answer "touches some
    #     Object".
    #   * the STRUCTURAL ``aboutObject`` form some callers use, which is just as
    #     attached (it is not a declared relation, and is accepted as such).
    # Both legs require the target to be the declared ``toKind`` (read from the
    # pack, ``_portfolio_mark_contract``) — a mark that values something else is
    # not a mark on a position.
    #
    # Every kind filter is ``toLower(...) IN $forms`` over EVERY spelling the
    # write gate admits, on BOTH sides: an exact namespaced literal misses the
    # marks the extraction pipeline writes (``eventKind`` stored bare, see
    # ``_admitted_kind_forms``) — a false CLEAN on the rule's own purpose — and
    # misses a position stored under the bare ``investment``, which would flag a
    # correctly-wired mark as an orphan. Same seam, same widening as rule 1.
    rows = graph.g.query(
        "MATCH (e:Event) WHERE toLower(e.eventKind) IN $mark_forms "
        "OPTIONAL MATCH (e)-[:aboutObject]->(o1:Object) "
        "WHERE toLower(o1.objectKind) IN $position_forms "
        "OPTIONAL MATCH (e)-[:INPUT]->(op:Point {label: $rel})"
        "-[:IMPL]->(o2:Object) "
        "WHERE toLower(o2.objectKind) IN $position_forms "
        "WITH e, count(DISTINCT o1) + count(DISTINCT o2) AS targets "
        "WHERE targets = 0 "
        "RETURN e.id, e.name",
        params={
            "mark_forms": _admitted_kind_forms(mark_kind),
            "position_forms": _admitted_kind_forms(position_kind),
            "rel": mark_relation,
        },
    ).result_set
    for node_id, name in rows:
        violations.append({
            "rule": "orphaned_valuation_mark",
            "kind": mark_kind,
            "ref": node_id,
            "message": (
                f"valuation mark '{name}' is not linked to any Object — the "
                f"manifest declares `marks` as a relation to the position it "
                f"marks, so the mark cannot be joined back to what it valued"
            ),
            "fix": (
                f"record the declared `{mark_relation}` relation: "
                "create_operator('IMPL', <mark>, [<the "
                f"{position_kind} it values>], label='{mark_relation}', "
                "semantics='related')"
            ),
        })
    return violations


def _drift_warnings(domain: str) -> list[dict]:
    """Advisory drift for the domain, in the CALLER's payload (never fails a
    clean run — out-of-scope chains, e.g. dev/marketing, must not gate).

    Two sources:

      * a manifest chain declared for the domain with NO registered validator;
      * the `portfolio` degradation: its rules read their whole vocabulary off
        the pack, so an unreadable pack leaves them grading ZERO rules while
        still returning `ok=True`. That verdict is honest (there is no
        violation to report) but it is not evidence, and a server-side log line
        is not a channel any MCP/CLI caller of `tortoise_validate_domain` can
        see — so the degradation is named HERE, where it reaches the caller.
    """
    out: list[dict] = []
    if domain == _PORTFOLIO_DOMAIN and not _portfolio_declared_statuses():
        out.append({
            "rule": "portfolio_rules_unavailable",
            "kind": "domain",
            "ref": _PORTFOLIO_DOMAIN,
            "message": (
                "no readable `portfolio` pack declarations — the "
                "undeclared-status rule graded ZERO rules, so a clean "
                "verdict for this domain is not evidence"
            ),
            "fix": (
                "install or repair the `investment-portfolio-manager` pack "
                "(tortoise pack validate) and re-run "
                "tortoise_graph_overview(section=\"validate_domain\", domain=...)"
            ),
        })
    spec = domain_chain_spec(domain)
    if not spec:
        return out
    registered = {s["chain_id"] for s in domain_validators(domain)}
    for chain_id, cspec in spec.items():  # noqa: B007
        if chain_id not in registered:
            out.append({
                "rule": "drift_unregistered_chain",
                "kind": "chain",
                "ref": chain_id,
                "message": (
                    f"chain '{chain_id}' is declared in the {domain} manifest "
                    "but has no registered validator"
                ),
                "fix": f"register a validator via register_domain_validator"
                       f"('{domain}', chain_id='{chain_id}', ...)",
            })
    return out


def to_legacy_shape(violations: list[dict]) -> list[dict]:
    """Map enriched validator output {rule, kind, ref, message, fix} → the
    legacy ``check_structure`` contract {type, id, message} (#405 wrapper
    equivalence — consumed by mcp_server, tool_registry, test_sdk,
    test_integration_search)."""
    return [
        {
            "type": v.get("rule") or v.get("type", "unknown"),
            "id": v.get("ref"),
            "message": v.get("message", ""),
        }
        for v in violations
    ]


def resolve_rule_severity(
    domain: str, chain_id: str | None, rule: str | None = None
) -> str:
    """Resolve a rule's enforcement severity (#405): the manifest chain's
    enforcement level (warn/retry/block) → warn default. ``retry`` maps to a
    Phase-A warning at commit (extractor-retry semantics layer later); only
    ``block`` rejects the commit (Phase B, wired-but-inactive in prod).
    """
    if chain_id:
        chain = domain_chain_spec(domain).get(chain_id)
        if chain:
            level = chain.get("enforcement")
            if level in ("warn", "retry", "block"):
                return level
    return "warn"
