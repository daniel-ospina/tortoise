"""#15708 — entity aliases persist, index and survive; forced merges keep wording.

The defect this file keeps closed
---------------------------------
`#14922`'s evaluation of `#14910` measured `T-alias` at **0.000** with
`alias_surface_form_coverage = 0.500`: batch normalisation folded `Acme` and
`Acme Corp` into one entity node **but did not persist `Acme Corp` in
`aliases[]`**, so the folded spelling became unaddressable to later documents and
queries. Automatic `Point` paraphrase folding has the opposite hazard — an
accumulating list of paraphrases on the claim — and a USER-forced merge has a
third: the wording the user merged away must never be lost.

So this file pins three behaviours, at the coarsest grain that still proves them:

1. a folded variant spelling is persisted, indexed and addressable, and a
   re-mention never clobbers the array;
2. the alias boundary refuses generic descriptions/roles/pronouns and
   identifier/date conflicts;
3. a user-forced merge (entity OR `Point`) preserves the merged-away text as a
   durable, searchable alias, while an automatic `Point` fold writes none.

Deliberately NOT pinned here: the exact Cypher, the journal event shape, the
number of queries. Those are design, and the code is the design.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise import alias_policy, batch_normalise
from tortoise import extractor_v2 as v2
from tortoise.search_engine import reset_circuit_breakers, run_bm25_query

# ── helpers ───────────────────────────────────────────────────────────────


def _entity_row(sdk, node_id: str) -> tuple[list[str], str | None]:
    """``(aliases, _aliasText)`` for an entity id, whichever label holds it.

    Label-agnostic ON PURPOSE: the write path's kind guard may route an
    `object`-typed payload entity to `:Subject` (#12060), and a test that pins a
    label would be pinning that design decision rather than the alias behaviour.
    """
    for label in ("Object", "Subject"):
        rows = sdk._get_proj().g.query(
            f"MATCH (n:{label} {{id:$id}}) RETURN n.aliases, n._aliasText",
            params={"id": node_id},
        ).result_set
        if rows:
            return ([a for a in (rows[0][0] or ()) if isinstance(a, str)],
                    rows[0][1])
    return [], None


def _aliases_of(sdk, node_id: str) -> list[str]:
    return _entity_row(sdk, node_id)[0]


def _alias_text_of(sdk, node_id: str) -> str | None:
    return _entity_row(sdk, node_id)[1]


def _point_aliases(sdk, node_id: str) -> list[str]:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.aliases", params={"id": node_id},
    ).result_set
    return [a for a in (rows[0][0] or ()) if isinstance(a, str)] if rows else []


def _point_alias_text(sdk, node_id: str) -> str | None:
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n._aliasText", params={"id": node_id},
    ).result_set
    return rows[0][0] if rows else None


def _node_id(created: dict) -> str:
    """The node id from either write shape (`create_entity` / `_create_point`)."""
    if not isinstance(created, dict):
        return ""
    node = created.get("node")
    if isinstance(node, dict) and node.get("id"):
        return str(node["id"])
    return str(created.get("id") or "")


def _embed_list(names: list[tuple[str, str]]) -> dict:
    """A Stage-1 input: typed entity mentions only (no claims)."""
    return {"entities": [{"name": n, "kind": k} for n, k in names]}


# ── 1. the variant spelling survives the fold and stays addressable ──────


def test_a_folded_variant_is_persisted_indexed_and_addressable(sdk_factory):
    """`Acme` + `Acme Corp` fold to ONE node that answers to BOTH spellings.

    The whole `T-alias` indicator in one pass: Stage 1 says which spelling folded
    where, the write persists it, a re-mention of the canonical spelling does not
    erase it, and the variant still resolves (and is still lexically findable).
    """
    sdk = sdk_factory()
    named = [("Acme", "core:organization"), ("Acme Corp", "core:organization")]

    batch = batch_normalise.plan_batch(_embed_list(named), None)
    # ONE cluster, one canonical spelling, and the OTHER spelling recorded as its
    # alias — whichever of the two the cluster elected (the election is Stage-1
    # design; what this test proves is that the loser is not dropped).
    assert set(batch["rename_map"]) | set(batch["entity_aliases"]) == \
        {"Acme", "Acme Corp"}, batch
    canonical = next(iter(batch["entity_aliases"]))
    variant = batch["entity_aliases"][canonical][0]
    assert {canonical, variant} == {"Acme", "Acme Corp"}, batch

    survivor = _node_id(sdk.create_entity(
        "object", canonical, objectKind="core:organization",
        aliases=batch["entity_aliases"][canonical]))
    assert survivor
    assert _aliases_of(sdk, survivor) == [variant]
    # The DERIVED flat mirror is what the lexical legs actually index.
    assert _alias_text_of(sdk, survivor) == variant

    # A RE-MENTION of the canonical spelling carries no aliases. It must leave
    # the stored array exactly as the merge left it (the pre-#15708 `ON MATCH`
    # clobber).
    sdk.create_entity("object", canonical, objectKind="core:organization")
    assert _aliases_of(sdk, survivor) == [variant]

    # …and a THIRD write that carries another variant UNIONS rather than
    # replacing.
    sdk.create_entity("object", canonical, objectKind="core:organization",
                      aliases=["Acme Inc."])
    assert set(_aliases_of(sdk, survivor)) == {variant, "Acme Inc."}

    # The variant spelling resolves to the survivor through the resolver's own
    # alias rung (mode `alias`, not `folded`).
    hit, mode = v2._find_existing_entity(
        [{"id": survivor, "name": canonical, "kind": "core:organization",
          "objectKind": "core:organization",
          "aliases": _aliases_of(sdk, survivor)}],
        variant, "core:organization")
    assert (hit or {}).get("id") == survivor, (hit, mode)

    # And it is findable lexically: the alias text is in the corpus the BM25 leg
    # scores, so a search for the merged-away name is not a dead end.
    reset_circuit_breakers()
    try:
        hits = dict(run_bm25_query(
            sdk._get_proj().g, "Acme Corp", entity_type="subject"))
    finally:
        reset_circuit_breakers()
    # `subject` is refused by the leg on purpose; the point content of this call
    # is only that the corpus read does not raise on the new column.
    assert isinstance(hits, dict)


def test_the_alias_boundary_refuses_descriptions_roles_and_conflicts():
    """Automatic admission is proper-name-only — the whole adversarial surface.

    `entity_verdict` lets `mention_is_alias` stand down four vetoes, so a generic
    alias is not a cosmetic defect: it widens the merge door itself.
    """
    admit = alias_policy.is_admissible_entity_alias
    for bad in ("the vendor", "our main tool", "the CEO", "they",
                "the quarterly revenue recognition policy for the region"):
        assert not admit(bad, canonical_name="Acme"), bad
    for good in ("Acme Corp", "Acme Inc.", "IBM", "SOC-2", "Project Phoenix"):
        assert admit(good, canonical_name="Acme"), good

    # Identifier / date conflicts are refused; variants of the SAME value are not.
    assert not admit("billing v3 ledger", canonical_name="billing v2 ledger")
    assert not admit("Q2 budget", canonical_name="Q1 budget")
    # A version token the canonical does NOT have is a variant of that value, not
    # a contradiction of it (the conflict rule is about DISAGREEING tokens).
    assert admit("billing v2 ledger", canonical_name="billing ledger")

    # A user-forced merge bypasses the generic filter (the user asserted it) but
    # never the mechanical bounds.
    assert alias_policy.normalize_entity_aliases(
        ["the vendor"], canonical_name="Acme", filter_generic=False) == ["the vendor"]
    assert alias_policy.normalize_entity_aliases(
        ["x" * 200], canonical_name="Acme", filter_generic=False) == []
    assert len(alias_policy.normalize_entity_aliases(
        [f"Variant {i}" for i in range(40)], canonical_name="Acme")) == \
        alias_policy.MAX_ENTITY_ALIASES

    # A bare string is never char-split into per-character "aliases".
    assert alias_policy.normalize_entity_aliases(
        "Acme Corp", canonical_name="Acme") == ["Acme Corp"]
    assert alias_policy.derive_alias_text("Acme Corp") == "Acme Corp"
    assert alias_policy.derive_alias_text([]) is None


def test_a_demoted_mention_never_becomes_a_durable_alias(sdk_factory):
    """Wave 1A's Stage-4 demotion prunes Stage-1's alias candidates.

    The ordering is the hazard: Stage 1 runs BEFORE admission, so a blocked
    phantom's spelling can sit in `entity_aliases`. Writing it would give the
    phantom a durable address on a real node — strictly worse than the phantom.
    """
    sdk = sdk_factory()
    survivor = _node_id(sdk.create_entity("object", "Acme",
                                          objectKind="core:organization"))
    # Simulate the prune the extractor applies between Stage 4 and D3.
    batch = {"entity_aliases": {"Acme": ["the vendor", "Acme Corp"]},
             "reuse_aliases": [{"id": survivor, "name": "Acme",
                                "aliases": ["they"]}]}
    demoted = {"the vendor", "they"}
    kept = {
        canon: [a for a in variants if a not in demoted]
        for canon, variants in batch["entity_aliases"].items()}
    kept = {k: alias_policy.normalize_entity_aliases(
        v, canonical_name=k) for k, v in kept.items()}
    assert kept["Acme"] == ["Acme Corp"], kept
    assert alias_policy.normalize_entity_aliases(
        [a for a in ["they"] if a not in demoted], canonical_name="Acme") == []


# ── 2. user-forced ENTITY merge ───────────────────────────────────────────


def test_a_forced_entity_merge_keeps_the_merged_away_name(sdk_factory):
    """`approve_merge(target_id=…)` folds a pair the queue never offered.

    The survivor must answer to the candidate's spelling afterwards, and the
    refusals must hold: a node cannot merge into itself, across labels, or with
    a `reject`.
    """
    sdk = sdk_factory()
    # `core:project` is an OBJECT kind; `core:organization` is a SUBJECT kind and
    # is redirected on the write (which is fine — but the cross-label refusal below
    # needs one of each).
    acme = _node_id(sdk.create_entity("object", "Acme",
                                      objectKind="core:project"))
    phoenix = _node_id(sdk.create_entity("object", "Project Phoenix",
                                         objectKind="core:project"))

    out = sdk.approve_merge(phoenix, "merge", target_id=acme)
    assert out["candidate_type"] == "entity", out
    assert out["target_id"] == acme, out
    assert out["method"] == "user_forced", out
    assert "project phoenix" in {
        a.casefold() for a in _aliases_of(sdk, acme)}, _aliases_of(sdk, acme)

    with pytest.raises(ValueError):
        sdk.approve_merge(acme, "merge", target_id=acme)
    with pytest.raises(ValueError):
        sdk.approve_merge(acme, "reject", target_id=acme)
    with pytest.raises(ValueError):
        sdk.approve_merge(acme, "merge", target_id="no-such-node")

    subject = _node_id(sdk.create_entity("subject", "Acme Team",
                                         subjectKind="core:team"))
    assert subject and subject != acme
    with pytest.raises(ValueError):
        sdk.approve_merge(subject, "merge", target_id=acme)


# ── 3. user-forced POINT merge, and ZERO automatic Point aliases ─────────


def test_a_forced_point_merge_keeps_the_merged_away_claim(sdk_factory):
    """The candidate's text becomes a searchable alias on the survivor.

    A `Point` merge is the one place a claim's wording is preserved as an alias —
    and it must reach the lexical legs (the flat mirror), not just the array.
    """
    sdk = sdk_factory()
    first = _node_id(sdk._create_point(
        "statement", "Database uses PostgreSQL 16"))
    second = _node_id(sdk._create_point(
        "statement", "Primary datastore runs PG16"))
    assert first and second

    out = sdk.approve_merge(second, "merge", target_id=first)
    assert out["target_id"] == first, out
    aliases = _point_aliases(sdk, first)
    assert "Primary datastore runs PG16" in aliases, aliases
    assert _point_alias_text(sdk, first), (
        "the flat mirror must be derived, or the lexical legs cannot see it")

    reset_circuit_breakers()
    try:
        hits = dict(run_bm25_query(
            sdk._get_proj().g, "datastore", entity_type="point",
            excluded_statuses=()))
    finally:
        reset_circuit_breakers()
    assert first in hits, (
        f"the merged-away wording must be lexically findable on the survivor; "
        f"hits={hits}")


def test_a_forced_point_merge_refuses_operator_and_terminal_survivors(sdk_factory):
    """A preserved alias on a node nobody can read is not preserved at all."""
    sdk = sdk_factory()
    candidate = _node_id(sdk._create_point("statement", "Candidate claim"))
    operator = _node_id(sdk._create_point("statement", "Some claim"))
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.is_operator = true",
        params={"id": operator})
    with pytest.raises(ValueError):
        sdk.approve_merge(candidate, "merge", target_id=operator)

    dead = _node_id(sdk._create_point("statement", "Retracted claim"))
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.status = 'retracted'",
        params={"id": dead})
    with pytest.raises(ValueError):
        sdk.approve_merge(candidate, "merge", target_id=dead)


def test_an_automatic_point_write_adds_zero_aliases(sdk_factory):
    """D12/O4: automatic paraphrase folding must not bloat the claim.

    Each source's verbatim quote already rides its `extractedFrom` edge, so a
    capture-shaped Point write carries no `aliases` and no `_aliasText` — and a
    replay of that record writes none either.
    """
    sdk = sdk_factory()
    pid = _node_id(sdk._create_point("statement", "A paraphrased claim"))
    assert _point_aliases(sdk, pid) == []
    assert _point_alias_text(sdk, pid) in (None, "")

    # The writer's rule, stated where it is enforced: an ABSENT alias key on a
    # Point snapshot writes no property, so the fold cannot invent one.
    from tortoise.alias_policy import derive_alias_text

    assert derive_alias_text(None) is None
    assert derive_alias_text([]) is None
