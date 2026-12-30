"""``#14910`` stages 3+4, end to end through the real capture path.

``tests/test_14910_connection_dispatch.py`` and ``tests/test_14910_admission.py``
measure the two mechanisms as pure planners. This file measures the WIRING: that
a capture's relations and its entity population are what the mechanisms decided,
through ``TortoiseSDK._capture_session`` — the door every write takes.

**Red at the branch point** (``3b6177c83faf``, stages 1+2 only):

* ``test_the_parent_edge_is_written_when_the_story_states_it`` — the mock emits
  ``relations: []``, so pre-change the capture writes **no** entity→entity edge;
* ``test_a_build_log_mention_does_not_become_a_node`` — pre-change the
  ``Object``-typed build-log mention materialises as a node;
* ``test_the_capture_records_what_the_two_stages_decided`` — the
  ``connection_dispatch`` / ``admission`` result keys do not exist pre-change.

Run:

    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_14910_pipeline_stages34.py -v
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def sdk(tmp_path):
    """A private store on this test's own temp dir — never a shared graph."""
    from tortoise.sdk import TortoiseSDK

    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


def _fake_model(embed):
    """A deterministic v2 stand-in (S1 story → S2 embed list → S4 nothing).

    Same shape ``tests/test_14910_batch_normalisation.py`` uses: returned as a
    CLASS because the capture path instantiates its mock.
    """
    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Tortoise ships memory re-injection."
            if "ENTITY RESOLUTION" in system:
                tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                         if ln.strip().startswith("- ")]
                return json.dumps({"resolutions": [],
                                   "new": [n for n in names
                                           if n and n != "(none)"]})
            return json.dumps(embed)

    return _Model


#: ``#14911``'s ``T-minutiae`` build log, verbatim from the corpus, with the
#: one real entity the document also names. The quote below must GROUND in this
#: text (`#15710`): a synthetic quote that is absent from the raw source is an
#: ungrounded quote, which is a different finding from the one this arm tests.
BUILD_LOG = (
    "build #812 started 14:32:07. TICKET-4471 queued. lint ok. typecheck ok. "
    "214 tests passed, 0 failed, 3 skipped. p99 latency 210 ms. deployed to "
    "staging at 14:41:55. Build #812 is green. Tortoise ships memory "
    "re-injection.")


def _containment_edges(sdk) -> set[tuple[str, str]]:
    edges = sdk._get_proj().g.ro_query(
        "MATCH (a:Object)-[r]->(b:Object) "
        "WHERE r.hasPart IS NOT NULL OR type(r) IN ['hasPart','contains'] "
        "RETURN type(r), a.name, b.name").result_set
    return {(row[1], row[2]) for row in edges}


HARBOR_ENTITIES = [
    {"name": "Harbor", "kind": "product-strategy:product"},
    {"name": "Quickstart", "kind": "product-strategy:feature"},
]

MENTION_ONLY_TEXT = (
    "Harbor and Quickstart were both mentioned. Harbor is the catalog "
    "product. Quickstart does fast start.")


def _mention_only_embed(relations: list[dict] | None = None) -> dict:
    return {
        "entities": [dict(e) for e in HARBOR_ENTITIES],
        "events": [],
        "points": [
            {"content": "Harbor and Quickstart were both mentioned.",
             "pointKind": "statement", "about_entities": ["Harbor"],
             "quote": "Harbor and Quickstart were both mentioned."},
            {"content": "Harbor is the catalog product.",
             "pointKind": "statement", "about_entities": ["Harbor"],
             "quote": "Harbor is the catalog product."},
            {"content": "Quickstart does fast start.",
             "pointKind": "statement", "about_entities": ["Quickstart"],
             "quote": "Quickstart does fast start."},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": list(relations or []),
    }


def _single_sentence_embed(sentence: str,
                           relations: list[dict]) -> dict:
    return {
        "entities": [dict(e) for e in HARBOR_ENTITIES],
        "events": [],
        "points": [
            {"content": sentence, "pointKind": "statement",
             "about_entities": ["Quickstart"], "quote": sentence},
            {"content": "Harbor is the catalog product.",
             "pointKind": "statement", "about_entities": ["Harbor"],
             "quote": "Harbor is the catalog product."},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": relations,
    }


def _two_product_embed(relations: list[dict],
                       grounded: bool = False) -> dict:
    points = [
        {"content": "ProductA is a product.", "pointKind": "statement",
         "about_entities": ["ProductA"], "quote": "ProductA is a product."},
        {"content": ("ProductB contains FeatureX." if grounded
                     else "ProductB is a product."),
         "pointKind": "statement",
         "about_entities": ["FeatureX" if grounded else "ProductB"],
         "quote": ("ProductB contains FeatureX." if grounded
                   else "ProductB is a product.")},
        {"content": "FeatureX does fast start.", "pointKind": "statement",
         "about_entities": ["FeatureX"],
         "quote": "FeatureX does fast start."},
    ]
    return {
        "entities": [
            {"name": "ProductA", "kind": "product-strategy:product"},
            {"name": "ProductB", "kind": "product-strategy:product"},
            {"name": "FeatureX", "kind": "product-strategy:feature"},
        ],
        "events": [], "points": points,
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": relations,
    }


def _capture_with(sdk, monkeypatch, embed,
                  conversation: list[dict] | None = None):
    import tortoise.sdk as sdk_mod
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _fake_model(embed))
    return sdk._capture_session(
        conversation
        or [{"role": "user", "content": "Tortoise ships memory re-injection."}])


def test_the_parent_edge_is_written_when_the_story_states_it(sdk, monkeypatch):
    """⛔ Stage 3 end to end: the narrative states the two entities TOGETHER; the
    model emitted **no** relation. The type-dispatched search finds the declared
    `product ⊃ feature` containment and the edge reaches the graph, in the
    declaration's orientation."""
    embed = {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "memory re-injection",
             "kind": "product-strategy:feature"},
        ],
        "events": [],
        "points": [{"content": "Tortoise ships a capability called memory "
                               "re-injection.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise", "memory re-injection"],
                    "quote": "Tortoise ships memory re-injection."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],       # ⛔ the model stated NO relation
    }
    res = _capture_with(sdk, monkeypatch, embed)
    assert res.get("errors") == [], res.get("errors")
    proj = sdk._get_proj()
    edges = proj.g.ro_query(
        "MATCH (a:Object)-[r]->(b:Object) "
        "WHERE r.hasPart IS NOT NULL OR type(r) IN ['hasPart','contains'] "
        "RETURN type(r), a.name, b.name").result_set
    written = {(row[1], row[2]) for row in edges}
    assert ("Tortoise", "memory re-injection") in written, (written, res)
    assert ("memory re-injection", "Tortoise") not in written, written
    # …and the record says which rung decided it.
    dispatch = res["connection_dispatch"]
    assert dispatch["stats"]["entities"] == 2
    assert dispatch["stats"]["families"]["part_of"] == 1
    part_of = [d for d in dispatch["decisions"] if d["family"] == "part_of"]
    assert part_of and part_of[0]["band"] == "band"


def test_live_capture_threads_source_turns_to_connection_dispatch(sdk, monkeypatch):
    """The live extractor must hand `dispatch_connections` the verbatim source
    turns from `edus`; without that kwarg the passage grounding is disabled."""
    import tortoise.connection_dispatch as connection_dispatch

    seen: dict = {}
    real = connection_dispatch.dispatch_connections

    def spy(embed_list, **kwargs):
        seen["source_turns"] = kwargs.get("source_turns")
        return real(embed_list, **kwargs)

    monkeypatch.setattr(connection_dispatch, "dispatch_connections", spy)
    embed = {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "memory re-injection",
             "kind": "product-strategy:feature"},
        ],
        "events": [],
        "points": [{"content": "Tortoise ships a capability called memory "
                               "re-injection.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise", "memory re-injection"],
                    "quote": "Tortoise ships memory re-injection."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed)
    assert res.get("errors") == [], res.get("errors")
    turns = seen.get("source_turns")
    assert turns, "dispatch_connections received no source_turns"
    assert any("Tortoise ships memory re-injection." in t for t in turns), turns


def test_a_build_log_mention_does_not_become_a_node(sdk, monkeypatch):
    """⛔ Stage 4 end to end: a mention typed into no declared kind stays
    EVIDENCE. The real entity beside it still lands, so the capture is not
    lost."""
    embed = {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "build #812", "kind": "Object"},
            {"name": "TICKET-4471", "kind": "other"},
        ],
        "events": [],
        "points": [{"content": "Tortoise's build #812 is green; TICKET-4471 "
                               "queued.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise", "build #812",
                                       "TICKET-4471"],
                    "quote": "build #812 started 14:32:07. TICKET-4471 queued."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": BUILD_LOG}])
    assert res.get("errors") == [], res.get("errors")
    proj = sdk._get_proj()
    names = {r[0] for r in proj.g.ro_query(
        "MATCH (n:Object) RETURN n.name").result_set}
    assert "Tortoise" in names, names
    assert "build #812" not in names, names
    assert "TICKET-4471" not in names, names
    admission = res["admission"]
    assert admission["applied"] is True
    # Only the ENTITY layer's demotions are named here; the claim layer's are
    # asserted below.
    demoted = {e["name"] for e in admission["demoted"]
               if e["section"] == "entities"}
    assert demoted == {"build #812", "TICKET-4471"}, admission["demoted"]
    evidence = next(e for e in admission["demoted"] if e["name"] == "build #812")
    assert evidence["quote"].startswith("build #812 started 14:32:07")
    assert evidence["source"], "a demoted record carries its source"
    assert evidence["supports"], "a demoted record says what it supports"
    # ⛔ #15710: the build-log status line is standalone telemetry, so it does
    # not mint a `Point` either — the raw text remains in Source.
    assert admission["stats"]["standalone_minutiae_points"] == 1, admission
    assert res["stats"]["admission_points_demoted"] == 1, res["stats"]
    # Nothing from the claim layer reaches the payload: the demoted point is not
    # minted. (`MATCH (p:Point)` would also find the capture's own Source turn,
    # which is the raw text the owner ruling says the telemetry belongs in.)
    assert admission["admitted_points"] == [], admission["admitted_points"]
    assert any(e.get("section") == "points" and
               e.get("verdict") == "standalone_minutiae"
               for e in admission["demoted"]), admission["demoted"]


def test_the_capture_returns_the_alias_surface_it_folded(sdk, monkeypatch):
    """#15708: the folded spelling reaches the WRITE path, and stays there.

    Two spellings of one entity land as ONE node — and the loser is carried on
    the capture result so the writer can persist it as an alias. That surface
    existing is the `T-alias` fix: `rename_map` alone was a DROP, and `#14922`
    measured the consequence as an unaddressable `Acme Corp` after the fold.

    ⛔ And the SECOND half is the over-prune guard: the same spelling typed a
    second time under an undeclared kind (`Object`) is demoted, but the name IS
    materialised under its declared kind — so the alias must survive, and the
    `in folded` assertion above is its discriminator (an over-prune leaves the
    surviving node with no alias at all).
    ⚠️ An earlier revision also asserted, on the graph, that no `Object` was
    named `Tortoise`. That cannot vary under any mutation of this diff — a node
    name is written from the payload, which the alias path never touches — so it
    graded nothing and is deleted rather than kept as a non-discriminating row.
    The guard also has a direct arm on the production prune in
    `tests/test_15708_entity_aliases.py`
    (`test_a_demoted_mention_never_becomes_a_durable_alias`), which is the grain
    that can pin the kept-vs-demoted subtraction itself.
    """
    embed = {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "Tortoise Corp", "kind": "product-strategy:product"},
            # Same spelling, undeclared layer label: demoted as `not_typed`,
            # while the product-typed row above is admitted.
            {"name": "Tortoise", "kind": "Object"},
        ],
        "events": [],
        "points": [{"content": "Tortoise Corp ships re-injection.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise Corp"],
                    "quote": "Tortoise Corp ships re-injection."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": "Tortoise Corp ships."}])
    assert res.get("errors") == [], res.get("errors")
    # Asserted on the GRAPH, not on an intermediate surface: the whole chain
    # (Stage 1 fold → admission prune → D3 → write) has to agree for this to
    # hold, and the graph is where the addressability actually lives.
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Object) RETURN n.name, n.aliases").result_set
    folded = {alias for _name, aliases in rows
              for alias in (aliases or ()) if isinstance(alias, str)}
    assert "Tortoise" in folded, (
        f"the folded spelling was not persisted as an alias on the surviving "
        f"node; graph rows={rows!r}")


def test_the_capture_records_what_the_two_stages_decided(sdk, monkeypatch):
    """The record is the truth (§2.0): both stages publish their decision surface
    on the capture result, and the run's stats carry the counts."""
    embed = {
        "entities": [{"name": "Tortoise", "kind": "product-strategy:product"},
                     {"name": "210 ms", "kind": "other"}],
        "events": [],
        "points": [{"content": "Tortoise p99 was 210 ms.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise", "210 ms"],
                    "quote": "p99 latency 210 ms."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": "Tortoise p99 was 210 ms."}])
    assert res.get("errors") == [], res.get("errors")
    for key in ("admission", "connection_dispatch"):
        assert key in res, key
    assert res["stats"]["admission_admitted"] == 1
    # ⛔ The receipt holds TWO rows — the `other`-typed entity and the point the
    # telemetry boundary dropped — so `admission_demoted` is 2. It published the
    # ENTITY count under that name until #15747's review: a capture that dropped a
    # claim reported 1, i.e. the number excluded the claim it had just dropped.
    assert res["stats"]["admission_demoted"] == 2
    assert res["stats"]["admission_entities_demoted"] == 1
    assert res["stats"]["admission_applied"] is True
    # Every decision type is reported, even the ones that found nothing.
    assert set(res["connection_dispatch"]["stats"]["bands"]) == {
        "part_of", "declared", "mitigation", "impl", "nand"}


def test_the_jev_rung_is_unarmed_by_default_and_armable(sdk, monkeypatch):
    """⛔ The capture path passes NO DECIDER unless `TORTOISE_S3_DISPATCH_JEV` is
    set, so the closed-choice rung is unarmed by default and an ambiguous decision
    the mechanical band cannot settle goes to the ESCALATE rung instead (`#15629`,
    ON by default) — or stays `held` on a box with no chat model. That is disclosed
    rather than implied: the rung that answered is on every decision record, and
    arming the Jev flag constructs the seam's decider without changing the
    capture's outcome when no credential resolves.

    ⛔ The suite disarms the escalate rung for every test
    (`tests/conftest.py::_no_ambient_dispatch_escalate`), so "no decider AND no
    escalate" is the state observed here; the ARMED default has its own arms in
    `test_15629_eval_mechanism_param.py`."""
    import tortoise.extractor_v2 as ev2

    assert ev2._s3_dispatch_jev_enabled() is False
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_JEV", "1")
    assert ev2._s3_dispatch_jev_enabled() is True

    embed = {
        "entities": [{"name": "Tortoise", "kind": "product-strategy:product"},
                     {"name": "memory re-injection",
                      "kind": "product-strategy:feature"}],
        "events": [],
        "points": [{"content": "Tortoise ships memory re-injection.",
                    "pointKind": "statement",
                    "about_entities": ["Tortoise", "memory re-injection"],
                    "quote": "Tortoise ships memory re-injection."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }
    res = _capture_with(sdk, monkeypatch, embed)
    assert res.get("errors") == [], res.get("errors")
    # The unambiguous decision is still the BAND's (one admissible predicate), so
    # arming the model rung costs nothing here — and the capture is unaffected.
    part_of = [d for d in res["connection_dispatch"]["decisions"]
               if d["family"] == "part_of"]
    assert part_of and part_of[0]["rung"] == "band"


def test_a_restored_entity_does_not_delete_the_claim_demotions(sdk, monkeypatch):
    """⛔ Two independent decisions share one receipt, and one must not erase the
    other. A `not_declared` entity that a surviving item references is RESTORED
    (Layer-1: `about_entities ⊆ entities`), while a claim demoted by grounding or
    the telemetry boundary stays in `demoted`. Rebuilding the whole list from the
    ENTITY rows would delete every point/event demotion on the way past — the
    receipt would then say the claim layer was clean on a capture that dropped a
    claim."""
    raw = ("Tortoise ships memory re-injection. The deploy artefact is built "
           "nightly. build #812 passed 214 tests.")
    embed = {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "memory re-injection",
             "kind": "product-strategy:feature"},
            # a NAMED kind no active pack declares → demoted, then RESTORED
            # because the surviving point below references it
            {"name": "deploy artefact", "kind": "deployAgent"},
        ],
        "events": [],
        "points": [
            {"content": "Tortoise ships memory re-injection.",
             "pointKind": "statement",
             "about_entities": ["Tortoise", "memory re-injection",
                                "deploy artefact"],
             "quote": "Tortoise ships memory re-injection."},
            # standalone telemetry → demoted by the #15710 boundary
            {"content": "build #812 passed 214 tests.",
             "pointKind": "statement",
             "about_entities": ["Tortoise"],
             "quote": "build #812 passed 214 tests."},
        ],
        # ⛔ The restored entity is a NODE this capture WRITES, so the hold must
        # not prune what names it. A demoted ENTITY row carries its own NAME as
        # `_full_content`, so building the claim-side block from every row put
        # `deploy artefact` in the held set and silently dropped the edges below —
        # the entity half of the hold is `_strip_names`, which excludes it.
        "operators": [{"src": "deploy artefact", "dst": "Tortoise",
                       "op_type": "IMPL"}],
        "chain_notes": [], "link_before_create": [],
        # A non-containment predicate keeps this fixture about admission's
        # entity restore: an unsupported `hasPart` proposal would now be
        # refused by the pre-stage-1 containment grounding gate.
        "relations": [{"src": "deploy artefact", "dst": "Tortoise",
                       "predicate": "dependsOn"}],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": raw}])
    assert res.get("errors") == [], res.get("errors")
    admission = res["admission"]
    assert admission["applied"] is True
    assert admission["stats"]["operators_dropped"] == 0, admission["stats"]
    assert admission["stats"]["relations_dropped"] == 0, admission["stats"]
    # ⛔ `admission_demoted` is the size of the RECEIPT (entity, point and event
    # rows); the entity count has its own name. Publishing the entity count under
    # the total's name reported a capture that dropped a claim as if it had not.
    assert res["stats"]["admission_demoted"] == 1, res["stats"]
    assert res["stats"]["admission_entities_demoted"] == 0, res["stats"]
    # the referenced named-kind entity is a NODE, not a demotion
    proj = sdk._get_proj()
    names = {r[0] for r in proj.g.ro_query(
        "MATCH (n:Object) RETURN n.name").result_set}
    assert "deploy artefact" in names, names
    assert (admission["stats"] or {}).get("restored_referenced") == 1, admission
    assert not any(e["name"] == "deploy artefact"
                   for e in admission["demoted"]), admission["demoted"]
    # …and the CLAIM demotion survived the entity restore
    claim_rows = [e for e in admission["demoted"]
                  if e.get("section") == "points"]
    assert len(claim_rows) == 1, admission["demoted"]
    assert claim_rows[0]["verdict"] == "standalone_minutiae", claim_rows[0]
    assert res["stats"]["admission_points_demoted"] == 1, res["stats"]
    assert res["relation_grounding"]["containment_proposals"] == 0


# ── #14910 Comment 25: model containment proposals need text evidence ──────


def test_mention_only_containment_proposal_is_refused_and_writes_nothing(
        sdk, monkeypatch):
    """Comment 25: a mention-only text + reversed `hasPart` proposal must not
    write `Harbor --hasPart--> Quickstart` (empty catalog), and dispatch must
    not invent a fallback edge either."""
    proposal = [{"src": "Quickstart", "dst": "Harbor",
                 "predicate": "hasPart"}]
    res = _capture_with(sdk, monkeypatch, _mention_only_embed(proposal),
                        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 1, rg
    assert rg["containment_kept"] == 0, rg
    assert rg["containment_refused"] == 1, rg
    refusal = rg["refused"][0]
    assert refusal["src"] == "Quickstart", refusal
    assert refusal["dst"] == "Harbor", refusal
    assert refusal["container"] == "Harbor", refusal
    assert refusal["part"] == "Quickstart", refusal
    assert "not containment evidence" in refusal["reason"], refusal
    assert res["stats"]["relation_grounding_refused"] == 1, res["stats"]
    assert any("Quickstart" in w and "Harbor" in w
               and "no anchored containment evidence" in w
               for w in res["warnings"]), res["warnings"]
    part_of = [d for d in res["connection_dispatch"]["decisions"]
               if d["family"] == "part_of"]
    assert all(d["band"] == "held" for d in part_of), part_of


def test_mention_only_proposal_in_recovered_relation_shapes_is_refused(
        sdk, monkeypatch):
    """`_assemble_relations` recovers a single mapping, a mapping-of-relations
    and a nested mapping item; the gate must judge the same expansions."""
    for relations in (
        {"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"},
        {"proposal": {"src": "Quickstart", "dst": "Harbor",
                      "predicate": "hasPart"}},
        [{"proposal": {"src": "Quickstart", "dst": "Harbor",
                       "predicate": "hasPart"}}],
    ):
        embed = _mention_only_embed()
        embed["relations"] = relations
        res = _capture_with(sdk, monkeypatch, embed,
                            [{"role": "user", "content": MENTION_ONLY_TEXT}])
        # The gap-fill / S4 mock echoes the same malformed section, so its own
        # shape diagnostic is expected; no other error may appear.
        assert [e for e in (res.get("errors") or ())
                if "output malformed section 'relations'" not in e] == [], (
            res.get("errors"))
        assert res["relation_grounding"]["containment_refused"] == 1, (
            relations, res["relation_grounding"])
        assert _containment_edges(sdk) == set()


def test_non_containment_predicate_over_hierarchy_kinds_is_gated(sdk, monkeypatch):
    """A non-containment predicate cannot bypass the gate by riding a declared
    containment HIERARCHY pair: `plan_relation_edges` re-predicates ANY verb on
    `product -> feature` to `hasPart`, so mention-only prose must refuse it."""
    proposal = [{"src": "Harbor", "dst": "Quickstart",
                 "predicate": "dependsOn"}]
    res = _capture_with(sdk, monkeypatch, _mention_only_embed(proposal),
                        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 1, rg
    assert rg["containment_refused"] == 1, rg
    assert rg["containment_kept"] == 0, rg
    assert "not containment evidence" in rg["refused"][0]["reason"], rg
    assert res["stats"]["relation_grounding_refused"] == 1, res["stats"]


def test_grounded_non_containment_predicate_over_hierarchy_kinds_is_kept(
        sdk, monkeypatch):
    """The mirrored positive: a grounded containment sentence keeps the
    hierarchy-pair proposal, which lands the declared `hasPart` edge."""
    embed = _single_sentence_embed(
        "Harbor contains Quickstart.",
        [{"src": "Harbor", "dst": "Quickstart", "predicate": "related"}])
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user",
                          "content": "Harbor contains Quickstart. "
                                     "Harbor is the catalog product."}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == {("Harbor", "Quickstart")}
    rg = res["relation_grounding"]
    assert rg["containment_kept"] == 1, rg
    assert rg["containment_refused"] == 0, rg


def test_non_has_part_semantics_reversed_proposal_matches_writer_orientation(
        sdk, monkeypatch, tmp_path):
    """Under #17016, `product-strategy:product -> product-strategy:feature` is
    a declared `hasPart` pair, so `_declared_orientation` re-orients a reversed
    proposal unconditionally even with `semantics='related'`; undeclared
    `pm:card -> pm:sprint` with `semantics='related'` still skips
    `_containment_orientation`, judging the stated direction `card -> Sprint 14`."""
    flipped_sentence = "Quickstart contains Harbor."
    flipped = _capture_with(
        sdk, monkeypatch,
        _single_sentence_embed(
            flipped_sentence,
            [{"src": "Quickstart", "dst": "Harbor",
              "predicate": "hasPart", "semantics": "related"}]),
        [{"role": "user", "content": flipped_sentence
          + " Harbor is the catalog product."}])
    assert flipped.get("errors") == [], flipped.get("errors")
    frg = flipped["relation_grounding"]
    assert frg["containment_proposals"] == 1, frg
    assert frg["containment_refused"] == 1, frg
    assert frg["containment_kept"] == 0, frg
    assert ("Harbor", "Quickstart") not in _containment_edges(sdk)

    from tortoise.sdk import TortoiseSDK

    stated_sdk = TortoiseSDK(db_path=str(tmp_path / "stated.db"))
    stated_sentence = "Harbor contains Quickstart."
    stated = _capture_with(
        stated_sdk, monkeypatch,
        _single_sentence_embed(
            stated_sentence,
            [{"src": "Quickstart", "dst": "Harbor",
              "predicate": "hasPart", "semantics": "related"}]),
        [{"role": "user", "content": stated_sentence
          + " Harbor is the catalog product."}])
    assert stated.get("errors") == [], stated.get("errors")
    srg = stated["relation_grounding"]
    assert srg["containment_proposals"] == 1, srg
    assert srg["containment_kept"] == 1, srg
    assert srg["containment_refused"] == 0, srg
    assert _containment_edges(stated_sdk) == {("Harbor", "Quickstart")}

    # Undeclared containment reversal (`pm:card -> pm:sprint`, `hasPart`,
    # `semantics='related'`) skips `_containment_orientation`, so the stated
    # direction `card -> Sprint 14` is judged.
    undecl_sdk = TortoiseSDK(db_path=str(tmp_path / "undecl.db"))
    undecl_sentence = "Sprint 14 contains card."
    undecl_embed = {
        "entities": [
            {"name": "Sprint 14", "kind": "pm:sprint"},
            {"name": "card", "kind": "pm:card"},
        ],
        "events": [],
        "points": [
            {"content": undecl_sentence, "pointKind": "statement",
             "about_entities": ["Sprint 14", "card"],
             "quote": undecl_sentence},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [{"src": "card", "dst": "Sprint 14",
                       "predicate": "hasPart", "semantics": "related"}],
    }
    undecl = _capture_with(
        undecl_sdk, monkeypatch, undecl_embed,
        [{"role": "user", "content": undecl_sentence}])
    assert undecl.get("errors") == [], undecl.get("errors")
    urg = undecl["relation_grounding"]
    assert urg["containment_proposals"] == 1, urg
    assert urg["containment_refused"] == 1, urg
    assert urg["containment_kept"] == 0, urg


def test_malformed_relations_are_not_counted_as_containment_proposals(
        sdk, monkeypatch):
    """Rows `_assemble_relations` drops for shape or an undeclared predicate
    are not containment candidates and must not inflate the refusal receipt."""
    proposal = [
        {"src": "", "dst": "Harbor", "predicate": "hasPart"},
        {"src": "Quickstart", "dst": "", "predicate": "hasPart"},
        {"src": "Quickstart", "dst": "Harbor", "predicate": "bogusHasPart"},
    ]
    res = _capture_with(sdk, monkeypatch, _mention_only_embed(proposal),
                        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 0, rg
    assert rg["containment_refused"] == 0, rg
    assert rg["refused"] == [], rg
    assert _containment_edges(sdk) == set()


def test_store_only_hierarchy_endpoint_is_gated(sdk, monkeypatch):
    """Finding 1 fail-open: an existing product container is NOT re-emitted, so
    its kind is known only from the #15701 store rows the writer resolves
    against. A mention-only `dependsOn` proposal over the store-resolved
    `product -> feature` pair still rides the hierarchy arm, so it must be
    containment-class and refused — no ungrounded `hasPart` edge written."""
    sdk.create_entity("object", "Harbor",
                      objectKind="product-strategy:product")
    embed = {
        "entities": [
            {"name": "Quickstart", "kind": "product-strategy:feature"},
        ],
        "events": [],
        "points": [
            {"content": "Harbor and Quickstart were both mentioned.",
             "pointKind": "statement", "about_entities": ["Quickstart"],
             "quote": "Harbor and Quickstart were both mentioned."},
            {"content": "Quickstart does fast start.",
             "pointKind": "statement", "about_entities": ["Quickstart"],
             "quote": "Quickstart does fast start."},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [
            {"src": "Harbor", "dst": "Quickstart",
             "predicate": "dependsOn"},
        ],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 1, rg
    assert rg["containment_refused"] == 1, rg
    assert rg["containment_kept"] == 0, rg
    assert "not containment evidence" in rg["refused"][0]["reason"], rg
    assert res["stats"]["relation_grounding_refused"] == 1, res["stats"]


def test_store_only_hierarchy_endpoint_is_gated_when_in_batch_container_is_demoted(
        sdk, monkeypatch):
    """P2 (#16924): the pre-admission containment gate's store-kind read must
    not be blinded by a container-kind entity that admission later demotes.

    The batch holds `The Harbor` (product), absent from the source and
    therefore demoted by admission; `Harbor` is a store-only product. Both
    in-batch suppressions of the filtered pre-admission read engage on it: its
    `product` kind is in `present_kinds` (skipping the read) and its normalized
    name is in `batch_folds` (excluding the stored `Harbor` row); the
    post-admission re-read returns `Harbor` for the writer. The gate must still
    resolve `Harbor` from the store so the ungrounded `dependsOn` proposal over
    `product -> feature` is refused instead of being re-predicated to `hasPart`
    by the writer."""
    sdk.create_entity("object", "Harbor",
                      objectKind="product-strategy:product")
    embed = {
        "entities": [
            {"name": "Quickstart", "kind": "product-strategy:feature"},
            # Container-kind entity absent from the source -> admission demotes it.
            {"name": "The Harbor", "kind": "product-strategy:product"},
        ],
        "events": [],
        "points": [
            {"content": "Harbor and Quickstart were both mentioned.",
             "pointKind": "statement", "about_entities": ["Quickstart"],
             "quote": "Harbor and Quickstart were both mentioned."},
            {"content": "Quickstart does fast start.",
             "pointKind": "statement", "about_entities": ["Quickstart"],
             "quote": "Quickstart does fast start."},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [
            {"src": "Harbor", "dst": "Quickstart",
             "predicate": "dependsOn"},
        ],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": "Quickstart does fast start."}])
    assert res.get("errors") == [], res.get("errors")
    demoted = {e["name"] for e in res["admission"]["demoted"]
               if e.get("section") == "entities"}
    # S3 article-folding (#17487) resolves "The Harbor" -> "Harbor" before
    # admission demotes the ungrounded in-batch container.
    assert demoted & {"The Harbor", "Harbor"}, res["admission"]["demoted"]
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 1, rg
    assert rg["containment_refused"] == 1, rg
    assert rg["containment_kept"] == 0, rg
    assert "not containment evidence" in rg["refused"][0]["reason"], rg
    assert res["stats"]["relation_grounding_refused"] == 1, res["stats"]


def test_grounded_reversed_proposal_with_store_only_container_is_kept(
        sdk, monkeypatch):
    """Finding 1 mirror: a grounded proposal spelling the reversed direction
    against a store-only container must orient from the store kind the writer
    uses (container=Harbor, part=Quickstart) and write `Harbor --hasPart-->
    Quickstart`."""
    sdk.create_entity("object", "Harbor",
                      objectKind="product-strategy:product")
    sentence = "Harbor contains Quickstart."
    embed = {
        "entities": [
            {"name": "Quickstart", "kind": "product-strategy:feature"},
        ],
        "events": [],
        "points": [
            {"content": sentence, "pointKind": "statement",
             "about_entities": ["Quickstart"], "quote": sentence},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [
            {"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"},
        ],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": sentence}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == {("Harbor", "Quickstart")}
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 1, rg
    assert rg["containment_kept"] == 1, rg
    assert rg["containment_refused"] == 0, rg


def test_stage3_store_parent_survives_admission_demoting_the_only_container(
        sdk, monkeypatch):
    """P2 regression: stage 3's `#15701` store read must use POST-ADMISSION
    entities, not the pre-admission list hoisted for the containment gate.

    The batch's only container-kind entity is `Tortoise`, which is absent from
    the source and therefore DEMOTED by admission (`ungrounded_entity`). Before
    the fix the hoisted read saw its product kind in `present_kinds` (so
    `wanted` was empty, `ran: False`) and its name in `batch_folds` (so the
    stored `Tortoise` row was excluded as in-batch) — silently losing the
    cross-document parent link. The stored container must still be read,
    offered as the closed-choice parent, and resolved by `execute_embed` (the
    matching `store_entities` entry)."""
    import tortoise.llm_choice as llm_choice

    stored = sdk.create_entity(
        "object", "Tortoise",
        objectKind="product-strategy:product")
    stored_id = stored["node"]["id"]
    source = "hot-region compaction keeps reads fast."
    embed = {
        "entities": [
            {"name": "hot-region compaction",
             "kind": "product-strategy:feature"},
            # only container-kind entity in the batch — not in the source, so
            # admission demotes it as ungrounded_entity.
            {"name": "Tortoise", "kind": "product-strategy:product"},
        ],
        "events": [],
        "points": [{
            "content": source,
            "pointKind": "statement",
            "about_entities": ["hot-region compaction"],
            "quote": source,
        }],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }

    offered: list[list[str]] = []

    def fake_as_escalate(model=None, *, model_id_override=None, stats=None):
        def escalate(item_id: str, text: str, offered_labels):
            offered.append(list(offered_labels))
            if "Tortoise" in offered_labels:
                return "Tortoise"
            return None
        return escalate

    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "1")
    monkeypatch.setattr(llm_choice, "as_escalate", fake_as_escalate)
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": source}])
    assert res.get("errors") == [], res.get("errors")
    demoted = {e["name"] for e in res["admission"]["demoted"]
               if e.get("section") == "entities"}
    assert "Tortoise" in demoted, res["admission"]["demoted"]
    assert any(call and "Tortoise" in call for call in offered), offered
    cd_stats = res["connection_dispatch"]["stats"]
    assert cd_stats["store_parent_read"]["ran"] is True, cd_stats
    assert cd_stats["store_parents_used"] == [
        {"name": "Tortoise", "id": stored_id}], cd_stats
    # The edge is written only when `execute_embed` received the same
    # `_store_parents` rows as its `store_entities` map — otherwise
    # `_assemble_relations` drops `Tortoise` as an endpoint this emission did
    # not produce.
    assert _containment_edges(sdk) == {("Tortoise", "hot-region compaction")}


def test_reversed_non_containment_relation_over_hierarchy_kinds_is_not_gated(
        sdk, monkeypatch):
    """Finding 2: a stated non-containment relation over the REVERSED hierarchy
    pair (feature -> product) is never re-predicated by the writer's hierarchy
    arm, so the gate must not classify it containment-class or refuse it."""
    sentence = "Quickstart relates to Harbor."
    embed = _single_sentence_embed(
        sentence,
        [{"src": "Quickstart", "dst": "Harbor", "predicate": "related"}])
    res = _capture_with(
        sdk, monkeypatch, embed,
        [{"role": "user",
          "content": sentence + " Harbor is the catalog product."}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 0, rg
    assert rg["containment_refused"] == 0, rg


def test_mention_only_proposal_is_refused_with_preseeded_catalog(sdk, monkeypatch):
    """The same refusal holds when both endpoints already exist in the graph."""
    sdk.create_entity("object", "Harbor",
                      objectKind="product-strategy:product")
    sdk.create_entity("object", "Quickstart",
                      objectKind="product-strategy:feature")
    res = _capture_with(
        sdk, monkeypatch,
        _mention_only_embed([{"src": "Quickstart", "dst": "Harbor",
                              "predicate": "hasPart"}]),
        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    assert res["relation_grounding"]["containment_refused"] == 1


def test_explicit_and_implied_containment_positives_are_kept(
        sdk, monkeypatch, tmp_path):
    """Explicit and clearly-implied containment statements are kept even when
    the model proposed the reversed spelling."""
    raw = "Harbor contains Quickstart. Harbor is the catalog product."
    embed = _single_sentence_embed(
        "Harbor contains Quickstart.",
        [{"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"}])
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": raw}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == {("Harbor", "Quickstart")}
    rg = res["relation_grounding"]
    assert rg["containment_kept"] == 1, rg
    assert rg["containment_refused"] == 0, rg
    assert res["stats"]["relation_grounding_refused"] == 0

    # A clearly-implied possessive positive still writes its declared edge.
    from tortoise.sdk import TortoiseSDK
    login_sdk = TortoiseSDK(db_path=str(tmp_path / "login.db"))
    login_raw = "Product Y has a login feature."
    login_embed = {
        "entities": [
            {"name": "Product Y", "kind": "core:Product"},
            {"name": "login", "kind": "product-strategy:feature"},
        ],
        "events": [],
        "points": [
            {"content": "Product Y has a login feature.",
             "pointKind": "statement",
             "about_entities": ["Product Y", "login"],
             "quote": "Product Y has a login feature."},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [{"src": "Product Y", "dst": "login",
                       "predicate": "hasPart"}],
    }
    res2 = _capture_with(login_sdk, monkeypatch, login_embed,
                         [{"role": "user", "content": login_raw}])
    assert res2.get("errors") == [], res2.get("errors")
    assert _containment_edges(login_sdk) == {("Product Y", "login")}
    assert res2["relation_grounding"]["containment_kept"] == 1


@pytest.mark.parametrize("sentence", [
    "Harbor does not contain Quickstart.",
    "Quickstart is not part of Harbor.",
    "Quickstart includes search and export.",
    "Quickstart contains Harbor.",
    "Harbor includes search and export, unlike Quickstart.",
    "If Harbor contains Quickstart, then it is a product.",
])
def test_negated_contrastive_or_inverse_proposals_are_refused(
        sdk, monkeypatch, sentence):
    """Negated / contrastive / inverse prose stays held even when the model
    proposes the containment in both directions."""
    raw = f"{sentence} Harbor is the catalog product."
    embed = _single_sentence_embed(sentence, [
        {"src": "Quickstart", "dst": "Harbor", "predicate": "hasPart"},
        {"src": "Harbor", "dst": "Quickstart", "predicate": "hasPart"},
    ])
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": raw}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    rg = res["relation_grounding"]
    assert rg["containment_proposals"] == 2, rg
    assert rg["containment_refused"] == 2, rg


def test_two_products_one_feature_unsupported_proposal_is_not_attached(
        sdk, monkeypatch, tmp_path):
    """A feature under two candidate products is not attached by proposals
    alone; a grounded sentence attaches ONLY the product it names."""
    raw = ("ProductA is a product. ProductB is a product. "
           "FeatureX does fast start.")
    both = [
        {"src": "ProductA", "dst": "FeatureX", "predicate": "hasPart"},
        {"src": "ProductB", "dst": "FeatureX", "predicate": "hasPart"},
    ]
    res = _capture_with(sdk, monkeypatch, _two_product_embed(both),
                        [{"role": "user", "content": raw}])
    assert res.get("errors") == [], res.get("errors")
    assert _containment_edges(sdk) == set()
    assert res["relation_grounding"]["containment_refused"] == 2

    from tortoise.sdk import TortoiseSDK
    sdk2 = TortoiseSDK(db_path=str(tmp_path / "two.db"))
    raw2 = ("ProductA is a product. ProductB contains FeatureX. "
            "FeatureX does fast start.")
    res2 = _capture_with(sdk2, monkeypatch, _two_product_embed(both, True),
                         [{"role": "user", "content": raw2}])
    assert res2.get("errors") == [], res2.get("errors")
    assert _containment_edges(sdk2) == {("ProductB", "FeatureX")}
    rg2 = res2["relation_grounding"]
    assert rg2["containment_kept"] == 1, rg2
    assert rg2["containment_refused"] == 1, rg2


def test_non_containment_relation_survives_and_grounding_is_idempotent(
        tmp_path, monkeypatch):
    """Non-containment relations pass the gate untouched; repeat capture and a
    local event-log rebuild preserve the same containment outcome."""
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events.jsonl"
    sdk = TortoiseSDK(db_path=str(tmp_path / "journal.db"),
                      event_log_path=str(events))
    raw = "checkout api and checkout database were both mentioned."
    embed = {
        "entities": [
            {"name": "checkout api", "kind": "dev:api"},
            {"name": "checkout database", "kind": "dev:database"},
        ],
        "events": [],
        "points": [
            {"content": raw, "pointKind": "statement",
             "about_entities": ["checkout api"], "quote": raw},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [{"src": "checkout api", "dst": "checkout database",
                       "predicate": "dependsOn"}],
    }
    res = _capture_with(sdk, monkeypatch, embed,
                        [{"role": "user", "content": raw}])
    assert res.get("errors") == [], res.get("errors")
    rg = res["relation_grounding"]
    assert rg["applied"] is True, rg
    assert rg["containment_proposals"] == 0, rg
    assert rg["containment_refused"] == 0, rg
    assert _containment_edges(sdk) == set()
    # `dependsOn` (dev:api -> dev:database) rides the coherence operator carrier
    # (`packs/dev/manifest.yaml`, #16833), not a bare direct Object->Object edge.
    _depends_query = (
        "MATCH (a:Object)-[:INPUT]->(op:Point {op_type: 'coherence', label: 'dependsOn'})"
        "-[:IMPL]->(b:Object) "
        "WHERE a.id <> b.id "
        "RETURN op.op_type, a.name, b.name"
    )
    rows = sdk._get_proj().g.ro_query(_depends_query).result_set
    assert any(row[1] == "checkout api" and row[2] == "checkout database"
               for row in rows), rows
    report = sdk._get_proj().rebuild_all(str(tmp_path),
                                         confirm_destructive=True)
    assert report.get("corrupt_lines") == 0, report
    rows_after = sdk._get_proj().g.ro_query(_depends_query).result_set
    assert any(row[1] == "checkout api" and row[2] == "checkout database"
               for row in rows_after), rows_after

    # Repeat capture + rebuild for the mention-only refusal: zero containment
    # edges before and after, refusal recorded on the repeat.
    first = _capture_with(
        sdk, monkeypatch, _mention_only_embed(
            [{"src": "Quickstart", "dst": "Harbor",
              "predicate": "hasPart"}]),
        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert first["relation_grounding"]["containment_refused"] == 1
    repeat = _capture_with(
        sdk, monkeypatch,
        _mention_only_embed([{"src": "Quickstart", "dst": "Harbor",
                              "predicate": "hasPart"}]),
        [{"role": "user", "content": MENTION_ONLY_TEXT}])
    assert repeat["relation_grounding"]["containment_refused"] == 1
    assert _containment_edges(sdk) == set()
    sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
    assert _containment_edges(sdk) == set()
