"""``#14910`` stages 1 and 2 — batch normalisation + identity outcome.

Stage 3 (type-dispatched connections) and stage 4 (the admission test) are
deliberately NOT implemented here; see the PR body.

What these tests pin, and why each one would have RED-ed before this change:

* **both-new creation** — *"feature X belongs to product Y"* with neither
  endpoint existing must land as **two canonical entities and ONE edge**. Before
  stage 1 the batch had no normalisation at all: two spellings of one entity were
  two `create_entity` calls and the edge between them resolved by name alone.
* **alias merge** — ``Acme`` / ``Acme Corp`` in one document are ONE node.
* **the ``login`` over-merge guard** — two products that each have a ``login``
  feature stay TWO entities. The guard is parent-scoped (the declared
  containment relations), never global similarity, and it fires at the STORE
  boundary where a fuzzy matcher would reuse Product A's node for Product B.
* **NOOP** — same fact, same source: nothing is written.
* **source-attach count invariance** — same fact, NEW source: the capture's
  point count is unchanged and the surviving node gains exactly one source link.
  Before stage 2 the fold linked the claim to the new Session and stopped, so the
  second document's provenance never reached the claim (``#14691`` T2's
  *"two Points with no shared id"* is the same loss one layer out).

⛔ **Measured against the branch point** (``1d1debcf7a66``, with
``PYTHONPATH`` pinned to a worktree of that commit so the pre-fix modules are the
ones that run — ``tortoise``/``tortoise.sdk``/``tortoise.extractor_v2`` all
resolve from it; only ``tortoise.batch_normalise``, which did not exist, falls
through to the editable install): **3 of these 21 tests fail there**, and they are
exactly the three that need the WIRING:

* ``test_pipeline_merges_the_alias_into_one_node`` → ``['Acme', 'Acme Corp']``
  (two nodes, the alias defect itself);
* ``test_reingest_attaches_the_new_source_and_the_node_count_is_unchanged`` and
  ``test_same_source_twice_is_a_noop_with_nothing_written`` → the capture receipt
  has no ``sources_attached`` and the second document's source never reaches the
  claim.

The other 18 pin behaviour the change must PRESERVE (including
``test_pipeline_creates_two_canonical_entities_and_one_edge``, which already held
before this change — the "both new" acceptance case was never the defect; the
claim layer was). Full numbers: ``docs/evidence/14910-batch-normalisation/``.

Run: ``uv run python tools/test_lane.py run -- tests/test_14910_batch_normalisation.py -v``
(or the embedded lane the SDK fixtures here use — no graph server needed).
"""

from __future__ import annotations

import json

import pytest

from tortoise.batch_normalise import (
    ATTACH_SOURCE,
    BATCH_BOUNDARY,
    CORPORATE_SUFFIXES,
    NEW,
    NOOP,
    UPDATE,
    cluster_mentions,
    decide_existing_id,
    identity_outcome,
    plan_batch,
    typed_mentions,
)

# ── stage 1: unit level (no graph, no model) ───────────────────────────────


def _embed(entities, relations=(), points=()):
    return {"entities": list(entities), "relations": list(relations),
            "points": list(points), "events": []}


def test_batch_boundary_is_declared_as_the_document():
    """The batch boundary is a RECORDED decision, not an inference: the corpus
    evidence (#14691) is per-document re-ingest, so a batch that silently spanned
    documents could not be compared with it."""
    assert BATCH_BOUNDARY == "document"


def test_both_new_batch_yields_two_canonical_entities_and_no_merge():
    """⛔ Acceptance: "feature X belongs to product Y", neither existing ⇒ two
    canonical entities (and the edge between them is the write path's, whose
    endpoints are now both emitted)."""
    plan = plan_batch(_embed(
        [{"name": "login", "kind": "product-strategy:feature"},
         {"name": "Product Y", "kind": "core:Product"}],
        relations=[{"src": "Product Y", "dst": "login", "predicate": "hasPart"}],
    ), {})
    assert plan["stats"]["clusters"] == 2, plan["clusters"]
    assert plan["stats"]["creates"] == 2
    assert plan["stats"]["in_batch_merges"] == 0
    # Neither mention is renamed: two distinct canonical spellings are emitted.
    assert plan["rename_map"] == {}


def test_alias_merges_into_one_entity():
    """⛔ Acceptance: ``Acme`` / ``Acme Corp`` in one document do NOT become two
    nodes. The canonical is the most specific spelling the author wrote."""
    plan = plan_batch(_embed(
        [{"name": "Acme", "kind": "core:organization"},
         {"name": "Acme Corp", "kind": "core:organization"}]), {})
    assert plan["stats"]["clusters"] == 1, plan["clusters"]
    assert plan["stats"]["alias_merges"] == 1
    assert plan["rename_map"] == {"Acme": "Acme Corp"}


def test_alias_rule_is_a_DECLARED_set_not_fuzzy_similarity():
    """Only a declared legal form folds. ``Acme Holdings`` is a different legal
    entity from ``Acme`` unless the author said otherwise, so it is NOT in the
    set and does NOT merge."""
    assert "holdings" not in CORPORATE_SUFFIXES
    assert "group" not in CORPORATE_SUFFIXES
    plan = plan_batch(_embed(
        [{"name": "Acme", "kind": "core:organization"},
         {"name": "Acme Holdings", "kind": "core:organization"}]), {})
    assert plan["stats"]["clusters"] == 2, plan["clusters"]


def test_two_products_login_features_stay_two_entities_under_different_parents():
    """⛔ Acceptance (the over-merge guard): parent-scoped clustering, NOT global
    similarity.

    ``login`` under Product A and its alias-form ``Login`` under Product B have
    the SAME folded name and a perfect similarity score — the only thing that
    keeps them apart is their declared container. A global-similarity clusterer
    merges them into one node and Product B's feature silently becomes Product
    A's.
    """
    mentions = [
        {"mention_id": "a", "name": "login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
        {"mention_id": "b", "name": "Login", "kind": "product-strategy:feature",
         "scope": frozenset({"product b"})},
    ]
    clusters = cluster_mentions(mentions)
    assert len(clusters) == 2, clusters
    # …and the same pair under the SAME parent IS one entity, so the guard is a
    # guard and not a blanket refusal to merge.
    same = [
        {"mention_id": "a", "name": "login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
        {"mention_id": "b", "name": "Login", "kind": "product-strategy:feature",
         "scope": frozenset({"product a"})},
    ]
    assert len(cluster_mentions(same)) == 1


def test_login_guard_fires_at_the_STORE_boundary():
    """The same guard where a real over-merge happens: the store already holds
    Product A's ``login`` and the batch mentions Product B's. A name+kind matcher
    (the pre-stage-1 ladder) reuses that id; the scope comparison refuses it, so
    a SECOND canonical is created and the two features stay two entities."""
    plan = plan_batch(
        _embed([{"name": "login", "kind": "product-strategy:feature"},
                {"name": "Product B", "kind": "core:Product"}],
               relations=[{"src": "Product B", "dst": "login",
                           "predicate": "hasPart"}]),
        {"entities": [{"id": "obj_login_a", "name": "login",
                       "kind": "product-strategy:feature",
                       "scope": ["Product A"]}]})
    login = next(c for c in plan["clusters"]
                 if c["canonical"].casefold() == "login")
    assert login["plan"]["decision"] == "create", login["plan"]
    assert plan["rename_map"] == {}, (
        "a refused candidate must never be renamed onto — that is the merge")
    assert plan["stats"]["store_scope_refusals"] == 1, plan["stats"]


def test_store_reuse_on_a_RECORDED_alias():
    """``Acme`` binds the existing ``Acme Corporation`` when the merge RECORDED
    that spelling (``aliases[]``, written only after a reviewer approved the
    merge): the rename map carries the STORE's spelling so link-before-create
    lands on the existing node rather than minting a second organisation."""
    plan = plan_batch(
        _embed([{"name": "Acme", "kind": "core:organization"}]),
        {"entities": [{"id": "obj_acme", "name": "Acme Corporation",
                       "kind": "core:organization", "aliases": ["Acme"]}]})
    assert plan["clusters"][0]["plan"]["decision"] == "reuse"
    assert plan["clusters"][0]["plan"]["rung"] == "band"
    assert plan["rename_map"] == {"Acme": "Acme Corporation"}


def test_a_legal_form_match_alone_does_NOT_bind_the_store():
    """⛔ The band that keeps stage 1 from becoming a second D3.

    ``Acme`` and ``Acme Corporation`` may be different legal entities, so a
    legal-form match is a CANDIDATE for the ladder, never an automatic bind: it
    lands in the choice band, and with no decider the cluster is left
    UN-NORMALISED — its spelling reaches ``resolve_entities`` exactly as before,
    which is the pass that owns the store binding.
    """
    plan = plan_batch(
        _embed([{"name": "Acme", "kind": "core:organization"}]),
        {"entities": [{"id": "obj_acme", "name": "Acme Corporation",
                       "kind": "core:organization"}]})
    assert plan["clusters"][0]["plan"]["decision"] == "held", plan["clusters"]
    assert plan["clusters"][0]["plan"]["evidence"] == 0.90, plan["clusters"]
    assert plan["rename_map"] == {}, (
        "a band-refused binding must not rename onto the candidate")
    # …and an EXACT folded-name match DOES bind, so the band is a band.
    exact = plan_batch(
        _embed([{"name": "acme corporation", "kind": "core:organization"}]),
        {"entities": [{"id": "obj_acme", "name": "Acme Corporation",
                       "kind": "core:organization"}]})
    assert exact["clusters"][0]["plan"]["decision"] == "reuse"


def test_kind_is_a_constraint_so_a_wrong_kind_is_never_offered():
    """A candidate of a different kind is not an identity candidate, however
    identical its name — Layer-1 identity is ``(name, kind)`` (#11235)."""
    plan = plan_batch(
        _embed([{"name": "Mercury", "kind": "core:organization"}]),
        {"entities": [{"id": "obj_planet", "name": "Mercury",
                       "kind": "core:naturalFeature"}]})
    assert plan["clusters"][0]["plan"]["decision"] == "create"


def test_ambiguous_band_uses_the_closed_choice_and_its_agreement():
    """The decision ladder's JEV rung: a bounded candidate set in the ambiguous
    band is adjudicated by a closed ``choice`` whose offered set IS the universe
    the model may answer from, asked CHOICE_ROUNDS times."""
    from tortoise.batch_normalise import CHOICE_AGREE, CHOICE_ROUNDS

    cluster = {"key": "k", "names": ["Acme Ltd"], "kind": "core:organization",
               "canonical": "Acme Ltd", "scope": frozenset()}
    candidates = [{"id": "obj_1", "name": "Acme Trading", "kind": "core:organization"},
                  {"id": "obj_2", "name": "Acme Logistics", "kind": "core:organization"}]
    offered: list[list[str]] = []

    def decider(items):
        offered.append(list(items[0][2]))
        return ({items[0][0]: "obj_1"}, {"calls": 1, "cost_usd": 0.0})

    plan = decide_existing_id(cluster, candidates, decider=decider)
    assert plan["decision"] in ("reuse", "held"), plan
    assert len(offered) == CHOICE_ROUNDS
    assert all("obj_1" in o and "create" in o for o in offered), offered
    assert plan["rung"] in ("jev", "band"), plan
    assert CHOICE_AGREE == 2


def test_disagreeing_choice_never_invents_a_merge():
    """A choice that does not agree escalates; with no escalation available the
    cluster is HELD (reported, never guessed). A guessed merge is unrecoverable;
    a hold costs one ingest cycle."""
    def decider(items):
        return ({items[0][0]: "obj_1"}, {})

    def unusable(items):
        # An answer outside the offered set is schema-violating: no vote at all.
        return ({items[0][0]: "obj_999"}, {})

    cluster = {"key": "k", "names": ["Acme Ltd"], "kind": "core:organization",
               "canonical": "Acme Ltd", "scope": frozenset()}
    candidates = [{"id": "obj_1", "name": "Acme Trading", "kind": "core:organization"},
                  {"id": "obj_2", "name": "Acme Logistics", "kind": "core:organization"}]
    plan = decide_existing_id(cluster, candidates, decider=unusable)
    assert plan["decision"] == "held", plan
    assert plan["id"] is None
    # ⛔ The RUNG is named `held` too (review finding). `record["rung"]` started
    # at `band` and only the arms that RETURNED set it, so a held cluster read as
    # band-decided — against this PR's "every rung is named on the record".
    assert plan["rung"] == "held", plan
    # …and an agreeing decider DOES decide, so the hold is not a blanket refusal.
    assert decide_existing_id(cluster, candidates,
                              decider=decider)["decision"] == "reuse"


def test_typed_mentions_carry_their_declared_container():
    """Context is what makes the guard possible: the scope comes from the
    declared containment predicates (``docs/ONTOLOGY.md`` §2), both directions."""
    mentions = typed_mentions(_embed(
        [{"name": "login", "kind": "product-strategy:feature"},
         {"name": "Product Y", "kind": "core:Product"},
         {"name": "Marta", "kind": "core:naturalPerson"},
         {"name": "Sales", "kind": "core:team"}],
        relations=[
            {"src": "Product Y", "dst": "login", "predicate": "hasPart"},
            {"src": "Marta", "dst": "Sales", "predicate": "memberOf"},
        ]))
    by_name = {m["name"]: m for m in mentions}
    assert by_name["login"]["scope"] == frozenset(
        {by_name["Product Y"]["mention_id"]})
    assert by_name["Marta"]["scope"] == frozenset({by_name["Sales"]["mention_id"]})
    # A predicate outside the declared containment set contributes nothing.
    mentions2 = typed_mentions(_embed(
        [{"name": "a", "kind": "k"}, {"name": "b", "kind": "k"}],
        relations=[{"src": "a", "dst": "b", "predicate": "related"}]))
    assert all(not m["scope"] for m in mentions2), mentions2


# ── stage 2: identity outcome (pure) ───────────────────────────────────────


def test_same_fact_same_source_is_noop():
    out = identity_outcome(
        {"content": "the cash buffer is 31,000 pounds"}, [],
        decision={"decision": "NOOP", "prior_id": "pt_1"},
        prior_sources={"pt_1": ["session:a"]}, source="session:a")
    assert out["outcome"] == NOOP
    assert out["source_state"] == "present"


def test_same_fact_new_source_attaches_and_mints_nothing():
    out = identity_outcome(
        {"content": "the cash buffer is 31,000 pounds"}, [],
        decision={"decision": "NOOP", "prior_id": "pt_1"},
        prior_sources={"pt_1": ["session:a"]}, source="session:b")
    assert out["outcome"] == ATTACH_SOURCE
    assert out["source_state"] == "absent"
    # ATTACH_SOURCE is a fold: it names the SURVIVOR, never a new node.
    assert out["prior_id"] == "pt_1"


def test_unknown_source_set_never_licenses_an_attach():
    """⛔ The honest answer when the source read did not run: ``unknown``, never
    a fabricated ``new source``."""
    out = identity_outcome(
        {"content": "x"}, [], decision={"decision": "NOOP", "prior_id": "pt_1"},
        source="session:b")
    assert out["outcome"] == NOOP
    assert out["source_state"] == "unknown"


def test_update_and_new_are_distinct_outcomes():
    assert identity_outcome(
        {"content": "a"}, [],
        decision={"decision": "UPDATE", "prior_id": "pt_1"})["outcome"] == UPDATE
    assert identity_outcome({"content": "a"}, [])["outcome"] == NEW


def test_mechanical_same_fact_test_reuses_the_committed_bands():
    """Without a D1 verdict the classifier derives only the same-fact test, over
    the bounded prior set, using the committed bands (exact fold, then the
    ``fold_allowed`` boundary + ``NOOP_MIN_OVERLAP``)."""
    out = identity_outcome(
        {"content": "The  cash buffer IS 31,000 pounds"},
        [{"id": "pt_1", "content": "the cash buffer is 31,000 pounds"}],
        prior_sources={"pt_1": ["session:a"]}, source="session:a")
    assert out["outcome"] == NOOP and out["prior_id"] == "pt_1"
    # A DIFFERENT fact is a new item, not a fold.
    assert identity_outcome(
        {"content": "the cash buffer is 12,000 pounds"},
        [{"id": "pt_1", "content": "the cash buffer is 31,000 pounds"}])["outcome"] == NEW


# ── stage 2: end-to-end through the capture write seam ────────────────────


def _claim_nodes(proj) -> list:
    return proj.g.ro_query(
        "MATCH (p:Point) WHERE NOT p.id CONTAINS '_t' "
        "AND p.id <> 'session_' AND p.is_operator <> true "
        "RETURN p.id, p.content, p.eventId").result_set


def _sources_of(proj, pid: str) -> set[str]:
    rows = proj.g.ro_query(
        "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
        "RETURN s.url", params={"id": pid}).result_set
    return {str(r[0]) for r in rows}


def _stub_extractor(payload_points, noops=None):
    from tortoise.ids import content_hash

    def _fake(model, conversation, **kw):
        pts = []
        for content in payload_points:
            pid = f"pt_{content_hash(content)[:62]}"
            pts.append({"id": pid, "content": content,
                        "pointKind": "statement", "about_entities": [],
                        "search_keys": [], "quote": content[:200]})
        return {
            "payload": {"points": pts, "entities": [], "events": [],
                        "operators": [], "supersessions": []},
            "noops": list(noops or []), "errors": [], "warnings": [],
            "minted_kinds": [], "chain_notes": [], "link_before_create": [],
            "supersessions": [], "story_arc": "", "search": {},
            "stats": {},
        }

    return _fake


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)


@pytest.fixture()
def sdk(tmp_path):
    from tortoise.sdk import TortoiseSDK
    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


def test_reingest_attaches_the_new_source_and_the_node_count_is_unchanged(
        sdk, monkeypatch):
    """⛔ Acceptance: same fact, new source ⇒ **node count unchanged**, +1 source
    link.

    Pass 1 mints the claim under ``session:<a>``. Pass 2 re-ingests the same fact
    as a DIFFERENT document (a new session) and the extractor folds it (a NOOP).
    Before stage 2 the fold wrote the Session CONTAINS edge and stopped, so
    pass 2's source never reached the claim: the fact gained a re-telling and the
    graph could not say so.
    """
    import tortoise.extractor_v2 as ev2

    content = "the cash buffer is 31,000 pounds and is committed to March"
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([content]))
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    assert first["sources_attached"] == 0
    pid = first["points"][0]["id"]
    proj = sdk._get_proj()
    before_points = len(_claim_nodes(proj))
    before_sources = _sources_of(proj, pid)
    assert len(before_sources) == 1, before_sources

    # Pass 2: the same fact, a NEW source, folded by the consolidation pass.
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([], noops=[
                            {"point_id": pid, "reason": "identical",
                             "overlap": 1.0, "evidence": "exact"}]))
    second = sdk._capture_session([{"role": "user", "content": "hello again"}])
    assert second["sources_attached"] == 1, second.get("warnings")
    after_points = len(_claim_nodes(proj))
    assert after_points == before_points, (
        "attaching a source must not change the node count")
    after_sources = _sources_of(proj, pid)
    assert len(after_sources) == len(before_sources) + 1, (before_sources,
                                                          after_sources)
    entry = second["points"][0]
    assert entry["identity_outcome"]["outcome"] == ATTACH_SOURCE, entry


def test_same_source_twice_is_a_noop_with_nothing_written(sdk, monkeypatch):
    """Same fact AND same source ⇒ ``noop``: no point, no second source link, and
    the receipt says which of the two it was."""
    import tortoise.extractor_v2 as ev2

    content = "the warehouse holds 400 pallets of chilled goods"
    monkeypatch.setattr(ev2, "extract_session_v2", _stub_extractor([content]))
    first = sdk._capture_session([{"role": "user", "content": "hello"}])
    pid = first["points"][0]["id"]
    proj = sdk._get_proj()
    before = _sources_of(proj, pid)
    # This document's source is ALREADY on the claim (seeded here, because a
    # real second capture always brings a NEW session source — that is the
    # ATTACH_SOURCE case; the NOOP case is the same document re-read).
    proj._link_source(pid, "session:same-doc")
    monkeypatch.setattr(ev2, "extract_session_v2",
                        _stub_extractor([], noops=[
                            {"point_id": pid, "reason": "identical",
                             "overlap": 1.0, "evidence": "exact"}]))
    second = sdk._capture_session([{"role": "user", "content": "hello"}],
                                  session_id="same-doc")
    assert second["sources_attached"] == 0
    assert _sources_of(proj, pid) == before | {"session:same-doc"}
    assert second["points"][0]["identity_outcome"]["source_state"] == "present"


# ── stage 1: end-to-end through the real pipeline ─────────────────────────


def _fake_model(embed):
    """A deterministic v2 stand-in (S1 story → S2 embed list → S4 nothing).

    Returned as a CLASS: the capture path instantiates its mock
    (``_V2SessionMock()``), so a callable instance would be called instead.
    """
    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Acme Corp operates Product Y, which has a login feature."
            if "ENTITY RESOLUTION" in system:
                tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                         if ln.strip().startswith("- ")]
                return json.dumps({"resolutions": [],
                                   "new": [n for n in names
                                           if n and n != "(none)"]})
            return json.dumps(embed)

    return _Model


def _capture_with(sdk, monkeypatch, embed):
    import tortoise.sdk as sdk_mod
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _fake_model(embed))
    return sdk._capture_session(
        [{"role": "user", "content": "Acme Corp operates Product Y. "
                                     "Product Y has a login feature."}])


def test_pipeline_creates_two_canonical_entities_and_one_edge(sdk, monkeypatch):
    """⛔ Acceptance, end to end: neither endpoint exists ⇒ two canonical
    entities and ONE ``hasPart`` edge between them."""
    embed = {
        "entities": [{"name": "login", "kind": "product-strategy:feature"},
                     {"name": "Product Y", "kind": "core:Product"}],
        "events": [],
        "points": [{"content": "Product Y has a login feature.",
                    "pointKind": "statement",
                    "about_entities": ["Product Y", "login"],
                    "quote": "Product Y has a login feature."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [{"src": "Product Y", "dst": "login",
                       "predicate": "hasPart"}],
    }
    res = _capture_with(sdk, monkeypatch, embed)
    assert res.get("errors") == [], res.get("errors")
    proj = sdk._get_proj()
    names = {r[0] for r in proj.g.ro_query(
        "MATCH (n:Object) RETURN n.name").result_set}
    assert {"login", "Product Y"} <= names, names
    edges = proj.g.ro_query(
        "MATCH (a:Object)-[r:hasPart]->(b:Object) "
        "RETURN a.name, b.name").result_set
    assert edges == [["Product Y", "login"]], edges


def test_pipeline_merges_the_alias_into_one_node(sdk, monkeypatch):
    """⛔ Acceptance, end to end: ``Acme`` / ``Acme Corp`` in one document do not
    become two nodes — the batch renames the short spelling BEFORE anything is
    materialised."""
    embed = {
        "entities": [{"name": "Acme", "kind": "core:organization"},
                     {"name": "Acme Corp", "kind": "core:organization"}],
        "events": [],
        "points": [{"content": "Acme Corp runs the chilled-goods operation.",
                    "pointKind": "statement",
                    "about_entities": ["Acme", "Acme Corp"],
                    "quote": "Acme Corp runs the chilled-goods operation."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed)
    assert res.get("errors") == [], res.get("errors")
    proj = sdk._get_proj()
    names = sorted(r[0] for r in proj.g.ro_query(
        "MATCH (n) WHERE n.name STARTS WITH 'Acme' RETURN DISTINCT n.name"
    ).result_set)
    assert names == ["Acme Corp"], names
