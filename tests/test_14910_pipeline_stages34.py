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
        "relations": [{"src": "deploy artefact", "dst": "Tortoise",
                       "predicate": "hasPart"}],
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
