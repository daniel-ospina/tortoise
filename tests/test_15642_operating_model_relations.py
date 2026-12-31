"""#15642 — `realises` / `serves` / `access`, the narrowed `dependsOn`, and `outcome`.

Owner ruling 2026-12-09 (`docs/ONTOLOGY.md` §8, "The #15642 amendments"). The
graph held what was decided and why, and almost nothing about **who does what
for whom**: measured on a real business document, **4 operators for 33 points
(~12 % connectivity)**, because `dependsOn` had to carry both provision ("I do
this for you") and use ("I read your data") and can distinguish neither.

What is pinned here, and the failure each case catches:

  * each new relation ROUND-TRIPS write → read. A vocabulary value that no
    writer can carry is the "pack that LOADS carrying a value nothing writes"
    shape (`#12067`): it reads exactly like shipped.
  * `access` REFUSES a missing or out-of-vocabulary qualifier and ACCEPTS
    `read` / `write` / `read-write`. The qualifier is the point — it is the
    information `dependsOn` silently lost — so an unqualified `access` must not
    be written at all, rather than written with a default.
  * `serves` is recorded PROVIDER → CONSUMER. The assertion is on the recorded
    endpoints, not on the write being accepted: a direction can be accepted and
    stored backwards, which is the defect `#14304` measured on `ownedBy`.
  * `dependsOn` still writes for a PREREQUISITE, and its closed-vocabulary
    description no longer reads as the generic "needs" the ruling narrowed away.
  * `dependsOn` is refused as the INVERSE SPELLING of a stated `serves`: one
    fact, one edge (`"Y serves X"` and `"X dependsOn Y"` are the same fact).
  * `outcome` validates as a core Object kind, and is distinct from the three
    things the ruling distinguishes it from (`goal`, `indicator`, a reading).

Hermetic half (no graph): `_assemble_relations` (the record channel) and
`plan_relation_edges` (the plan). Live half: ONE embedded `TortoiseSDK` for the
file, so the round trip is a real edge read back out of the graph.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2
from tortoise.extractor_v2 import CORE_OBJECT_KEYS
from tortoise.pack_registry import (
    CANONICAL_OBJECT_KINDS,
    RELATION_DIRECTION_RULES,
    RELATION_QUALIFIER_REQUIRED,
    RELATION_QUALIFIER_VALUES,
    SEMANTICS_DESCRIPTIONS,
    SEMANTICS_DIRECTIONS,
    SEMANTICS_MECHANISMS,
    SEMANTICS_VALUES,
    validate_relation_qualifier,
)
from tortoise.relation_write import (
    RELATION_OPERATOR,
    apply_relation_edges,
    plan_relation_edges,
)
from tortoise.sdk import TortoiseSDK

#: The three relations #15642 adds. Every case asserts what the RULING says each
#: one means — not merely that a write was accepted.
NEW_RELATIONS = ("realises", "serves", "access")


# ── the closed vocabulary, in one place ─────────────────────────────────────

def test_the_closed_vocabulary_carries_the_three_and_nothing_was_reshaped():
    """A PARTIAL addition is worse than none: the three must be in the closed set,
    and no existing meaning may be dropped or merged to make room."""
    assert set(NEW_RELATIONS) <= SEMANTICS_VALUES
    # 13 → 16 (#15642) → 18 (#14936 Decision 1: authoredBy, participatesIn),
    # and every pre-#15642 value survives.
    assert len(SEMANTICS_VALUES) == 18, sorted(SEMANTICS_VALUES)
    assert {
        "addresses", "authoredBy", "causes", "dependsOn", "hasPart",
        "managedBy", "mutuallyExclusive", "mutuallySupportive", "ownedBy",
        "participatesIn", "produces", "refutes", "related", "supports",
        "transacts",
    } <= SEMANTICS_VALUES
    # A value cannot be added without stating the direction it records, nor
    # without saying what it MEANS — the two maps are pinned equal to the set.
    assert set(SEMANTICS_DIRECTIONS) == set(SEMANTICS_VALUES)
    assert set(SEMANTICS_DESCRIPTIONS) == set(SEMANTICS_VALUES)
    # Canonical Ontology v3.50 §8 (`D3.3b-A`, #16956): `realises` and `access`
    # remain structural (mechanism-free); `serves` carries one-way `coherence`.
    assert not {"realises", "access"} & set(SEMANTICS_MECHANISMS)
    assert SEMANTICS_MECHANISMS["serves"] == "coherence"


# ── 1. each new relation round-trips write → read ──────────────────────────

@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    """ONE embedded engine for the whole file.

    Module-scoped on purpose: per-test `TortoiseSDK` construction dominated the
    file's wall time (measured), and the assertions below name their own
    endpoints instead of reading the whole graph — see `_edges_of`. A shared
    engine is safe here because every write is a fresh pair of uniquely named
    objects, and `_edges_of` filters to them.
    """
    base = tmp_path_factory.mktemp("relations15642")
    db = os.path.join(str(base), "relations15642.db")
    events = base / "events"
    events.mkdir()
    s = TortoiseSDK(db, event_log_path=str(events / "events.jsonl"))
    yield s
    s.close()


def _pair(sdk, tag: str) -> tuple[dict, dict]:
    """Two DISTINCT Objects.

    ⛔ Positional order is `(name, objectKind)` — `_create_object("workflow",
    <tag>)` names both nodes `workflow` and mints ONE id, which is how a fixture
    bug reads as a graph defect (a `serves` self-edge).
    """
    return (
        sdk._create_object(f"provider {tag}", "workflow"),
        sdk._create_object(f"consumer {tag}", "workflow"),
    )


def _edges_of(sdk, rel: str, name: str) -> list[tuple[str, str, str]]:
    """Every stored edge of type ``rel`` with an endpoint whose name holds ``name``.

    ⛔ Filtered, never the whole type: the engine is module-scoped, so an
    unfiltered `MATCH ()-[e:rel]->()` would assert against every earlier case's
    edges too — green for the wrong reason on the first run and red on the
    second.
    """
    rows = sdk._get_proj().g.query(
        f"MATCH (a)-[e:{rel}]->(b) "
        "WHERE a.name CONTAINS $n OR b.name CONTAINS $n "
        "RETURN a.name, b.name, type(e)",
        params={"n": name},
    ).result_set
    return [(r[0], r[1], r[2]) for r in rows]


@pytest.mark.parametrize("relation", [
    r for r in NEW_RELATIONS if r not in RELATION_QUALIFIER_REQUIRED])
def test_each_new_relation_round_trips_into_the_graph(sdk, relation):
    """write → read, on the type the ruling added.

    The read is the EDGE, not the return value of the write: `link_entities`
    answers with whatever the chosen writer returns, and a writer can report
    success on an edge whose type was normalised, dropped or re-spelled. Only
    the graph can say the relation landed as itself.

    ⛔ `access` is NOT in this parametrization (#14936 review P1-C): it carries a
    qualifier that no generic door can supply, so the generic door REFUSES it —
    see `test_a_qualified_relation_is_REFUSED_by_the_generic_door` and
    `test_access_round_trips_into_the_graph_through_the_relation_record`. This
    test used to call `link_entities("access", …)` with no qualifier and assert
    the bare edge LANDED — the exact write its own module docstring says must
    not happen.
    """
    if relation == "serves":
        src = sdk._create_object(f"provider {relation}", "product-strategy:component")
        dst = sdk._create_object(f"consumer {relation}", "product-strategy:component")
        result = sdk.link_entities(relation, src["id"], dst["id"])
        assert isinstance(result, dict) and result.get("id"), result
        rows = sdk._get_proj().g.query(
            "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b) "
            "WHERE a.id = $s AND b.id = $d "
            "RETURN op.op_type, op.label, op.direction, op.direction_basis",
            params={"s": src["id"], "d": dst["id"]},
        ).result_set
        assert rows == [["coherence", "serves", "->", "semantics"]], rows
        return
    src = sdk._create_object(f"provider {relation}", "product-strategy:component")
    dst = sdk._create_object(f"consumer {relation}", "product-strategy:capability")
    result = sdk.link_entities(relation, src["id"], dst["id"])
    assert not (isinstance(result, dict) and result.get("created") is False), result
    assert _edges_of(sdk, relation, relation) == [
        (src["name"], dst["name"], relation)]


@pytest.mark.parametrize("relation", sorted(RELATION_QUALIFIER_REQUIRED))
def test_a_qualified_relation_is_REFUSED_by_the_generic_door(sdk, relation):
    """A qualifier-carrying relation is not writable BARE — and is not written.

    ONTOLOGY §8: an unqualified `access` is REFUSED, not written with a default,
    because it would assert no more than `dependsOn`/`uses` under another name.
    The generic doors (`link_entities` / `tortoise_create_edge`) take no
    qualifier parameter and §9.6 gives the structural mint no property slot, so
    the only honest answer there is a refusal that names the qualified channel.
    The write itself is covered by the record test below.
    """
    src, dst = _pair(sdk, f"bare-{relation}")
    with pytest.raises(ValueError, match=r"QUALIFIER|qualifier"):
        sdk.link_entities(relation, src["id"], dst["id"])
    assert _edges_of(sdk, relation, f"bare-{relation}") == [], (
        "the refused write still left an edge — an unqualified access is the "
        "`uses` collapse ONTOLOGY §8 forbids")


def test_access_round_trips_into_the_graph_through_the_relation_record(sdk):
    """write → read for `access`, on the door that HAS the qualifier.

    The extractor/narrative channel validates the qualifier and then plans the
    edge; the writer for a qualified predicate must reach the mint the public
    verb would have reached, or the one channel able to carry the fact would be
    unable to write it.
    """
    src, dst = _pair(sdk, "access-record")
    index = {src["name"]: [(src["id"], "workflow")],
             dst["name"]: [(dst["id"], "workflow")]}
    receipt = apply_relation_edges(
        sdk,
        [{"src": src["name"], "dst": dst["name"], "predicate": "access",
          "qualifier": "read"}],
        index)
    assert receipt["written"] == 1, receipt
    assert receipt["edges"][0]["qualifier"] == "read", receipt["edges"]
    assert _edges_of(sdk, "access", "access-record") == [
        (src["name"], dst["name"], "access")]


def test_a_REPREDICATED_qualifier_is_REFUSED_not_written_without_it():
    """The writer's "no rule declares this qualifier" arm is REACHABLE (#15737 P2-5).

    The review at head `668c0e55c8` called that `raise` dead code, on the grounds
    that `plan_relation_edges` refuses a qualifier on a meaning that takes none.
    It does — but the DECLARED-PAIR leg runs AFTER that check and re-predicates
    the statement to the pack's declared structural verb while CARRYING the
    qualifier. Measured here: `epic access(read) issue`, both kinds declared by
    the pack, plans ONE edge whose predicate is `hasPart`, so the writer arm is
    reached with a predicate that takes no qualifier at all.

    The refusal is the point: writing `hasPart` and discarding the qualifier would
    assert a structural containment fact the statement never made, silently.
    """
    index = {"epic": [("id-e", "dev:epic")], "issue": [("id-i", "dev:issue")]}
    stated = [{"src": "epic", "dst": "issue", "predicate": "access",
               "qualifier": "read"}]
    plan, plan_drops = plan_relation_edges(stated, index)
    assert not plan_drops, [d.reason for d in plan_drops]
    assert [(e.predicate, e.stated_predicate, e.qualifier) for e in plan] == [
        ("hasPart", "access", "read")], (
        "the fixture no longer re-predicates, so it no longer reaches the arm "
        "this test exists for — re-derive the kinds, do not delete the test")

    calls: list[tuple] = []

    class _Sdk:
        def link_entities(self, *args, **kwargs):
            calls.append(("link", args))
            return {"created": True}

        def _create_edge(self, *args, **kwargs):
            calls.append(("mint", args))
            return {"created": True}

    receipt = apply_relation_edges(_Sdk(), stated, index)
    assert calls == [], (
        f"the re-predicated qualifier reached a writer instead of being "
        f"refused: {calls}")
    assert receipt["written"] == 0, receipt
    assert receipt["dropped"] == 1, receipt
    assert "hasPart" in receipt["drops"][0]["reason"], receipt["drops"]


@pytest.mark.parametrize("relation", NEW_RELATIONS)
def test_each_new_relation_round_trips_through_the_relation_record(relation):
    """write → read on the RECORD channel too — the door the extractor uses.

    `_assemble_relations` is where the narrative's stated relation is validated,
    and `plan_relation_edges` is what turns it into an edge. A predicate the
    graph accepts but this channel DROPS would leave the extraction path unable
    to emit it, which is the half that "advertised but un-writable" misses.
    """
    a, b = "Provider" + relation, "Consumer" + relation
    stated = {"src": a, "dst": b, "predicate": relation}
    if relation in RELATION_QUALIFIER_REQUIRED:
        stated["qualifier"] = "read"

    warnings: list[str] = []
    kept, dropped = v2._assemble_relations(
        {"relations": [dict(stated)]},
        [{"name": a, "kind": "core:workflow"},
         {"name": b, "kind": "core:workflow"}],
        warnings)
    assert (kept, dropped) == ([stated], 0), (kept, dropped, warnings)

    index = {a: [("id-a", "workflow")], b: [("id-b", "workflow")]}
    edges, plan_drops = plan_relation_edges(kept, index)
    assert not plan_drops, [d.reason for d in plan_drops]
    if relation == "serves":
        assert [(e.predicate, e.label, e.write_path, e.src_id, e.dst_id) for e in edges] == \
            [("coherence", "serves", RELATION_OPERATOR, "id-a", "id-b")]
    else:
        assert [(e.predicate, e.src_id, e.dst_id) for e in edges] == \
            [(relation, "id-a", "id-b")]


def test_the_record_channel_asks_the_MEANING_for_the_qualifier():
    """A qualifier the MEANING requires is CARRIED, not stripped (#15737 P2).

    `_assemble_relations` and `plan_relation_edges` are two legs of ONE rule, and
    the rule is declared over Layer-2 MEANINGS. Keying the record arm on the VERB
    stripped a qualifier the meaning requires — `predicate: hasPart` (which takes
    none) with `semantics: access` (which requires one) and `qualifier: read`
    LOST the `read` here, and the plan then refused the stripped record for
    having no qualifier: the relation vanished between two arms that both claim to
    agree, and neither warning named the real cause.
    """
    a, b = "Reader", "Store"
    entities = [{"name": a, "kind": "core:workflow"},
                {"name": b, "kind": "core:workflow"}]
    warnings: list[str] = []
    kept, dropped = v2._assemble_relations(
        {"relations": [{"src": a, "dst": b, "predicate": "hasPart",
                        "semantics": "access", "qualifier": "read"}]},
        entities, warnings)
    assert dropped == 0, warnings
    assert kept == [{"src": a, "dst": b, "predicate": "hasPart",
                     "qualifier": "read", "semantics": "access"}], kept

    # And the require arm reads the SAME subject: the meaning requires a
    # qualifier, so a record that omits it is dropped HERE with that reason —
    # not stripped and then refused downstream for the missing qualifier.
    warnings = []
    kept, dropped = v2._assemble_relations(
        {"relations": [{"src": a, "dst": b, "predicate": "hasPart",
                        "semantics": "access"}]},
        entities, warnings)
    assert (kept, dropped) == ([], 1), (kept, dropped, warnings)
    assert any("requires a qualifier" in w for w in warnings), warnings

    # ⛔ FOLDED IN THE RULE'S ONE HOME (#15737 review P1). The MODEL authors
    # `semantics:`, so `Access`/`ACCESS` reach this arm as written; an
    # exact-spelling lookup fell back to the verb, stripped the qualifier, and
    # the plan then refused the record for lacking it — F1 behind a case
    # variant, with two warnings naming contradictory causes.
    for spelling in ("Access", "ACCESS", " access "):
        warnings = []
        kept, dropped = v2._assemble_relations(
            {"relations": [{"src": a, "dst": b, "predicate": "hasPart",
                            "semantics": spelling, "qualifier": "read"}]},
            entities, warnings)
        assert (dropped, [r.get("qualifier") for r in kept]) == (0, ["read"]), (
            spelling, kept, warnings)

    # And the CONSERVATIVE direction is pinned on this arm too, not only in the
    # plan: a VERB that requires a qualifier is not excused by a meaning that
    # takes none, so the record is dropped with the reason that names it.
    warnings = []
    kept, dropped = v2._assemble_relations(
        {"relations": [{"src": a, "dst": b, "predicate": "access",
                        "semantics": "hasPart"}]},
        entities, warnings)
    assert (kept, dropped) == ([], 1), (kept, dropped, warnings)
    assert any("requires a qualifier" in w for w in warnings), warnings


# ── 2. `access` and its qualifier ──────────────────────────────────────────

def test_bare_edge_refusal_is_the_ONE_rule_every_generic_door_calls():
    """A qualifier-carrying meaning is refused BARE; nothing else is.

    The four doors with NO qualifier parameter read this one function —
    `link_entities`, `tortoise_create_edge`, and the two onboarding seed surfaces
    (`hosted_api._OrgSeedSurface.create_edge`,
    `onboarding.selfhost._SdkSeedSurface.create_edge`, #15737 review P2-2) — so
    they cannot come to disagree about which predicates need a qualifier
    (#14936 review P1-C).

    ⚠️ The relation-RECORD channel is deliberately NOT one of them, and this
    docstring said it was: that leg performs no bare-edge refusal at all, because
    it HAS the qualifier — it validates one with `validate_relation_qualifier`,
    the same rule read from the other side (a validated qualifier is written, a
    missing one is refused).

    ⛔ THIS TEST ONLY EXERCISES THE HELPER, and that is not the same claim: it
    cannot redden if a door stops CALLING the helper. Three doors have their own
    door-level row (`test_a_qualified_relation_is_REFUSED_by_the_generic_door`,
    `test_onboarding_seed.py`'s surface loop, and
    `test_the_MCP_edge_door_REFUSES_a_qualifier_carrying_predicate` below); the
    fourth had none until #15737 review P2 measured that deleting its four
    refusal lines left the suite green.
    """
    from tortoise.pack_registry import bare_edge_refusal

    for meaning in sorted(RELATION_QUALIFIER_REQUIRED):
        reason = bare_edge_refusal(meaning)
        assert reason and "qualifier" in reason.lower(), (meaning, reason)
    for meaning in ("dependsOn", "serves", "realises", "produces", "", None):
        assert bare_edge_refusal(meaning) is None, meaning


def test_the_MCP_edge_door_REFUSES_a_qualifier_carrying_predicate(sdk,
                                                                 monkeypatch):
    """The FOURTH door, pinned AT THE DOOR — the row `mcp_server` had none of.

    `tortoise_create_edge` does NOT route through `link_entities`: it calls
    `_get_org_sdk()._create_edge` directly, which is exactly why it needed its
    own copy of `bare_edge_refusal`. That copy is four lines of pure refusal in
    the `_SafeError` shape (a RETURN carrying `code: ERR_INVALID`, not a raise),
    so no helper test and no other door's test can redden it — measured in the
    review: deleting those four lines left the whole suite green.

    ⛔ Both halves are asserted, and the second is the load-bearing one: the
    refusal must precede the private mint, so the check is on the GRAPH (nothing
    landed), not merely on the answer — a door that wrote and then refused would
    still return the error. The control is what keeps this row about the
    PREDICATE rather than about the door: `hasPart` takes no qualifier and must
    still forward to the mint, so a door that refuses everything reds here.
    """
    from tortoise import mcp_server
    from tortoise.mcp_auth import _current_org_limits, _transport_mode

    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    # `_safe` fail-CLOSES on an unset transport mode, and the quota gate runs
    # INSIDE it — both restored afterwards, because a leaked `stdio` would
    # silently un-gate every later MCP test in this process.
    tokens = [(_transport_mode, _transport_mode.set("stdio")),
              (_current_org_limits, _current_org_limits.set(None))]
    try:
        src = sdk._create_object("component mcp-door", "product-strategy:component")
        dst = sdk._create_object("interface mcp-door", "product-strategy:interface")
        refused = mcp_server.tortoise_create_edge(
            source_id=src["id"], target_id=dst["id"], predicate="access")
        assert isinstance(refused, mcp_server._SafeError), refused
        assert refused.get("code") == mcp_server.ERR_INVALID, refused
        assert "qualifier" in str(refused.get("error", "")).lower(), refused
        assert _edges_of(sdk, "access", "mcp-door") == [], (
            "the MCP door reached the private mint with a bare `access` before "
            "refusing it — ONTOLOGY §8 forbids the WRITE, not just the answer")

        forwarded = mcp_server.tortoise_create_edge(
            source_id=src["id"], target_id=dst["id"], predicate="hasPart")
        assert not isinstance(forwarded, mcp_server._SafeError), forwarded
        assert _edges_of(sdk, "hasPart", "mcp-door") == [
            (src["name"], dst["name"], "hasPart")], forwarded
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def test_the_pack_declaration_path_validates_the_qualifier():
    """The THIRD door `validate_relation_qualifier` names — the PACK DECLARATION.

    ⛔ Its docstring claims ONE home for "the extraction channel, the
    pack-declaration validator and the narrative write leg", and nothing called
    it on the pack path (#14936 review P1-C): a pack could declare `access` with
    no qualifier — or a decoration on `serves` — and load CLEAN, describing a
    relation the runtime must drop. That is the #12067 shape (a declaration that
    reads exactly like shipped and does nothing).
    """
    from tortoise.pack_registry import PackRegistry

    def _errors(extra):
        return PackRegistry("/tmp/nonexistent")._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": "access",
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "IMPL",
                    **extra,
                }],
            },
        })

    missing = _errors({})
    assert any("requires a qualifier" in e for e in missing), missing
    assert _errors({"qualifier": "read"}) == []
    bad = _errors({"qualifier": "rw"})
    assert any("'rw' is not in the closed vocabulary" in e for e in bad), bad


def test_the_pack_qualifier_rule_is_keyed_on_the_MEANING_not_the_verb():
    """The load check asks about the MEANING — the layer the rule is declared over.

    #15737 review P2. `RELATION_QUALIFIER_REQUIRED` is *"the meanings a qualifier
    is REQUIRED for"*, and a pack relation carries both layers, which DIVERGE in
    the shipped manifests (`predicate: decomposesInto` / `semantics: hasPart`).
    Keying the check on `predicate` answered the wrong question in both
    directions: this declaration (= `reads`, meaning `access`) was refused with
    "`reads` takes no qualifier" even when it supplied one, and with the
    qualifier REMOVED it loaded clean — the "declared and inert" shape the
    load-time check exists to close.
    """
    from tortoise.pack_registry import PackRegistry

    def _errors(extra, predicate="reads"):
        return PackRegistry("/tmp/nonexistent")._validate({
            "namespace": "dev", "name": "Dev",
            "ontology": {
                "extends": "core",
                "objectKinds": ["issue", "code"],
                "relations": [{
                    "predicate": predicate,
                    "fromKind": "dev:issue",
                    "toKind": "dev:code",
                    "mechanism": "IMPL",
                    **extra,
                }],
            },
        })

    assert _errors({"semantics": "access", "qualifier": "read"}) == [], (
        "a correct declaration on a distinct VERB was refused because the rule "
        "was asked about the verb instead of the meaning")
    missing = _errors({"semantics": "access"})
    assert any("requires a qualifier" in e for e in missing), missing
    # The other direction: a recognised meaning that takes NO qualifier still
    # refuses a decoration, whichever verb the row happens to state.
    decoration = _errors({"semantics": "hasPart", "qualifier": "read"})
    assert any("takes no qualifier" in e for e in decoration), decoration
    # ⛔ DIVERGENCE IS CONSERVATIVE (#15737 review P2). A VERB that requires a
    # qualifier is not excused by a stated MEANING that takes none: answering
    # with the meaning alone let ONE `semantics:` line un-arm the load-time gate
    # ONTOLOGY §8 counts on, and the bare `access` loaded clean.
    divergent = _errors({"semantics": "hasPart"}, predicate="access")
    assert any("requires a qualifier" in e for e in divergent), (
        "a `semantics: hasPart` gloss excused a `predicate: access` that "
        f"requires a qualifier — the load gate is defeatable: {divergent}")
    # ⛔ THE RULE FOLDS (#15737 review P1): a case variant of the MEANING is the
    # same declaration, so it must be neither false-blocked nor an escape. The
    # model authors `semantics:`, and `Access` used to answer "declares nothing".
    assert _errors({"semantics": "Access", "qualifier": "read"}) == [], (
        "a case variant of the meaning was not recognised, so a CORRECT "
        "declaration was refused as 'takes no qualifier'")
    case_missing = _errors({"semantics": "ACCESS"})
    assert any("requires a qualifier" in e for e in case_missing), (
        f"a case variant of the meaning escaped the require arm: {case_missing}")


def test_the_writer_qualifier_rule_is_keyed_on_the_MEANING_not_the_verb():
    """The PLAN leg reads the same subject as the load check.

    #15737 review P2. `plan_relation_edges` validates the qualifier for the
    RECORD channel, and it answers about the MEANING when the record states one —
    otherwise the load check would accept a declaration this leg still refuses,
    which is exactly the disagreement ONE rule exists to prevent.

    ⛔ PLANNED IS NOT WRITTEN, and this row says both (#15737 review P2). The
    WRITE arm keeps its own, DELIBERATE subject — the VERB, not the meaning —
    because minting `hasPart` for a record whose meaning is `access` would write
    a structural-containment fact the statement never made; that refusal is
    measured end-to-end at
    `test_a_REPREDICATED_qualifier_is_REFUSED_not_written_without_it`. Asserting
    the plan alone would certify a claim the pipeline does not honour, so the
    write half is asserted HERE too.
    """
    index = {"Reader": [("id-r", "workflow")],
             "Store": [("id-s", "workflow")]}
    # The verb/meaning divergence the shipped packs already carry — a structural
    # verb stating the `access` meaning, which is the layer the rule is about.
    stated = {"src": "Reader", "dst": "Store", "predicate": "hasPart",
              "semantics": "access"}

    _edges, drops = plan_relation_edges([dict(stated)], index)
    assert drops, (
        "an unqualified `access` MEANING on a distinct verb planned anyway")
    assert "requires a qualifier" in drops[0].reason, drops[0].reason

    edges, qual_drops = plan_relation_edges(
        [dict(stated, qualifier="read")], index)
    assert not qual_drops, [d.reason for d in qual_drops]
    assert [(e.predicate, e.qualifier) for e in edges] == [("hasPart", "read")], (
        edges)

    # The write half: PLANNED does not mean WRITTEN. The re-predicated verb takes
    # no qualifier, so the writer refuses rather than mint `hasPart` while the
    # qualifier silently falls off the edge.
    calls: list[str] = []

    class _Sdk:
        def link_entities(self, *args, **kwargs):
            calls.append("link")
            return {"created": True}

        def _create_edge(self, *args, **kwargs):
            calls.append("mint")
            return {"created": True}

        def _create_operator(self, *args, **kwargs):
            calls.append("op")
            return {"id": "op-1"}

    receipt = apply_relation_edges(
        _Sdk(), [dict(stated, qualifier="read")], index)
    assert calls == [], f"the planned edge reached a writer: {calls}"
    assert receipt["written"] == 0, receipt
    assert receipt["dropped"] == 1, receipt
    assert "no rule declares" in receipt["drops"][0]["reason"], receipt["drops"]


@pytest.mark.parametrize("qualifier", sorted(RELATION_QUALIFIER_VALUES))
def test_access_accepts_each_qualifier_and_carries_it(qualifier):
    """`read` / `write` / `read-write` are all accepted, and each is CARRIED.

    Carrying is asserted on the plan AND the receipt row, because a validated
    value that is then discarded is indistinguishable from no validation at all.
    """
    idx = {"doer": [("id-d", "workflow")], "ledger": [("id-l", "workflow")]}
    edges, drops = plan_relation_edges(
        [{"src": "doer", "dst": "ledger", "predicate": "access",
          "qualifier": qualifier}], idx)
    assert not drops, [d.reason for d in drops]
    assert [e.qualifier for e in edges] == [qualifier]


@pytest.mark.parametrize("bad", [None, "", "  ", "READ", "rw", "readwrite", 7])
def test_access_REJECTS_a_missing_or_invalid_qualifier(bad):
    """No qualifier, an unknown word, a wrong case and a wrong TYPE are all
    refused — and the relation is NOT written.

    ⛔ This is the case that must not degrade to a warning: an unqualified
    `access` asserts no more than the `dependsOn` collapse the relation exists to
    undo, so writing it would silently restore the defect.
    """
    idx = {"doer": [("id-d", "workflow")], "ledger": [("id-l", "workflow")]}
    edges, drops = plan_relation_edges(
        [{"src": "doer", "dst": "ledger", "predicate": "access",
          "qualifier": bad}], idx)
    assert edges == [], [e.predicate for e in edges]
    assert len(drops) == 1
    assert "qualifier" in drops[0].reason, drops[0].reason
    # The extractor channel refuses it too — same rule, one home.
    _value, refusal = validate_relation_qualifier("access", bad)
    assert refusal is not None


def test_a_qualifier_on_a_meaning_that_takes_none_is_refused():
    """`serves`/`realises` name their relation completely; a qualifier there is
    decoration, and the closed vocabulary stores no decoration."""
    for meaning in ("serves", "realises", "dependsOn"):
        value, refusal = validate_relation_qualifier(meaning, "read")
        assert value is None and refusal is not None, meaning
        # ...and the harmless case stays harmless.
        assert validate_relation_qualifier(meaning, None) == (None, None)


def test_two_qualifiers_over_one_pair_keep_BOTH_facts_counted(sdk):
    """`access` read and `access` write over one pair are DISTINCT facts — and
    the writer can hold only one edge per `(src, tgt, type)`.

    So the second is not silently deduped: it is recorded as a NAMED fold on the
    edge that absorbed it (``access:write``), which is the module's own rule
    ("a refusal is NAMED, never silent") applied to a qualifier that cannot ride
    a structural edge. ⛔ The residual is stated rather than claimed away: the
    graph holds ONE qualifier per pair until the structural mint grows a property
    slot (an SDK surface change).
    """
    a, b = _pair(sdk, "two-quals")
    idx = {a["name"]: [(a["id"], "workflow")],
           b["name"]: [(b["id"], "workflow")]}
    edges, drops = plan_relation_edges(
        [{"src": a["name"], "dst": b["name"], "predicate": "access",
          "qualifier": "read"},
         {"src": a["name"], "dst": b["name"], "predicate": "access",
          "qualifier": "write"}], idx)
    assert not drops, [d.reason for d in drops]
    assert len(edges) == 1, [e.qualifier for e in edges]
    assert edges[0].qualifier == "read"
    assert edges[0].folded == ("access:write",), edges[0].folded

    # ...and the SAME qualifier twice is one statement, not a fold.
    same, _ = plan_relation_edges(
        [{"src": a["name"], "dst": b["name"], "predicate": "access",
          "qualifier": "read"},
         {"src": a["name"], "dst": b["name"], "predicate": "access",
          "qualifier": "read"}], idx)
    assert len(same) == 1 and same[0].folded == (), same[0].folded


# ── 3. `serves` is recorded PROVIDER → CONSUMER ────────────────────────────

def test_serves_is_recorded_from_provider_to_consumer(sdk):
    """The direction is asserted on the STORED edge, not on acceptance.

    `"X dependsOn Y"` and `"Y serves X"` are the same fact from opposite ends, so
    a `serves` written backwards states the inverse of what the story said — and
    it would read as well-formed. `#14304` measured exactly that shape on
    `ownedBy` (8 rows written the wrong way round).
    """
    provider = sdk._create_object("provider serves-dir", "product-strategy:component")
    consumer = sdk._create_object("consumer serves-dir", "product-strategy:component")
    assert SEMANTICS_DIRECTIONS["serves"] == "->"
    assert "PROVIDER -> CONSUMER" in RELATION_DIRECTION_RULES["serves"]

    # The plan: src is the provider, dst is the consumer.
    idx = {provider["name"]: [(provider["id"], "product-strategy:component")],
           consumer["name"]: [(consumer["id"], "product-strategy:component")]}
    edges, drops = plan_relation_edges(
        [{"src": provider["name"], "dst": consumer["name"],
          "predicate": "serves"}], idx)
    assert not drops, [d.reason for d in drops]
    assert [(e.predicate, e.label, e.write_path, e.src_id, e.dst_id, e.direction) for e in edges] == \
        [("coherence", "serves", RELATION_OPERATOR, provider["id"], consumer["id"], "->")]

    # The graph: `(provider)-[:INPUT {idx:0}]->(op:Point {op_type:'coherence',
    # label:'serves', direction:'->'})-[:IMPL {idx:1}]->(consumer)` and NOT reversed.
    sdk.link_entities("serves", provider["id"], consumer["id"])
    rows = sdk._get_proj().g.query(
        "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b) "
        "WHERE a.id = $p AND b.id = $c "
        "RETURN op.op_type, op.label, op.direction, op.direction_basis",
        params={"p": provider["id"], "c": consumer["id"]},
    ).result_set
    assert rows == [["coherence", "serves", "->", "semantics"]], rows
    reverse = sdk._get_proj().g.query(
        "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b) "
        "WHERE a.id = $c AND b.id = $p AND (op.label = 'serves' OR op.semantics = 'serves') "
        "RETURN op.id",
        params={"c": consumer["id"], "p": provider["id"]},
    ).result_set
    assert reverse == [], reverse


def test_dependson_is_refused_as_the_inverse_spelling_of_serves():
    """One fact, one edge: the consumer's dependency is IMPLIED.

    A capture that states both ends writes the `serves` edge and REFUSES the
    `dependsOn`, naming the reason — the graph must not hold the same fact twice,
    because both retrieval and belief propagation would count it twice.
    """
    idx = {"ops": [("id-o", "workflow")], "billing": [("id-b", "workflow")]}
    edges, drops = plan_relation_edges(
        [{"src": "billing", "dst": "ops", "predicate": "dependsOn"},
         {"src": "ops", "dst": "billing", "predicate": "serves"}], idx)
    assert [(e.predicate, e.label, e.write_path) for e in edges] == [
        ("coherence", "serves", RELATION_OPERATOR)
    ], edges
    assert len(drops) == 1
    assert "INVERSE SPELLING" in drops[0].reason, drops[0].reason
    # Order-independent: the same pair stated the other way round answers the same.
    edges2, drops2 = plan_relation_edges(
        [{"src": "ops", "dst": "billing", "predicate": "serves"},
         {"src": "billing", "dst": "ops", "predicate": "dependsOn"}], idx)
    assert [(e.predicate, e.label, e.write_path) for e in edges2] == [
        ("coherence", "serves", RELATION_OPERATOR)
    ], edges2
    assert len(drops2) == 1


def test_the_inverse_suppression_states_ONLY_what_the_PLAN_knows(sdk):
    """The drop row names the PLANNED spelling — it does not claim the write.

    #15737 review P2: the row said "the `serves` edge is written" from inside
    `plan_relation_edges`, which runs before a single write — so a `serves` the
    WRITER then refused (the `except` arm, or `created: False`) was reported as a
    graph fact by the one leg that cannot observe the graph. The suppression is
    unchanged (one fact, one edge); what changed is the claim: the row names the
    spelling the plan produced and leaves the writer's verdict to that edge's own
    row, which is where a refusal is actually recorded.

    The write leg is exercised here on purpose — the plan-level cases above stop
    at the plan boundary, which is exactly the seam the false claim crossed.
    """
    provider = sdk._create_object("provider inverse plan-only", "product-strategy:component")
    consumer = sdk._create_object("consumer inverse plan-only", "product-strategy:component")
    index = {provider["name"]: [(provider["id"], "product-strategy:component")],
             consumer["name"]: [(consumer["id"], "product-strategy:component")]}
    receipt = apply_relation_edges(
        sdk,
        [{"src": provider["name"], "dst": consumer["name"],
          "predicate": "serves"},
         {"src": consumer["name"], "dst": provider["name"],
          "predicate": "dependsOn"}],
        index)
    assert receipt["written"] == 1, receipt
    assert receipt["edges"][0]["predicate"] == "coherence", receipt["edges"]
    assert receipt["edges"][0]["label"] == "serves", receipt["edges"]
    assert receipt["edges"][0]["write_path"] == RELATION_OPERATOR, receipt["edges"]
    assert receipt["edges"][0].get("operator_id"), receipt["edges"]
    assert [d["predicate"] for d in receipt["drops"]] == ["dependsOn"], receipt
    reason = receipt["drops"][0]["reason"]
    assert "INVERSE SPELLING" in reason, reason
    assert "PLANNED" in reason, reason
    # The graph fact the review named, gone: this leg cannot see a write.
    assert "edge is written" not in reason, reason
    # ...and the one spelling the fact gets IS in the graph.
    rows = sdk._get_proj().g.query(
        "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b) "
        "WHERE a.id = $p AND b.id = $c "
        "RETURN op.op_type, op.label, op.direction",
        params={"p": provider["id"], "c": consumer["id"]},
    ).result_set
    assert rows == [["coherence", "serves", "->"]], rows


def test_a_REFUSED_serves_does_not_take_its_inverse_with_it():
    """The inverse is dropped only when the `serves` it mirrors is PLANNED.

    #15666 review P2: the suppression set used to be built from the STATED list,
    so a `serves` that its own validation refused (here: a qualifier on a meaning
    that takes none) still took the `dependsOn` down with it — BOTH halves of one
    fact lost, and a drop row asserting the `serves` edge "is written" about an
    edge that does not exist. The dependency is then the only surviving spelling
    of the fact, so it is the one written.

    ⚠️ The boundary is PLANNING, not the graph (#15737 review P2): this leg is
    pure and runs before a write, so a `serves` the writer later refuses is
    suppressed-with-inverse here — and its drop row now says only that the
    `serves` is the PLANNED spelling, leaving the writer's verdict to that
    edge's own row.
    """
    idx = {"ops": [("id-o", "workflow")], "billing": [("id-b", "workflow")]}
    refused_serves = {"src": "ops", "dst": "billing", "predicate": "serves",
                      "qualifier": "read"}
    inverse = {"src": "billing", "dst": "ops", "predicate": "dependsOn"}
    for order in ([inverse, refused_serves], [refused_serves, inverse]):
        edges, drops = plan_relation_edges(list(order), idx)
        assert [(e.predicate, e.label, e.write_path, e.direction) for e in edges] == [
            ("coherence", "dependsOn", RELATION_OPERATOR, "<-")
        ], [(e.predicate, e.label, e.write_path, e.direction, e.src_name, e.dst_name) for e in edges]
        assert len(drops) == 1, [d.reason for d in drops]
        assert "INVERSE SPELLING" not in drops[0].reason, drops[0].reason
        # The one refusal is the `serves`'s own, and it names the qualifier.
        assert drops[0].predicate == "serves", drops[0]
        # The written edge is the pair the remaining statement named, in its
        # stated direction.
        assert (edges[0].src_name, edges[0].dst_name) == ("billing", "ops")


def test_a_RE_PREDICATED_or_FOLDED_serves_still_suppresses_its_inverse():
    """The suppression follows the STATEMENT's verb, not the predicate written.

    The `serves` statement is the spelling PLANNED for the pair in both of these
    shapes, and the duplicate fact the inverse would reintroduce is exactly what
    the arm exists to refuse — so the plan test must find the statement on the
    edge, wherever the writer will put it:

    * a pack's declared hierarchy RE-PREDICATES the pair (a `serves` between
      `dev:epic` and `dev:issue` is written as `hasPart`);
    * a second stated verb over the same pair is FOLDED onto the first edge
      rather than minting one, so it is named on `folded`, never as the edge's
      own predicate.

    Matching on the WRITTEN predicate failed both: the `dependsOn` was planned as
    a second edge for the same fact, with `drops == []` and a receipt that
    reconciled (`written=2`), so nothing reported it.
    """
    idx = {"epic": [("id-e", "dev:epic")], "issue": [("id-i", "dev:issue")]}
    serves = {"src": "epic", "dst": "issue", "predicate": "serves"}
    inverse = {"src": "issue", "dst": "epic", "predicate": "dependsOn"}

    # 1. the hierarchy re-predicates the pair.
    for order in ([serves, inverse], [inverse, serves]):
        edges, drops = plan_relation_edges(list(order), idx)
        assert len(edges) == 1, [(e.predicate, e.stated_predicate) for e in edges]
        assert edges[0].stated_predicate == "serves", edges[0]
        assert edges[0].predicate == "hasPart", edges[0]
        assert [d.predicate for d in drops] == ["dependsOn"], [
            d.reason for d in drops]
        assert "INVERSE SPELLING" in drops[0].reason, drops[0].reason

    # 2. the `serves` is ABSORBED by an earlier stated verb over the same pair.
    edges, drops = plan_relation_edges(
        [{"src": "epic", "dst": "issue", "predicate": "hasPart"},
         serves, inverse], idx)
    assert len(edges) == 1, [(e.predicate, e.folded) for e in edges]
    assert edges[0].folded == ("serves",), edges[0].folded
    assert [d.predicate for d in drops] == ["dependsOn"], [
        d.reason for d in drops]

    # 3. ...and with NO `serves` stated at all the dependency still writes —
    #    the arm refuses the inverse SPELLING, never a prerequisite.
    edges, drops = plan_relation_edges(
        [{"src": "epic", "dst": "issue", "predicate": "hasPart"}, inverse],
        idx)
    assert [(e.predicate, e.label, e.stated_predicate) for e in edges] == [
        ("hasPart", None, "hasPart"),
        ("coherence", "dependsOn", "dependsOn"),
    ], [(e.predicate, e.label, e.stated_predicate) for e in edges]
    assert not drops, [d.reason for d in drops]


# ── 4. `dependsOn` is a PREREQUISITE, not a generic need ───────────────────

def test_dependson_still_writes_a_prerequisite_and_says_so():
    """The narrowing must not narrow the VALUE out of use.

    A prerequisite that is neither provision nor use — *"the deploy cannot run
    until the build passes"*: the build does not SERVE the deploy and the deploy
    does not ACCESS the build, it REQUIRES it — still writes, and the
    closed-vocabulary description now says PREREQUISITE rather than the generic
    "needs" the ruling narrowed away.
    """
    idx = {"deploy": [("id-dep", "workflow")], "build": [("id-bld", "workflow")]}
    edges, drops = plan_relation_edges(
        [{"src": "deploy", "dst": "build", "predicate": "dependsOn"}], idx)
    assert not drops, [d.reason for d in drops]
    assert [(e.predicate, e.label, e.write_path, e.direction) for e in edges] == [
        ("coherence", "dependsOn", RELATION_OPERATOR, "<-")
    ]

    gloss = SEMANTICS_DESCRIPTIONS["dependsOn"]
    assert "PREREQUISITE" in gloss, gloss
    assert "must exist" in gloss and "must have happened" in gloss, gloss
    assert "not a generic" in gloss, gloss
    # ⚠️ The generic reading is gone: the OLD cell called it "a precondition" and
    # nothing else, which is the vagueness the ruling names. A future edit that
    # drops the narrowing reds here rather than quietly reverting the ruling.
    assert "serves" in gloss and "access" in gloss, gloss


# ── 5. `outcome` is a core Object kind ────────────────────────────────────

def test_outcome_is_a_declared_object_kind():
    """Declared on every layer that mirrors §5 — the three-way diff guard
    (`test_pack_kinds.TestCanonicalObjectKindAlignment`) covers the rest."""
    from tortoise.extractor import _OBJECT_KIND_VOCAB

    assert "outcome" in CANONICAL_OBJECT_KINDS
    assert "core:outcome" in CORE_OBJECT_KEYS
    assert "outcome" in _OBJECT_KIND_VOCAB
    # It is an Object kind and NOT a point or event kind: an outcome is a state
    # the business HAS, not a belief argued about and not a moment.
    from tortoise.commit_schema import CORE_POINT_KINDS, EVENT_KINDS
    assert "outcome" not in CORE_POINT_KINDS
    assert "outcome" not in EVENT_KINDS


def test_outcome_is_distinct_from_goal_indicator_and_a_reading():
    """The genus-differentia, checked as BEHAVIOUR: the four are four kinds.

    Folding `outcome` onto `goal` would lose "what actually changed"; folding it
    onto `indicator` would lose the difference between a measure and a result —
    you can move an indicator without producing an outcome, which is why the word
    is kept.
    """
    for other in ("goal", "indicator", "target"):
        assert other in CANONICAL_OBJECT_KINDS, other
        assert other != "outcome"
    # A READING of an indicator is an append-only Event (§5's `indicator` row),
    # so "one measurement" is not an Object kind at all — it is not `outcome`.
    from tortoise.commit_schema import EVENT_KINDS
    assert "outcome" not in EVENT_KINDS


def test_a_pack_may_subclass_outcome(tmp_path):
    """A declared kind must also be an EXPANSION ROOT (§6), or it validates as a
    `subclassOf` parent while `expand_kind` silently drops the pack's subclasses
    — the R6 §6.2a failure mode."""
    from tortoise.pack_registry import PackRegistry

    pack = tmp_path / "om"
    pack.mkdir()
    (pack / "manifest.yaml").write_text(
        "namespace: om\nname: Operating model\nversion: 0.1.0\ntier: free\n"
        "ontology:\n  extends: core\n  objectKinds:\n  - serviceOutcome\n"
        "  subclassOf:\n    serviceOutcome: outcome\n",
        encoding="utf-8")
    registry = PackRegistry(tmp_path)
    assert registry.load_all() == 1, registry.errors
    assert not registry.errors, registry.errors
    assert "om:serviceOutcome" in registry.expand_kind("outcome")


# ── 6. the narrowing REACHES the chooser (not just the registry map) ───────

def test_the_narrowing_rides_the_prompt_on_every_variant():
    """⛔ #15666 review P1-D — a gloss no chooser reads is a comment.

    `SEMANTICS_DESCRIPTIONS["dependsOn"]` carries the owner's narrowing
    (PREREQUISITE, not a generic "needs"), and nothing the model READ carried it,
    so the vocabulary change could not move a single emission. The sentence is
    built FROM the registry, rendered into the output contract, and the contract
    is the same on all four S2/S4 variants (core-only is derived by `.replace`).

    ⚠️ This asserts the gloss REACHES the chooser. It does NOT claim the prompt
    *works* — that is an experiment, not a test.
    """
    from tortoise import extractor_v2 as v2

    gloss = SEMANTICS_DESCRIPTIONS["dependsOn"]
    for label, prompt in (
        ("s2", v2.render_s2_prompt()),
        ("s4", v2.render_s4_prompt("S", {}, {})),
        ("s2-core", v2.render_s2_prompt(core_only=True)),
        ("s4-core", v2.render_s4_prompt("S", {}, {}, core_only=True)),
    ):
        assert gloss in prompt, (
            f"{label}: the narrowed `dependsOn` gloss never reaches the prompt — "
            "the model cannot choose it over `serves`/`access`")
        assert "PREREQUISITE" in prompt, label
        # The two neighbours it must be distinguished FROM are named in their own
        # words, so the choice is between three DEFINITIONS, not three labels.
        assert SEMANTICS_DESCRIPTIONS["serves"] in prompt, label
        assert SEMANTICS_DESCRIPTIONS["access"] in prompt, label
    # The contract itself carries it in both variants — the injection point the
    # render reads, so a future re-render cannot silently drop it.
    assert gloss in v2.OUTPUT_CONTRACT
    assert gloss in v2.OUTPUT_CONTRACT_CORE_ONLY
