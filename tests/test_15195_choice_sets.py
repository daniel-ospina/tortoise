"""#15195 — choice sets: the engine half of `docs/architecture/CHOICE-SETS.md`.

Every test here asserts a PRODUCT behaviour from §9's verification table: a write
produces this state, this receipt, this refusal; a read returns this; a fold
survives a rebuild. Nothing asserts a line count, a file size, a count of tests or
the presence of a string in a doc.

The subject is the design's own worked cases: `mutuallyExclusive` → NAND,
`hasPart` → IMPL, `participants`/`partner`/`chosen` → none, recorded as membership
edges PLUS a journal, priced as one 2-input operator per pair, and read back through
four selectors.

Runnable:
  uv run python tools/test_lane.py run -- tests/test_15195_choice_sets.py -q
"""
from __future__ import annotations

import json
import threading

import pytest

from tortoise import choice_sets as cs
from tortoise.sdk import TortoiseSDK

# ── the lane ────────────────────────────────────────────────────────────────

class Lane:
    """A fresh SDK on its own graph WITH a journal, plus the reads/writes under test."""

    def __init__(self, sdk: TortoiseSDK, events):
        self.sdk = sdk
        self.events = events

    # ── entity constructors (the kinds §3's table keys on) ────────────────
    def point(self, text, **props):
        return self.sdk._create_point("statement", text, **props)["id"]

    def object(self, name, kind):
        node = self.sdk.create_entity("object", name, objectKind=f"product-strategy:{kind}")
        return node["node"]["id"]

    def event(self, subject, kind="decision"):
        node = self.sdk.create_entity("event", subject, eventKind=kind)
        return node["node"]["id"]

    def product(self, name="Tortoise"):
        return self.object(name, "product")

    def market(self, name="agent memory"):
        return self.object(name, "market")

    def feature(self, name):
        return self.object(name, "feature")

    # ── the two doors ────────────────────────────────────────────────────
    def write(self, **kwargs) -> dict:
        return self.sdk._choice_set_write(**kwargs)

    def read(self, **kwargs) -> dict:
        return self.sdk._choice_set_read(**kwargs)

    # ── graph probes (state, not spelling) ───────────────────────────────
    def cypher(self, cypher, **params):
        return self.sdk._get_proj().g.query(cypher, params=params).result_set

    def members(self, source):
        rows = self.cypher(
            "MATCH (s)-[:hasMember]->(m) WHERE s.id = $id RETURN m.id", id=source)
        return sorted(r[0] for r in rows or [])

    def operators(self, label=None):
        if label is None:
            rows = self.cypher(
                "MATCH (o:Point) WHERE o.is_operator = true RETURN o.id")
        else:
            rows = self.cypher(
                "MATCH (o:Point) WHERE o.is_operator = true AND o.label = $l "
                "RETURN o.id", l=label)
        return sorted(r[0] for r in rows or [])

    def set_records(self, kind=None):
        rows = self.cypher(
            "MATCH (e:GraphEvent) WHERE e.type IN $types RETURN e.type",
            types=list(cs.JOURNAL_TYPES) if kind is None else [kind])
        return [r[0] for r in rows or []]

    def rebuild(self):
        self.sdk._get_proj().rebuild_all(str(self.events), confirm_destructive=True)


@pytest.fixture()
def lane(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "choice_sets.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        yield Lane(sdk, events)
    finally:
        sdk.close()


def _receipt(result: dict) -> str:
    return result["receipt"]


# ══════════════════════════════════════════════════════════════════════════
# The write path — §9: set write · append · re-add · retire · markers · receipts
# ══════════════════════════════════════════════════════════════════════════

def test_a_set_write_creates_membership_and_the_word_derives_the_charge(lane):
    """§9 `set write`: N members in one call → N `hasMember` edges, N live members,
    and the charge the WORD derives (never a caller-supplied one).

    The belief half is `n + C(n,2)` for NAND (§9 `belief cost`): 3 members → 6.
    """
    me = lane.product()
    rivals = [lane.point("Primitive"), lane.point("Mem0"), lane.point("Zep")]

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=rivals)

    assert result["ok"], result
    assert _receipt(result) == (
        "set created · 3 members · nand · mutuallyExclusive · 6 couplings added")
    assert lane.members(me) == sorted(rivals)
    assert len(lane.operators(label="mutuallyExclusive")) == 6
    for op_id in lane.operators(label="mutuallyExclusive"):
        props = lane.cypher("MATCH (o:Point {id:$id}) RETURN o.op_type, o.direction, o.status",
                           id=op_id)[0]
        assert props == ["NAND", "<->", "live"]


def test_an_append_lands_on_the_same_set_and_reports_the_fold_count(lane):
    """§9 `append`: a second call lands on the SAME set and the count is the fold's."""
    me = lane.product()
    first = lane.point("Primitive")
    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[first])
    set_id = result["set_id"]

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[lane.point("Mem0")])

    assert result["ok"], result
    assert result["set_id"] == set_id
    assert _receipt(result) == (
        "set reused · added 1 · 2 couplings added · now 2 live")
    assert len(lane.set_records(cs.SET_CREATED)) == 1


def test_a_re_add_adds_nothing(lane):
    """§9 `re-add`: adds nothing; the reply says `already present`."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    before = lane.operators()

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[rival])

    assert result["ok"], result
    assert "1 already present" in _receipt(result)
    assert "added" not in _receipt(result)
    assert "now" not in _receipt(result), "the live count did not change"
    assert lane.operators() == before


def test_retiring_a_member_deletes_that_sets_pairs_and_counts_mitigations(lane):
    """§9 `retire`: the member leaves the live set, THAT set's pairs are deleted and
    counted, and the DISTINCT mitigations lost are counted once.

    A NAND set going 5 → 4 removes 1 source pair + 4 member pairs = 5 (§6.3's own
    worked number), and one mitigation damping two of them counts ONCE.
    """
    me = lane.product()
    rivals = [lane.point(name) for name in
              ("Primitive", "Mem0", "Zep", "Anthropic", "Cohere")]
    # TWO writes, because the snapshot rule this test is load-bearing for only
    # bites on an APPEND: a later member's `member↔member` pairs are incident to
    # members the call did not name, and their snapshots must be re-recorded too
    # or the retirement deletes fewer pairs than the set owns (§6.4).
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=rivals[:3])
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=rivals[3:])
    assert len(lane.operators(label="mutuallyExclusive")) == 15  # 5 + C(5,2)

    # One mitigation, damping two operators incident to the member we retire.
    ops = lane.cypher(
        "MATCH (o:Point)-[:NAND]->(m:Point) WHERE o.label = 'mutuallyExclusive' "
        "AND m.id = $id RETURN o.id LIMIT 2", id=rivals[0])
    shared_mitigation = lane.point("the damping argument")
    for (op_id,) in ops:
        lane.cypher("MATCH (m:Point {id:$m}) MATCH (o:Point {id:$o}) "
                   "MERGE (o)-[:mitigated_by]->(m)",
                   m=shared_mitigation, o=op_id)

    result = lane.write(operation="retire", word="mutuallyExclusive", source=me,
                        retire=[rivals[0]])

    assert result["ok"], result
    assert _receipt(result) == (
        "retired 1 · 5 couplings removed · 1 mitigation lost · now 4 live")
    assert lane.read(read="competitors", source=me)["receipt"].splitlines()[0] == (
        "4 competitors")
    assert len(lane.operators(label="mutuallyExclusive")) == 10
    # the bare membership edge SURVIVES the retirement — it is the carrier, never
    # a liveness signal (§6.1)
    assert rivals[0] in lane.members(me)


def test_correction_is_two_writes(lane):
    """§9 `correction is two writes`: retiring from one set and adding to another
    leaves the entity live in the second and absent from the first — never neither.

    A charge cannot change in place: every word maps to exactly one charge, so
    "partner, not competitor" is `retire` + `add`."""
    me = lane.product()
    acme = lane.point("Acme")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[acme])

    lane.write(operation="retire", word="mutuallyExclusive", source=me, retire=[acme])
    partner = lane.write(operation="add", word="partner", source=me, members=[acme])

    assert partner["ok"], partner
    assert _receipt(partner).startswith("set created · 1 member · none · hasMember")
    competitors = lane.read(read="competitors", source=me)["receipt"]
    assert competitors.splitlines()[0] == "0 competitors"
    # `browse` lists SETS (never members): the correction left one partner set and
    # no competitor set, and the entity is live in the partner set.
    browse = lane.read(read="browse")["receipt"]
    assert "hasMember | none | 1 member" in browse
    assert "mutuallyExclusive" not in browse
    assert "Acme · in participants" not in browse


def test_two_sets_one_pair_price_it_twice_and_retire_scoped(lane):
    """§9 `two sets, one pair`: same charge → TWO labelled operators; retiring one
    set's member leaves the peer's coupling live.

    The journal is the only mapping that distinguishes them, which is why
    `memberAdded` carries the operator ids."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])

    # A second set over the SAME (source, member) pair, same mechanism, sourced at
    # a DIFFERENT entity so `(source, word)` is unambiguous (§6.1's accepted
    # double price).
    other = lane.product("El Dato")
    lane.write(operation="add", word="mutuallyExclusive", source=other, members=[rival])
    assert len(lane.operators(label="mutuallyExclusive")) == 2

    lane.write(operation="retire", word="mutuallyExclusive", source=other,
               retire=[rival])

    remaining = lane.operators(label="mutuallyExclusive")
    assert len(remaining) == 1
    assert lane.read(read="competitors", source=me)["receipt"].splitlines()[0] == (
        "1 competitor")


def test_coopetition_notice_fires_on_create_append_and_merge(lane):
    """§9 `co-opetition`: one entity in a `NAND` set and a `none` set, both readable,
    and the notice fires on `add` and on `merge` too — APPENDED after the standard
    line, never instead of it."""
    me = lane.product()
    acme = lane.point("Acme")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[acme])

    created = lane.write(operation="add", word="partner", source=me, members=[acme])
    assert created["ok"], created
    lines = _receipt(created).splitlines()
    assert lines[0] == "set created · 1 member · none · hasMember"
    assert lines[1] == "Acme is also in mutuallyExclusive, hasMember · 2 sets over it"

    initech = lane.point("Initech")
    appended = lane.write(operation="add", word="partner", source=me,
                          members=[initech])
    assert appended["ok"], appended
    assert _receipt(appended).splitlines()[0].startswith("set reused · added 1")

    # A merge whose ADD half puts the already-competitor entity into the partner
    # set: the notice fires on `merge` too, after the standard line.
    merged = lane.write(operation="merge", word="partner", source=me,
                        members=[acme], retire=[initech])
    assert merged["ok"], merged
    lines = _receipt(merged).splitlines()
    assert "merging into" in lines[0]
    assert lines[1] == "Acme is also in mutuallyExclusive, hasMember · 2 sets over it"

    # Both readable, and the overlap is visible in the shared-set count.
    competitors = lane.read(read="competitors", source=me)["receipt"]
    assert "Acme · shares 2 sets with us: mutuallyExclusive" in competitors


def test_an_impl_set_prices_n_couplings_and_never_member_against_member(lane):
    """§9 `IMPL set`: an IMPL set of n members has exactly n couplings and NO
    `member↔member` operator — `hasPart` does not make features support each other."""
    product = lane.product()
    features = [lane.feature("vector recall"), lane.feature("hybrid ranking"),
                lane.feature("graph memory")]

    result = lane.write(operation="add", word="hasPart", source=product,
                        members=features)

    assert result["ok"], result
    assert _receipt(result) == (
        "set created · 3 members · coherence · hasPart · 3 couplings added")
    ops = lane.operators(label="hasPart")
    assert len(ops) == 3
    for op_id in ops:
        endpoints = lane.cypher(
            "MATCH (o:Point {id:$id})-[:IMPL]->(m) RETURN m.id", id=op_id)
        assert any(row[0] == product for row in endpoints), (
            "an IMPL pair must be source↔member")


def test_a_none_set_writes_membership_and_no_operator(lane):
    """§9 `belief cost`: a `none` set has 0 operators, and the receipt carries no
    `couplings added` clause at all (the clause is omitted whole)."""
    market = lane.market()
    participants = [lane.point("Tortoise"), lane.point("Primitive")]

    result = lane.write(operation="add", word="hasMember", source=market,
                        members=participants)

    assert result["ok"], result
    assert _receipt(result) == "set created · 2 members · none · hasMember"
    assert lane.operators() == []
    assert lane.members(market) == sorted(participants)
    # ... and `me` was created but is in no set
    assert lane.read(read="browse")["receipt"].startswith("agent memory | hasMember")


def test_a_set_write_raises_no_relation_warnings(lane):
    """§9 `no label warnings`: the label is the set's WORD — a declared predicate —
    so however many pair operators a write creates, none carries
    `undeclared_relation` or `mechanism_mismatch`."""
    me = lane.product()
    rivals = [lane.point(name) for name in ("Primitive", "Mem0", "Zep")]

    lane.write(operation="add", word="mutuallyExclusive", source=me, members=rivals)
    lane.write(operation="add", word="hasPart", source=me,
               members=[lane.feature("one"), lane.feature("two")])

    import json

    for row in lane.cypher(
            "MATCH (e:GraphEvent) WHERE e.type = 'OperatorAdded' RETURN e.payload"):
        payload = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        warnings = payload.get("warnings") or []
        codes = {w.get("code") if isinstance(w, dict) else w for w in warnings}
        assert "undeclared_relation" not in codes, payload
        assert "mechanism_mismatch" not in codes, payload


def test_each_word_derives_the_charge_the_ONTOLOGY_gives_it(lane):
    """⛔ The strongest form of "no new vocabulary" (#15195): the word→charge table
    the set uses IS the ontology's own mapping.

    `mutuallyExclusive` and `hasPart` are Layer-2 meaning values, and the registry
    already derives their mechanism from that meaning. So the check is not "we
    declared our own table" — it is "our table AGREES with the ontology", which is
    what stops the set path and the general relation path disagreeing about what a
    word means.
    """
    from tortoise.choice_sets import WORD_CHARGES
    from tortoise.pack_registry import declared_mechanisms

    for word, charge in WORD_CHARGES.items():
        derived = {m for m, _why in declared_mechanisms(label=word)}
        if charge == "none":
            # nothing is asserted, so no mechanism may be declared for it
            assert not derived, (word, derived)
        elif word == "hasPart":
            # v3.47 §8 (#12067/#15195): hasPart routes to coherence (<-) on
            # operator-backed choice sets while bare-edge pack fallback remains IMPL.
            assert charge == "coherence"
        else:
            assert derived == {charge}, (
                f"the pack/ontology derives {derived} for {word!r}, and the set "
                f"table says {charge!r} — one of them is wrong")
    # and the two older spellings are SYNONYMS, not declarations
    from tortoise.pack_registry import declared_relation_predicates

    declared = declared_relation_predicates()
    assert "competesWith" not in declared and "options" not in declared, (
        "a synonym is not a second declared relation")


def test_a_has_part_set_accepts_declared_product_feature_pair(lane):
    """A product→feature `hasPart` set is now accepted directly (#17016 declared
    `hasPart` for `product-strategy:product -> product-strategy:feature`) and
    writes `label="hasPart"`."""
    from tortoise.relation_guards import relation_pair_verdict

    product = lane.product()
    feature = lane.feature("vector recall")
    verdict = relation_pair_verdict(
        "hasPart", from_kind="product-strategy:product",
        to_kind="product-strategy:feature")
    assert verdict.outcome == "accept", verdict

    result = lane.write(operation="add", word="hasPart", source=product,
                        members=[feature])
    assert result["ok"], result
    labels = lane.cypher(
        "MATCH (o:Point) WHERE o.is_operator = true RETURN DISTINCT o.label")
    assert [row[0] for row in labels] == ["hasPart"]


# ══════════════════════════════════════════════════════════════════════════
# Decisions — §9: decision · pool decision · feature set at a decision event
# ══════════════════════════════════════════════════════════════════════════

def test_a_decision_records_its_alternatives_and_what_it_selected(lane):
    """§9 `decision` — rewritten to the model that replaced `options`/`chosen`.

    The alternatives are a `mutuallyExclusive` set over the decision (they cannot
    both hold), and the SELECTION is `selectedIn` edges — so the read carries both
    halves and neither is a set any more.
    """
    decision = lane.event("q3: build or buy")
    build, buy = lane.point("build"), lane.point("buy")

    options = lane.write(operation="add", word="mutuallyExclusive",
                         source=decision, members=[build, buy])
    for option in (build, buy):
        lane.sdk.link_entities("selectedIn", option, decision)

    assert options["ok"], options
    assert len(lane.operators(label="mutuallyExclusive")) == 3  # 2 + C(2,2)

    lines = lane.read(read="decision", decision=decision)["receipt"].splitlines()
    assert lines[0].startswith("alternatives: 2 (nand) · selected: 2 — "), lines
    assert any(ln.startswith("build") for ln in lines), lines
    assert all("· selected" in ln for ln in lines[1:3]), lines


def test_a_pool_SELECTS_several_and_is_ordinary(lane):
    """⛔ The case the removed `outcome` field could not express (owner ruling
    2026-12-08: a decision may select several). Several `selectedIn` edges are
    ordinary, and the read counts every one of them."""
    decision = lane.event("q3: fund the pool")
    funded = [lane.point("initiative A"), lane.point("initiative B"),
              lane.point("initiative C")]
    for option in funded:
        # ⛔ the MENU is `consideredIn` edges (the decision model), not a set:
        # selecting an option self-heals its menu edge, which is the point.
        lane.sdk.link_entities("selectedIn", option, decision)

    lines = lane.read(read="decision", decision=decision)["receipt"].splitlines()
    assert lines[0].startswith("alternatives: 3 (nand) · selected: 3 — "), lines
    # ⛔ no operators: `hasMember` carries no belief, and a selection is an edge
    assert lane.operators() == []


def test_several_SELECTIONS_are_not_a_refusal_any_more(lane):
    """⛔ `two ratified options` is GONE as a state (#15195).

    It was a workaround for the single-valued `outcome`: with the selection held
    by edges, ratifying several IS the pool case and there is nothing to refuse.
    """
    decision = lane.event("q3: build or buy")
    build, buy = lane.point("build"), lane.point("buy")
    lane.write(operation="add", word="mutuallyExclusive", source=decision,
               members=[build, buy])

    # both selected: ordinary
    for option in (build, buy):
        lane.sdk.link_entities("selectedIn", option, decision)
    lines = lane.read(read="decision", decision=decision)["receipt"].splitlines()
    assert "selected: 2" in lines[0], lines


def test_two_features_may_be_excluded_at_a_decision_event(lane):
    """§9 `feature set at a decision event`: two features sourced at a decision
    event are ACCEPTED and priced (NAND, `n + C(n,2)`) — the call the
    `word not permitted` refusal tells the caller to make."""
    decision = lane.event("recall approach")
    pdf, dense = lane.feature("pdf parse"), lane.feature("vector recall")

    result = lane.write(operation="add", word="mutuallyExclusive", source=decision,
                        members=[pdf, dense])

    assert result["ok"], result
    assert _receipt(result) == (
        "set created · 2 members · nand · mutuallyExclusive · 3 couplings added")


@pytest.mark.parametrize("with_id", [True, False])
def test_a_decision_event_addressed_by_eventId_sources_and_reads_a_set(lane, with_id):
    """#16919: a decision :Event is addressable by `eventId` — with `id` present
    or absent — for both the write and the read."""
    event_id = f"decision-event-{with_id}"
    id_prop = (f"id: '{event_id}-node', " if with_id else "")
    lane.cypher(
        f"CREATE (e:Event {{{id_prop}eventId: $eid, eventKind: 'decision', "
        "status: 'live', name: 'Decision'})",
        eid=event_id)
    build, buy = lane.point("build"), lane.point("buy")

    result = lane.write(operation="add", word="mutuallyExclusive",
                        source=event_id, members=[build, buy])

    assert result["ok"], result
    assert len(lane.operators(label="mutuallyExclusive")) == 3
    out = lane.read(read="competitors", source=event_id)
    assert out["ok"], out
    assert "2 competitors" in out["receipt"], out
    assert "build" in out["receipt"] and "buy" in out["receipt"], out


def test_a_legacy_eventId_only_decision_event_completes_a_set_lifecycle(lane):
    """#16919: a decision :Event carrying only `eventId` (no `id`) completes the
    whole lifecycle — second add expands the same set without duplicating the
    source↔member pairs, retirement removes every pair incident to the member,
    and the source's delete cascade empties the set."""
    event_id = "decision-event-only"
    lane.cypher(
        "CREATE (e:Event {eventId: $eid, eventKind: 'decision', "
        "status: 'live', name: 'Decision'})",
        eid=event_id)
    build, buy, other = lane.point("build"), lane.point("buy"), lane.point("other")

    created = lane.write(operation="add", word="mutuallyExclusive",
                         source=event_id, members=[build, buy])
    assert created["ok"], created
    assert _receipt(created) == (
        "set created · 2 members · nand · mutuallyExclusive · 3 couplings added")
    assert len(lane.operators(label="mutuallyExclusive")) == 3

    extended = lane.write(operation="add", word="mutuallyExclusive",
                          source=event_id, members=[other])
    assert extended["ok"], extended
    assert extended["set_id"] == created["set_id"]
    assert _receipt(extended) == (
        "set reused · added 1 · 3 couplings added · now 3 live")
    assert len(lane.operators(label="mutuallyExclusive")) == 6

    # Replay parity: the replay fold's own edge writer restores the eventId-only
    # source's edges from the journaled OperatorAdded records. Driven through
    # `apply` rather than `rebuild_all` because the raw :Event is unjournaled and
    # `rebuild_all` wipes it, while an EventRecorded replay always writes id.
    from tortoise.log import EventLog, read_for_replay
    from tortoise.projection import _replay_write_scope

    with _replay_write_scope():
        lane.cypher("MATCH ()-[r:NAND|INPUT]->() DELETE r")
        for rec in read_for_replay(EventLog(str(lane.events / "events.jsonl"))):
            if rec.get("type") == "OperatorAdded":
                lane.sdk._get_proj().apply(rec)
    assert lane.cypher(
        "MATCH ()-[r:NAND|INPUT]->() RETURN count(r)")[0][0] == 24
    # #16919 / ONTOLOGY §8: closed-set conflict guard sees eventId-only :Event.
    with pytest.raises(ValueError, match="mechanism set is CLOSED"):
        lane.sdk._create_operator("IMPL", event_id, [build])

    assert len(lane.operators(label="mutuallyExclusive")) == 6
    assert lane.cypher(
        "MATCH (s:Event)-[:INPUT]->(o:Point) "
        "WHERE coalesce(s.id, s.eventId) = $e RETURN count(o)",
        e=event_id)[0][0] == 3, "replay wired the source Event's inputs"

    retired = lane.write(operation="retire", word="mutuallyExclusive",
                         source=event_id, retire=[buy])
    assert retired["ok"], retired
    assert _receipt(retired) == (
        "retired 1 · 3 couplings removed · now 2 live")
    assert len(lane.operators(label="mutuallyExclusive")) == 3

    cascade = lane.sdk._choice_set_delete_cascade(event_id)
    assert cascade == f"3 couplings removed · deleting event:{event_id}", cascade
    assert lane.operators(label="mutuallyExclusive") == []


def test_create_operator_addresses_a_dual_key_event_by_its_eventId(lane):
    """#16919: a direct `_create_operator` addressed by the `eventId` alias of a
    dual-key `:Event` (id=X, eventId=Y, X != Y) resolves to the node and wires
    both endpoints."""
    node_id = "decision-node-X"
    alias_id = "decision-alias-Y"
    lane.cypher(
        "CREATE (e:Event {id: $node, eventId: $alias, eventKind: 'decision', "
        "status: 'live'})",
        node=node_id, alias=alias_id)
    claim = lane.point("build")

    created = lane.sdk._create_operator(
        "NAND", alias_id, [claim], label="mutuallyExclusive")

    assert created and created.get("id"), created
    edges = lane.cypher(
        "MATCH (o:Point {id:$o})-[r:NAND]->(p) "
        "RETURN r.idx, coalesce(p.id, p.eventId)",
        o=created["id"])
    assert sorted(edges) == [[0, node_id], [1, claim]], edges
    payload = json.loads(lane.cypher(
        "MATCH (e:GraphEvent) WHERE e.type = 'OperatorAdded' "
        "RETURN e.payload")[-1][0])
    assert payload["source_id"] == node_id, payload
    assert payload["target_ids"] == [claim], payload

    # Both spellings of one dual-key target collapse to ONE endpoint: the
    # dedupe runs after canonicalization.
    other = lane.point("buy")
    deduped = lane.sdk._create_operator(
        "NAND", other, [alias_id, node_id], label="mutuallyExclusive")

    assert deduped and deduped.get("id"), deduped
    inputs = lane.cypher(
        "MATCH (o:Point {id:$o})-[r:NAND]->(p) "
        "RETURN r.idx, coalesce(p.id, p.eventId) ORDER BY r.idx",
        o=deduped["id"])
    assert inputs == [[0, other], [1, node_id]], inputs

    # #16919: an OperatorAdded record naming the dual-key :Event's eventId alias
    # directly (e.g. from EventAPI.add_operator / replay) still wires both edges
    # to the canonical node — coalesce(id, eventId) would drop it silently.
    from tortoise.projection import _replay_write_scope
    alias_op_id = "op-dual-key-alias-replay"
    with _replay_write_scope():
        lane.sdk._get_proj().apply({
            "type": "OperatorAdded",
            "point": {
                "id": alias_op_id,
                "is_operator": True,
                "op_type": "NAND",
                "direction": "unidirectional",
                "operator": {
                    "op_type": "NAND",
                    "inputs": [alias_id, claim],
                },
            },
        })
    replayed_edges = lane.cypher(
        "MATCH (o:Point {id:$o})-[r:NAND]->(p) "
        "RETURN r.idx, coalesce(p.id, p.eventId) ORDER BY r.idx",
        o=alias_op_id)
    replayed_inputs = lane.cypher(
        "MATCH (p)-[r:INPUT]->(o:Point {id:$o}) "
        "RETURN r.idx, coalesce(p.id, p.eventId) ORDER BY r.idx",
        o=alias_op_id)
    assert replayed_edges == [[0, node_id], [1, claim]], replayed_edges
    assert replayed_inputs == [[0, node_id], [1, claim]], replayed_inputs


def test_a_dual_key_event_retires_and_cascades_by_its_eventId_alias(lane):
    """#16919: a dual-key :Event (id=X, eventId=Y) addressed by its eventId is
    canonicalized at the lifecycle doors — retiring it as a member, and deleting
    it as a set source."""
    source_node, source_alias = "decision-node-S", "decision-alias-S"
    member_node, member_alias = "decision-node-M", "decision-alias-M"
    for name, alias in ((source_node, source_alias),
                        (member_node, member_alias)):
        lane.cypher(
            "CREATE (e:Event {id:$id, eventId:$alias, eventKind:'decision', "
            "status:'live'})",
            id=name, alias=alias)
    build = lane.point("build")

    created = lane.write(operation="add", word="mutuallyExclusive",
                         source=source_alias, members=[build, member_alias])
    assert created["ok"], created
    assert _receipt(created) == (
        "set created · 2 members · nand · mutuallyExclusive · 3 couplings added")
    assert len(lane.operators(label="mutuallyExclusive")) == 3

    retired = lane.write(operation="retire", word="mutuallyExclusive",
                         source=source_alias, retire=[member_alias])
    assert retired["ok"], retired
    assert _receipt(retired) == "retired 1 · 2 couplings removed · now 1 live"
    assert len(lane.operators(label="mutuallyExclusive")) == 1

    # The delete arm's bool is pre-existing behaviour (`_delete` already resolved
    # :Event by `eventId` before this change); the discriminating assertion is the
    # cascade receipt below, which carries the CANONICAL id.
    lane.sdk.delete_knowledge(source_alias)
    assert lane.sdk.last_choice_set_receipt == (
        f"1 couplings removed · deleting event:{source_node}"), (
            lane.sdk.last_choice_set_receipt)
    assert lane.operators(label="mutuallyExclusive") == []


def test_a_dual_key_event_currency_change_by_its_eventId_alias_rederives_the_set(lane):
    """#16919: a currency write addressed by a dual-key :Event's `eventId` alias
    reaches the set the canonical id sources — the pre-existing draft source
    prices no pairs, promotion re-derives all 3, and the receipt names the
    canonical id (the same spelling the delete cascade uses)."""
    node_id, alias_id = "decision-node-C", "decision-alias-C"
    lane.cypher(
        "CREATE (e:Event {id:$id, eventId:$alias, eventKind:'decision', "
        "status:'draft'})",
        id=node_id, alias=alias_id)
    build, buy = lane.point("build"), lane.point("buy")

    created = lane.write(operation="add", word="mutuallyExclusive",
                         source=alias_id, members=[build, buy])
    assert created["ok"], created
    assert lane.operators(label="mutuallyExclusive") == []

    reply = lane.sdk.update_knowledge(alias_id, status="live")

    assert (reply.get("choice_sets") or "") == (
        f"3 couplings added · promoting {node_id}"), reply
    assert len(lane.operators(label="mutuallyExclusive")) == 3


def test_an_exact_point_id_is_not_shadowed_by_an_event_eventId_alias(lane):
    """#16919: when a :Point's exact `id` string equals an :Event's `eventId`,
    the exact id wins in both readers — `read_nodes` and `_probe_operator_endpoints`
    agree (Point rows first, first mapping wins)."""
    point_id = lane.point("collision point")
    lane.cypher(
        "CREATE (e:Event {id:$node, eventId:$alias, eventKind:'decision', "
        "status:'live'})",
        node="decision-node-collide", alias=point_id)
    proj = lane.sdk._get_proj()

    assert cs.read_nodes(proj, [point_id])[point_id].id == point_id
    _existing, point_ids, _classes, canonical_ids = (
        lane.sdk._probe_operator_endpoints(proj, [point_id]))
    assert canonical_ids[point_id] == point_id, canonical_ids
    assert point_id in point_ids

    other_point = lane.point("other claim")
    created = lane.sdk._create_operator("NAND", point_id, [other_point])
    assert created and created.get("id"), created
    op_id = created["id"]

    def _assert_single_target() -> None:
        nand_targets = lane.cypher(
            "MATCH (o:Point {id:$o})-[r:NAND {idx:0}]->(s) RETURN coalesce(s.id, s.eventId)",
            o=op_id)
        input_sources = lane.cypher(
            "MATCH (s)-[r:INPUT {idx:0}]->(o:Point {id:$o}) RETURN coalesce(s.id, s.eventId)",
            o=op_id)
        event_edges = lane.cypher(
            "MATCH (e:Event {id:'decision-node-collide'})-[r]-(o:Point {id:$o}) RETURN count(r)",
            o=op_id)[0][0]
        assert nand_targets == [[point_id]], nand_targets
        assert input_sources == [[point_id]], input_sources
        assert event_edges == 0, event_edges

    _assert_single_target()

    from tortoise.log import EventLog, read_for_replay
    from tortoise.projection import _replay_write_scope
    with _replay_write_scope():
        lane.cypher("MATCH (o:Point {id:$o})-[r:NAND|INPUT]-() DELETE r", o=op_id)
        replayed = 0
        for rec in read_for_replay(EventLog(str(lane.events / "events.jsonl"))):
            if rec.get("type") == "OperatorAdded":
                proj.apply(rec)
                replayed += 1
        assert replayed == 1
    _assert_single_target()


# ══════════════════════════════════════════════════════════════════════════
# Refusals — §9: source rules · refusals · refused write is inert
# ══════════════════════════════════════════════════════════════════════════

def test_a_charged_word_at_a_market_is_refused_as_market_source_charged(lane):
    """§9 `source rules`: `market source charged` — a market carries no stored
    belief, and the third part names the performable route."""
    market = lane.market()

    result = lane.write(operation="add", word="mutuallyExclusive", source=market,
                        members=[lane.point("Primitive")])

    assert not result["ok"]
    assert cs.REFUSAL_MARKET_CHARGED in _receipt(result)
    assert "source a `NAND` set at your product" in _receipt(result)
    assert lane.members(market) == []
    assert lane.operators() == []


def test_feature_vs_feature_at_a_product_is_word_not_permitted(lane):
    """§9 `source rules`: feature-vs-feature on a product → `word not permitted for
    this source`, refused BEFORE any write — the pair already carries `hasPart`."""
    product = lane.product()
    one, two = lane.feature("pdf parse"), lane.feature("vector recall")

    result = lane.write(operation="add", word="mutuallyExclusive", source=product,
                        members=[one, two])

    assert not result["ok"]
    assert cs.REFUSAL_WORD_NOT_PERMITTED in _receipt(result)
    assert "decision event" in _receipt(result)
    assert lane.operators() == []
    assert lane.members(product) == []


def test_a_SYNONYM_lands_on_its_canonical_word_and_is_ECHOED(lane):
    """⛔ The smallest grammar, with the older spellings kept usable (#15195).

    `options` / `competesWith` are SYNONYMS of `mutuallyExclusive`, and
    `participants` / `partner` of `hasMember`. They are normalised at the door and
    the reply ECHOES what the word became (AX rule 1 class 2: a meaning we supply
    is never silent) — so no caller is broken by the collapse, and no caller is
    left guessing which relation its word landed on.
    """
    me = lane.product()
    rival = lane.point("Primitive")

    result = lane.write(operation="add", word="competesWith", source=me,
                        members=[rival])

    assert result["ok"], result
    assert result["word_echo"] == {"asked": "competesWith",
                                   "stored": "mutuallyExclusive"}, result
    assert "mutuallyExclusive" in _receipt(result), result
    # the SET stores the canonical word, so the read names it too
    assert "mutuallyExclusive" in lane.read(read="browse")["receipt"]


def test_chosen_is_REDIRECTED_to_the_selection_edges(lane):
    """`chosen` has no relation behind it: what a decision settled is its
    `selectedIn` edges. The refusal names the call to make."""
    decision = lane.event("q3")
    with pytest.raises(cs.SchemaUsageError) as excinfo:
        lane.write(operation="add", word="chosen", source=decision,
                   members=[lane.point("buy")])
    message = str(excinfo.value)
    assert "selectedIn" in message, message
    assert "WHAT TO DO" in message, message


def test_a_pair_already_priced_by_no_set_names_the_operator(lane):
    """§7.6 `pair already priced`: when no set owns the conflicting operator the
    identifier is `by operator <id> (no set)` — and the third part is performable."""
    me = lane.product()
    rival = lane.point("Primitive")
    # An IMPL operator over (me, rival), written by nothing's set.
    conflicting = lane.sdk._create_operator("IMPL", me, [rival])

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[rival])

    assert not result["ok"]
    assert cs.REFUSAL_PAIR_PRICED in _receipt(result)
    assert f"by operator {conflicting['id']} (no set)" in _receipt(result)
    assert lane.members(me) == []


def test_a_pair_already_priced_by_a_set_names_that_set(lane):
    """§7.6: when the journal owns the operator the identifier nests inside the
    reason — `<source> · <word> (<setId>)`."""
    me = lane.product()
    rival = lane.point("Primitive")
    owned = lane.write(operation="add", word="mutuallyExclusive", source=me,
                       members=[rival])

    result = lane.write(operation="add", word="hasPart", source=me, members=[rival])

    assert not result["ok"]
    assert cs.REFUSAL_PAIR_PRICED in _receipt(result)
    assert f"in set {me} · mutuallyExclusive ({owned['set_id']})" in _receipt(result)
    assert "record it there" in _receipt(result)


def test_a_bare_edge_of_a_different_type_is_its_own_state(lane):
    """§7.6 `pair carries a bare edge`: a different state from `pair already
    priced`, with its own performable third part."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.sdk._create_direct_edge("NAND", me, rival)

    result = lane.write(operation="add", word="hasPart", source=me, members=[rival])

    assert not result["ok"]
    assert cs.REFUSAL_BARE_EDGE in _receipt(result)
    assert "remove the direct edge first" in _receipt(result)


def test_a_derived_claim_may_not_be_coupled_to_an_asserted_one(lane):
    """§7.6 `derived over asserted` (#2351) — the third pre-flight state, named."""
    me = lane.product()
    derived = lane.point("computed rival", claim_class="derived")

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[derived])

    assert not result["ok"]
    assert cs.REFUSAL_DERIVED_OVER_ASSERTED in _receipt(result)
    assert "#2351" in _receipt(result)
    assert lane.members(me) == []


def test_a_refused_write_is_inert(lane):
    """§9 `refused write is inert`: nothing touched — no journal record, no edge, no
    operator — and the `member unresolved` lines are SUPPRESSED, because a refusal is
    reported ALONE."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    records_before = sorted(lane.set_records())
    operators_before = lane.operators()

    result = lane.write(operation="add", word="hasPart", source=me,
                        members=[rival, "a name that matches nothing"])

    assert not result["ok"]
    assert cs.REFUSAL_PAIR_PRICED in _receipt(result)
    assert cs.REFUSAL_MEMBER_UNRESOLVED not in _receipt(result)
    assert sorted(lane.set_records()) == records_before
    assert lane.operators() == operators_before


def test_the_source_is_never_a_member(lane):
    """§7.6 `source listed as a member`."""
    me = lane.product()

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[me])

    assert not result["ok"]
    assert cs.REFUSAL_SOURCE_AS_MEMBER in _receipt(result)


def test_a_write_that_resolves_no_members_writes_nothing(lane):
    """§9 `zero resolved members`: no `setCreated` row, no edge, no operator — so a
    retry cannot litter the journal with a drained set."""
    me = lane.product()

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=["nope", "also nope"])

    assert not result["ok"]
    assert _receipt(result).count(cs.REFUSAL_MEMBER_UNRESOLVED) == 2
    assert lane.set_records() == []
    assert lane.members(me) == []


def test_a_partial_write_lands_and_expands_the_resolved_members(lane):
    """§9 `partial write`: two resolved members land (edges + live members) AND are
    expanded — their couplings created and counted — while the reply names the one
    that did not resolve."""
    me = lane.product()
    a, b = lane.point("Primitive"), lane.point("Mem0")

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[a, "no such entity", b])

    assert result["ok"], result
    lines = _receipt(result).splitlines()
    assert lines[0] == "set created · 2 members · nand · mutuallyExclusive · 3 couplings added"
    assert cs.REFUSAL_MEMBER_UNRESOLVED in lines[1]
    assert lane.members(me) == sorted([a, b])
    assert len(lane.operators(label="mutuallyExclusive")) == 3


def test_an_ambiguous_member_name_is_member_unresolved(lane):
    """`<name>` matched 2+ entities is `member unresolved`, exactly like 0."""
    me = lane.product()
    lane.point("Twin")
    # #15700: an authored repeat folds by default; the premise here is TWO
    # entities sharing a name (which is what makes the name ambiguous), so the
    # twin is asked for explicitly.
    lane.point("Twin", dedup=False)

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=["Twin"])

    assert not result["ok"]
    assert cs.REFUSAL_MEMBER_UNRESOLVED in _receipt(result)


def test_a_journal_less_build_refuses_and_writes_nothing(lane, tmp_path):
    """§9 `journal-less build`: with no event log the `set` verb returns
    `journal unavailable` and writes no `hasMember` edge and no operator — a set
    whose membership cannot survive a rebuild is not a set."""
    bare = TortoiseSDK(db_path=str(tmp_path / "no_journal.db"))
    try:
        me = bare._create_point("statement", "Tortoise")["id"]
        rival = bare._create_point("statement", "Primitive")["id"]
        assert bare._get_event_log() is None

        result = bare._choice_set_write(operation="add", word="mutuallyExclusive",
                                        source=me, members=[rival])

        assert not result["ok"]
        assert cs.REFUSAL_JOURNAL_UNAVAILABLE in result["receipt"]
        rows = bare._get_proj().g.query(
            "MATCH (s)-[:hasMember]->(m) RETURN count(*)").result_set
        assert rows[0][0] == 0
        rows = bare._get_proj().g.query(
            "MATCH (o:Point) WHERE o.is_operator = true RETURN count(o)").result_set
        assert rows[0][0] == 0
    finally:
        bare.close()


def test_a_source_that_matches_nothing_is_source_unresolved(lane):
    """§7.6 `source unresolved` — a CALLER-SUPPLIED source; omission resolves the
    anchor and is a different state."""
    result = lane.write(operation="add", word="mutuallyExclusive",
                        source="no such entity", members=[lane.point("X")])

    assert not result["ok"]
    assert cs.REFUSAL_SOURCE_UNRESOLVED in _receipt(result)


# ══════════════════════════════════════════════════════════════════════════
# Addressing — §9: set-addressed arguments · source-omitted write · schema
# ══════════════════════════════════════════════════════════════════════════

def test_a_set_addressed_retire_needs_no_source(lane):
    """§9 `set-addressed arguments`: `retire(set=<id>)` is accepted with `source`
    omitted, and a stale `source` beside a `set` raises neither `source unresolved`
    nor `anchor absent`."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])

    result = lane.write(operation="retire", set=created["set_id"],
                        source="a stale source that matches nothing", retire=[rival])

    assert result["ok"], result
    # ⛔ §6.3 pins ONE noun for couplings — `couplings`, never `coupling` — so the
    # singular count keeps the plural noun (`1 pair skipped` is the other rule).
    assert _receipt(result) == "retired 1 · 1 couplings removed · now 0 live"


def test_a_retire_that_retires_nothing_says_retired_zero_and_only_drains(lane):
    """§6.3's carve-out: `retired 0` alone on a live set, `retired 0 · now 0 live`
    when the addressed set ends drained — and a `(source, word)` address with no
    `setCreated` record is `unknown set or word` instead."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])

    live = lane.write(operation="retire", set=created["set_id"], retire=[])
    assert _receipt(live) == "retired 0"
    lane.write(operation="retire", set=created["set_id"], retire=[rival])
    drained = lane.write(operation="retire", set=created["set_id"], retire=[])
    assert _receipt(drained) == "retired 0 · now 0 live"

    # A DRAINED but RECORDED set is NOT `unknown set or word` (§7.1): the retry of
    # a completed retire must reach §6.3's carve-out, or the caller is told the set
    # does not exist and has no route to discover it (a drained set is not
    # resolvable, so `browse` cannot show its id).
    again = lane.write(operation="retire", word="mutuallyExclusive", source=me,
                       retire=[])
    assert again["ok"], _receipt(again)
    assert _receipt(again) == "retired 0 · now 0 live"

    # The NO-RECORD state is the one that refuses.
    missing = lane.write(operation="retire", word="mutuallyExclusive",
                         source=lane.point("Mem0"), retire=[])
    assert not missing["ok"]
    assert cs.REFUSAL_UNKNOWN_SET in _receipt(missing)


def test_an_unknown_set_id_is_unknown_set_or_word(lane):
    """§7.6: an id with NO `setCreated` record is `unknown set or word`; a recorded
    id of the right kind that merely has no live member is NOT."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])

    absent = lane.write(operation="retire", set="cs_does_not_exist", retire=[])
    assert not absent["ok"]
    assert cs.REFUSAL_UNKNOWN_SET in _receipt(absent)

    lane.write(operation="retire", set=created["set_id"], retire=[rival])
    # Drained, but the record exists: a READ returns the empty receipt.
    empty = lane.read(read="competitors", set=created["set_id"])
    assert empty["ok"]
    assert empty["receipt"] == "0 competitors"


def test_set_is_a_schema_error_on_add_merge_and_browse(lane):
    """§7.1: `set` on `add`/`merge`/`browse` is a schema usage error — the parameter
    is not accepted for those operations, it emits NO refusal text, and it is not one
    of §7.6's fifteen states."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])

    for operation in ("add", "merge"):
        with pytest.raises(cs.SchemaUsageError):
            lane.write(operation=operation, set=created["set_id"], word="mutuallyExclusive",
                       source=me, members=[rival])
    with pytest.raises(cs.SchemaUsageError):
        lane.read(read="browse", set=created["set_id"])


def test_schema_usage_errors_emit_no_refusal_text(lane):
    """§7.4: `members: []`, `participants` with neither `set` nor `source`, and
    `decision` with neither `set` nor `decision` fail schema validation — they are
    usage errors, never a §7.6 state and never a silent empty answer."""
    me = lane.product()

    with pytest.raises(cs.SchemaUsageError):
        lane.write(operation="add", word="mutuallyExclusive", source=me, members=[])
    with pytest.raises(cs.SchemaUsageError):
        lane.write(operation="add", word="nonsense", source=me, members=["x"])
    with pytest.raises(cs.SchemaUsageError):
        lane.read(read="participants")
    with pytest.raises(cs.SchemaUsageError):
        lane.read(read="decision")
    with pytest.raises(cs.SchemaUsageError):
        lane.read(read="browse", source=me)
    with pytest.raises(cs.SchemaUsageError):
        lane.read(read="not-a-selector")


def test_a_source_omitted_write_resolves_the_seeded_organisation_anchor(lane):
    """§9 `source-omitted write`: `add` with `source` omitted resolves the seeded
    organisation anchor; an anchor-less graph fires `anchor absent` and writes
    nothing."""
    from tortoise.onboarding import seed

    absent = lane.write(operation="add", word="mutuallyExclusive",
                        members=[lane.point("Primitive")])
    assert not absent["ok"]
    assert cs.REFUSAL_ANCHOR_ABSENT in _receipt(absent)
    assert lane.set_records() == []

    org = lane.sdk.create_entity(
        "subject", "Acme Corp", subjectKind=seed.ORG_ANCHOR_KIND,
        org_id="org_1")["node"]["id"]
    result = lane.write(operation="add", word="mutuallyExclusive",
                        members=[lane.point("Primitive")])
    assert result["ok"], result
    assert lane.members(org) != []

    read = lane.read(read="competitors")
    assert read["receipt"].splitlines()[0] == "1 competitor"


def test_an_ambiguous_anchor_lists_both_ids_when_the_names_collide(lane):
    """§7.6 `anchor ambiguous`: distinguishable by name, or — when the names
    collide — only by id, so the ids are shown."""
    from tortoise.onboarding import seed

    for name, org_ref in (("Acme Corp", "a"), ("Umbrella Inc", "b")):
        lane.sdk.create_entity("subject", name,
                               subjectKind=seed.ORG_ANCHOR_KIND,
                               org_id=org_ref)

    result = lane.read(read="competitors")

    assert not result["ok"]
    assert cs.REFUSAL_ANCHOR_AMBIGUOUS in _receipt(result)
    assert "2 organisation anchors are recorded" in _receipt(result)
    for name in ("Acme Corp", "Umbrella Inc"):
        assert name in _receipt(result)
    assert "say which is us" in _receipt(result)


def test_a_decision_addressed_by_set_carries_both_halves(lane):
    """§9: `decision` with `set` present resolves the decision event from that
    set's `setCreated.source` and reads the SELECTION at that source, so the
    receipt always carries both halves; a supplied `decision` is ignored."""
    decision = lane.event("q3")
    build, buy = lane.point("build"), lane.point("buy")
    options = lane.write(operation="add", word="mutuallyExclusive",
                         source=decision, members=[build, buy])
    lane.sdk.link_entities("selectedIn", buy, decision)

    receipt = lane.read(read="decision", set=options["set_id"],
                        decision="ignored")["receipt"]

    assert receipt.splitlines()[0].startswith(
        "alternatives: 2 (nand) · selected: 1 — "), receipt
    assert "buy" in receipt.splitlines()[0], receipt


def test_a_set_addressed_read_tests_the_word_first(lane):
    """§9 `set-addressed read word`: each read accepts only its own word's set —
    a mismatch is `unknown set or word`, so `competitors(set=<participants set>)`
    never returns a count under the wrong label."""
    market = lane.market()
    participants = lane.write(
        operation="add", word="hasMember", source=market,
        members=[lane.point("Tortoise")])

    mismatched = lane.read(read="competitors", set=participants["set_id"])
    assert not mismatched["ok"]
    assert cs.REFUSAL_UNKNOWN_SET in _receipt(mismatched)

    matched = lane.read(read="participants", set=participants["set_id"])
    assert matched["ok"]
    assert matched["receipt"].splitlines()[0] == "1 candidates · not competitors"


# ══════════════════════════════════════════════════════════════════════════
# The reads — §9: reads · read-line templates · read filtering
# ══════════════════════════════════════════════════════════════════════════

def test_browse_prints_one_line_per_set_with_its_set_id(lane):
    """§9 `reads`: browse returns one line per set carrying its `setId`, plus a
    summary line; an empty graph names the call that starts a landscape."""
    empty = lane.read(read="browse")
    assert empty["receipt"] == (
        'no sets recorded · start one with set(operation="add", '
        'source=<your product>, members=[…], word="mutuallyExclusive")')

    me = lane.product()
    market = lane.market("dev tools")
    first = lane.write(operation="add", word="mutuallyExclusive", source=me,
                       members=[lane.point("Primitive")])
    second = lane.write(operation="add", word="hasMember", source=market,
                        members=[lane.point("Mem0"), lane.point("Zep")])

    lines = lane.read(read="browse")["receipt"].splitlines()
    assert f"Tortoise | mutuallyExclusive | nand | 1 member | {first['set_id']}" in lines
    assert f"dev tools | hasMember | none | 2 members | {second['set_id']}" in lines
    assert lines[-1] == "2 sets · 3 members across them"


def test_competitors_counts_and_names_the_shared_sets(lane):
    """§9 `reads` + `read-line templates`: each competitor line carries its
    shared-set count, the zero form is `shares 0 sets with us`, and the line NEVER
    uses the `in <word>` template."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    lane.write(operation="add", word="partner", source=other_product(lane),
               members=[lane.point("Acme")])

    lines = lane.read(read="competitors", source=me)["receipt"].splitlines()
    assert lines[0] == "1 competitor"
    assert lines[1] == "Primitive · shares 1 set with us: mutuallyExclusive (Tortoise)"
    assert " · in " not in lines[1]


def other_product(lane, name="El Dato"):
    return lane.product(name)


def test_a_competitors_read_against_a_source_with_no_set_is_an_empty_receipt(lane):
    """§9 `reads`: never `unknown set or word` — an empty receipt, and the candidate
    form keeps its discriminator so a candidate count is not read as a competitor
    count."""
    me = lane.product()
    market = lane.market()

    assert lane.read(read="competitors", source=me)["receipt"] == "0 competitors"
    assert lane.read(read="participants", source=market)["receipt"] == (
        "0 candidates · not competitors")


def test_participants_names_candidates_with_the_source_not_the_set_id(lane):
    """§9 `read-line templates`: a participants line is `<member> · in participants
    (<source>)` — the source, not the setId — and candidates are never called
    competitors."""
    market = lane.market("agent memory")
    lane.write(operation="add", word="hasMember", source=market,
               members=[lane.point("Tortoise"), lane.point("Primitive")])

    receipt = lane.read(read="participants", source=market)["receipt"]
    lines = receipt.splitlines()
    assert lines[0] == "2 candidates · not competitors"
    assert "Tortoise · in hasMember (agent memory)" in lines
    # A candidate is never rendered by the competitors template.
    assert "· shares " not in receipt


def test_a_draft_member_is_shown_and_labelled(lane):
    """§9 `read filtering`: a `draft` member is RETURNED for labelling rather than
    hidden — `include_draft=True` on the shipped currency predicate — and it prices
    no pairs until promoted."""
    me = lane.product()
    draft = lane.point("maybe a rival", status="draft")

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[draft])

    assert result["ok"], result
    # A draft is in `N members` and prices NOTHING until promoted (§6.3).
    assert _receipt(result) == "set created · 1 member · nand · mutuallyExclusive"
    assert lane.operators(label="mutuallyExclusive") == []
    assert "maybe a rival" in lane.read(read="competitors", source=me)["receipt"]


def test_hidden_members_are_bucketed_by_the_word_that_hid_them(lane):
    """§9 `read filtering`: each bucket counted and named — a terminal status, a
    closed position, and a hard-deleted member folded as `retired`."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])

    closed = lane.point("a closed thing")
    lane.cypher("MATCH (n:Point {id:$id}) SET n.isClosed = true", id=closed)
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[closed])

    lane.write(operation="retire", word="mutuallyExclusive", source=me, retire=[rival])

    receipt = lane.read(read="competitors", source=me)["receipt"]
    assert receipt.splitlines()[0] == "0 competitors"
    assert "1 ended (closed 1)" in receipt
    assert "Primitive" not in receipt

    # A member whose NODE disappears (a partial close, or a hard delete that
    # bypassed the cascade) folds as `retired`, never as a live member with no node.
    ghost = lane.point("a ghost")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[ghost])
    lane.cypher("MATCH (n:Point {id:$id}) DETACH DELETE n", id=ghost)
    receipt = lane.read(read="competitors", source=me)["receipt"]
    # Both hidden members are still counted, each by the word that hid it — the
    # journal's `retired` for the ghost, `closed` for the position end.
    assert "2 ended (closed 1, retired 1)" in receipt


def test_a_listed_source_with_two_sets_addresses_each_by_set(lane):
    """§7.4/§9 `drained then extended`: a drained set is not resolvable, so the next
    `add` MINTS a new setId and reports `set created`; the drained id still answers
    a `set`-addressed read with the empty receipt."""
    me = lane.product()
    rival = lane.point("Primitive")
    old = lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    lane.write(operation="retire", set=old["set_id"], retire=[rival])

    fresh = lane.write(operation="add", word="mutuallyExclusive", source=me,
                       members=[lane.point("Mem0")])

    assert fresh["set_id"] != old["set_id"]
    assert _receipt(fresh).startswith("set created · 1 member")
    browse = lane.read(read="browse")["receipt"].splitlines()
    assert len([line for line in browse if "mutuallyExclusive" in line]) == 1
    assert lane.read(read="competitors", set=old["set_id"])["receipt"] == (
        "0 competitors")


# ══════════════════════════════════════════════════════════════════════════
# Merge — §9: merge · merge on a set it drains · interrupted merge, re-run
# ══════════════════════════════════════════════════════════════════════════

def test_a_merge_reports_both_halves_in_one_receipt(lane):
    """§9 `merge`: one receipt carrying every event, retire-first; the coupling
    counts are ACTUAL pair operations, not a net delta."""
    me = lane.product()
    rivals = [lane.point(name) for name in
              ("Primitive", "Mem0", "Zep", "Anthropic", "Cohere")]
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=rivals)
    merged = lane.point("Primitive-Mem0")
    assert len(lane.operators(label="mutuallyExclusive")) == 15  # 5 + C(5,2)

    result = lane.write(operation="merge", word="mutuallyExclusive", source=me,
                        members=[merged], retire=[rivals[0], rivals[1]])

    assert result["ok"], result
    # The COUPLING counts are actual pair operations, never a net delta: retiring
    # two of five removes every pair incident to either (2 source pairs + the pair
    # between them + 3 + 3 = 9), and adding one to the remaining three adds
    # 4 (1 source pair + 3 member pairs): 6 → 10.
    assert _receipt(result) == (
        "retired 2 · added 1 · 9 couplings removed · 4 couplings added · "
        "now 4 live · merging into " + me)
    assert len(lane.operators(label="mutuallyExclusive")) == 4 + 6


def test_a_merge_that_drains_the_set_keeps_its_entry_set_id(lane):
    """§9 `merge on a set it drains`: retiring EVERY live member and adding in the
    SAME call completes on the set's ENTRY setId — no second `setCreated` row, and
    the receipt is the NON-create form ending `merging into <entity>`."""
    me = lane.product()
    one, two = lane.point("Primitive"), lane.point("Mem0")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[one, two])
    records_before = len(lane.set_records(cs.SET_CREATED))

    result = lane.write(operation="merge", word="mutuallyExclusive", source=me,
                        members=[lane.point("MergedCo")], retire=[one, two])

    assert result["ok"], result
    assert result["set_id"] == created["set_id"]
    assert "merging into" in _receipt(result)
    assert "set created" not in _receipt(result)
    assert len(lane.set_records(cs.SET_CREATED)) == records_before


def test_an_interrupted_merge_rerun_is_a_create_on_a_new_set_id(lane):
    """§9 `interrupted merge, re-run`: a merge whose retire half drained the set and
    then died re-runs as a CREATE (`set created · 1 member · …`) under a NEW setId,
    never as `merging into …`."""
    me = lane.product()
    one = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[one])
    # The interrupt, reproduced at its observable state: the retire half landed.
    lane.write(operation="retire", set=created["set_id"], retire=[one])

    result = lane.write(operation="merge", word="mutuallyExclusive", source=me,
                        members=[lane.point("MergedCo")], retire=[])

    assert result["ok"], result
    assert result["set_id"] != created["set_id"]
    assert _receipt(result).startswith("set created · 1 member · nand · mutuallyExclusive")
    assert "merging into" not in _receipt(result)


# ══════════════════════════════════════════════════════════════════════════
# Currency — §9: expansion on promotion · expansion DIFF · terminal doors ·
# direct currency write · non-current source · resurrection
# ══════════════════════════════════════════════════════════════════════════

def test_expansion_on_promotion_prices_a_draft_member(lane):
    """§9 `expansion on promotion`: a `draft` member has no pairs; on promotion its
    pairs appear with NO second set write, counted in that currency write's own
    receipt."""
    me = lane.product()
    live = lane.point("Primitive")
    draft = lane.point("Mem0", status="draft")
    lane.write(operation="add", word="mutuallyExclusive", source=me,
               members=[live, draft])
    assert len(lane.operators(label="mutuallyExclusive")) == 1  # source↔live only

    reply = lane.sdk.update_knowledge(draft, status="live")

    assert reply.get("choice_sets") == "2 couplings added · promoting " + draft
    assert len(lane.operators(label="mutuallyExclusive")) == 3  # 2 + C(2,2)


def test_expansion_skips_a_conflicting_pair_and_reports_the_reason(lane):
    """§9 `expansion on promotion`: a pair another set prices with a DIFFERENT
    mechanism is SKIPPED and reported in the receipt, not written — and the
    couplings it did add are counted in the same receipt."""
    me = lane.product()
    keeper = lane.point("Primitive")
    draft = lane.point("Mem0", status="draft")
    lane.write(operation="add", word="mutuallyExclusive", source=me,
               members=[keeper, draft])
    assert len(lane.operators(label="mutuallyExclusive")) == 1  # source↔keeper only
    # A conflicting operator over the member↔member pair the promotion will price:
    # IMPL, and it belongs to no set. (The mechanism set is CLOSED, so the pair
    # cannot carry the set's NAND — that is exactly what the skip reports.)
    lane.sdk._create_operator("IMPL", keeper, [draft])

    reply = lane.sdk.update_knowledge(draft, status="live")
    note = reply.get("choice_sets") or ""

    assert "1 couplings added" in note, reply
    assert "1 pair skipped (priced by operator" in note, reply
    assert "promoting" in note
    assert len(lane.operators(label="mutuallyExclusive")) == 2  # source↔draft added


# 2. the DIFF test membership assertion



def test_expansion_is_a_diff_that_keeps_the_operator_id_and_mitigations(lane):
    """§9 `expansion DIFF`: after a promotion that KEEPS a pair, that pair still
    carries the SAME operator id and its mitigations; only pairs the fold no longer
    produces are deleted and counted."""
    me = lane.product()
    keeper = lane.point("Primitive")
    draft = lane.point("Mem0", status="draft")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[keeper])
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[draft])
    (op_id,) = lane.cypher(
        "MATCH (o:Point)-[:NAND]->(m:Point) WHERE o.label = 'mutuallyExclusive' "
        "AND m.id = $id RETURN o.id", id=keeper)[0]
    mitigation = lane.point("why they exclude each other")
    lane.cypher("MATCH (m:Point {id:$m}) MATCH (o:Point {id:$o}) "
               "MERGE (o)-[:mitigated_by]->(m)", m=mitigation, o=op_id)

    lane.sdk.update_knowledge(draft, status="live")

    still = lane.cypher(
        "MATCH (o:Point)-[:NAND]->(m:Point) WHERE o.label = 'mutuallyExclusive' "
        "AND m.id = $id RETURN o.id", id=keeper)
    assert op_id in [row[0] for row in still], (
        "the pair the fold still produces must keep its operator id")
    damped = lane.cypher(
        "MATCH (o:Point {id:$o})-[:mitigated_by]->(m:Point) RETURN m.id", o=op_id)
    assert [row[0] for row in damped] == [mitigation]


def test_a_retracted_member_loses_its_pairs_and_they_are_counted(lane):
    """§9 `terminal doors`: `retract` re-derives exactly as `deprecate` does — a
    retracted member's pairs are deleted and counted, and no operator retains a
    member every read hides."""
    me = lane.product()
    one, two = lane.point("Primitive"), lane.point("Mem0")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[one, two])
    assert len(lane.operators(label="mutuallyExclusive")) == 3

    reply = lane.sdk.update_knowledge(one, valid_until="2026-01-01")

    assert reply.get("choice_sets") == "2 couplings removed · retracting " + one
    assert len(lane.operators(label="mutuallyExclusive")) == 1
    assert lane.read(read="competitors", source=me)["receipt"].splitlines()[0] == (
        "1 competitor")


def test_a_deprecated_member_is_hidden_and_its_pairs_removed(lane):
    """§9 `direct currency write`: deprecating a member directly deletes only that
    set's pair operators and counts them."""
    me = lane.product()
    one, two = lane.point("Primitive"), lane.point("Mem0")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[one, two])

    reply = lane.sdk.update_knowledge(one, status="deprecated")

    assert (reply.get("choice_sets") or "").startswith("2 couplings removed")
    assert (reply.get("choice_sets") or "").endswith("deprecating " + one)
    assert lane.read(read="competitors", source=me)["receipt"].splitlines() == [
        "1 competitor",
        "Mem0 · shares 1 set with us: mutuallyExclusive (Tortoise)",
        "1 ended (deprecated 1)",
    ]


def test_a_renamed_member_says_sets_unchanged(lane):
    """§9 `entity rename`: emits `sets unchanged` and touches no set."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    before = lane.operators()

    reply = lane.sdk.update_knowledge(rival, summary="a renamed rival")

    assert reply.get("choice_sets") == cs.RENAME_RECEIPT
    assert lane.operators() == before
    assert lane.members(me) == [rival]


def test_a_non_current_source_projects_no_pairs_and_still_renders(lane):
    """§9 `non-current source`, both directions: 0 pairs, the browse line carries the
    source's terminal word, members counted not bucketed — and on that source's
    PROMOTION its pairs are added and counted, with no second `set` write."""
    # Direction 1 — a NON-CURRENT source projects no pairs, and its promotion adds
    # them. A `draft` source is the non-current state for which the entity door
    # still offers a route back (a terminal `:Object` is final by ONTOLOGY §4.3, and
    # that refusal is the entity door's, not this feature's).
    draft_source = lane.sdk.create_entity(
        "object", "El Dato", objectKind="product-strategy:product",
        status="draft")["node"]["id"]
    rivals = [lane.point("Primitive"), lane.point("Mem0")]
    lane.write(operation="add", word="mutuallyExclusive", source=draft_source,
               members=rivals)
    assert lane.operators(label="mutuallyExclusive") == [], (
        "a non-current source projects NO pairs")

    reply = lane.sdk.update_knowledge(draft_source, status="live")

    assert (reply.get("choice_sets") or "") == (
        "3 couplings added · promoting " + draft_source)
    assert len(lane.operators(label="mutuallyExclusive")) == 3

    # Direction 2 — a TERMINAL source deletes the whole set's pairs and its
    # memberships still render: the browse line carries the source's own terminal
    # word, and the members are COUNTED, not bucketed (they themselves are current).
    me = lane.product()
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=rivals)

    reply = lane.sdk.update_knowledge(me, status="deprecated")

    assert (reply.get("choice_sets") or "") == (
        "3 couplings removed · deprecating " + me)
    assert len(lane.operators(label="mutuallyExclusive")) == 3  # only the other set's
    browse = lane.read(read="browse")["receipt"]
    assert "Tortoise (deprecated) | mutuallyExclusive | nand | 2 members |" in browse
    assert "ended" not in browse


def test_a_resurrected_member_is_live_again_with_re_derived_couplings(lane):
    """§9 `resurrection`: retire a member, then add it again → live again, its
    couplings re-derived and counted."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])
    lane.write(operation="retire", set=created["set_id"], retire=[rival])
    assert lane.operators(label="mutuallyExclusive") == []

    again = lane.write(operation="add", word="mutuallyExclusive", source=me,
                       members=[rival])

    assert again["ok"], again
    assert _receipt(again).startswith("set created · 1 member")
    assert len(lane.operators(label="mutuallyExclusive")) == 1


# ══════════════════════════════════════════════════════════════════════════
# Deletes — §9: deleted member · deleted source
# ══════════════════════════════════════════════════════════════════════════

def test_deleting_a_member_closes_every_set_it_was_in(lane):
    """§9 `deleted member`: a member live in two sets (a NAND and a `none`) writes
    `memberRetired` for BOTH setIds, deletes both sets' incident pairs, and leaves
    no operator input dangling."""
    me = lane.product()
    acme = lane.point("Acme")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[acme])
    lane.write(operation="add", word="partner", source=me, members=[acme])
    reply = lane.sdk.delete_knowledge(acme)
    assert reply is True

    assert lane.operators() == []
    retirements = lane.cypher(
        "MATCH (e:GraphEvent) WHERE e.type = 'MemberRetired' RETURN e.payload")
    assert len(retirements) == 2
    assert lane.read(read="competitors", source=me)["receipt"].splitlines()[0] == (
        "0 competitors")
    for line in lane.read(read="competitors", source=me)["receipt"].splitlines():
        assert "Acme" not in line


def test_deleting_a_source_closes_every_set_and_frees_the_key(lane):
    """§9 `deleted source`: the fold of EVERY setId sourced at the entity is closed,
    every one's operators are deleted and counted with the distinct mitigations lost,
    `(source, word)` becomes free, `browse` stops rendering it, and re-creating that
    id does not revive it."""
    me = lane.product()
    rivals = [lane.point("Primitive"), lane.point("Mem0")]
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=rivals)
    lane.write(operation="add", word="partner", source=me, members=[rivals[0]])
    assert len(lane.operators()) == 3

    reply = lane.sdk.delete_knowledge(me)
    assert reply is True

    assert lane.operators() == [], "every set's operators are deleted"
    closed = lane.cypher(
        "MATCH (e:GraphEvent) WHERE e.type = 'MemberRetired' RETURN e.payload")
    assert len(closed) == 3, "every live member of EVERY set sourced there"
    assert lane.read(read="browse")["receipt"].startswith("no sets recorded")
    assert lane.read(read="competitors", set=created["set_id"])["receipt"] == (
        "0 competitors")


# ══════════════════════════════════════════════════════════════════════════
# The fold — §9: rebuild parity · concurrency · ambiguity
# ══════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("change", ["none", "overlap", "edge", "member", "source"])
def test_choice_batch_rebuild_respects_carrier_lifetime(lane, change):
    from tortoise.exceptions import BundleValidationError

    sdk = lane.sdk
    source, member, extra = map(lane.product, ("Oak", "Gamma", "Pine"))
    item = {"source": source, "word": "hasMember", "members": [member]}
    # Keep another carrier alive across an edge-only deletion so the set
    # remains addressable without minting a second set for the same word.
    original = {"choice_sets": [dict(item, members=[member, extra]) if change != "none" else item]}
    other = {"choice_sets": [item]}
    first = sdk.write_knowledge_batch(original)["batch_id"]
    assert sdk.write_knowledge_batch(original)["batch_id"] == first
    if change == "edge":
        sdk._delete_structural_edge(source, member, "hasMember")
    elif change in ("member", "source"):
        key = source if change == "source" else member
        assert sdk.delete_knowledge(key)
        replacement = sdk.create_entity("object", "Replacement", _server_id=key,
                                        objectKind="product-strategy:product")
        assert replacement["node"]["id"] == key
    if change != "none":
        second = sdk.write_knowledge_batch(other)["batch_id"]
        assert second != first

    before = (lane.events / "events.jsonl").read_bytes()
    sdk._get_proj().rebuild_all(str(lane.events), confirm_destructive=True)
    tokens = lane.cypher(
        "MATCH (:Object {id:$s})-[r:hasMember]->(:Object {id:$m}) RETURN r.carrierTokens",
        s=source, m=member)
    assert len(tokens) == 1
    assert len(tokens[0][0]) == (2 if change == "overlap" else 1)
    assert "carrierToken" not in json.dumps(sdk.explore_connections(source), default=str)
    if change != "none":
        assert sdk.write_knowledge_batch(other)["batch_id"] == second
    if change in ("none", "overlap"):
        assert sdk.write_knowledge_batch(original)["batch_id"] == first
    else:
        with pytest.raises(BundleValidationError) as exc:
            sdk.write_knowledge_batch(original)
        assert "resolve unambiguously" in str(exc.value.violations)
    assert (lane.events / "events.jsonl").read_bytes() == before


def test_a_rebuild_reproduces_membership_liveness_and_charge(lane):
    """§9 `rebuild parity`: after `rebuild_all` a set's membership, liveness and
    charge are identical — including a set the journal saw retire then re-add."""
    me = lane.product()
    keep, gone, back = (lane.point(n) for n in ("Primitive", "Mem0", "Zep"))
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[keep, gone])
    lane.write(operation="retire", set=created["set_id"], retire=[gone])
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[back])
    before = lane.read(read="browse")["receipt"]
    competitors_before = lane.read(read="competitors", source=me)["receipt"]

    lane.rebuild()

    assert lane.read(read="browse")["receipt"] == before
    assert lane.read(read="competitors", source=me)["receipt"] == competitors_before
    assert len(lane.operators(label="mutuallyExclusive")) == 3


def test_a_rebuild_keeps_two_sets_per_pair_distinguishable(lane):
    """§9 `rebuild parity`: the journal's operator ids match the recreated
    operators, so retiring one set's member deletes exactly THAT set's operators and
    leaves the peer's coupling live."""
    me = lane.product()
    other = lane.product("El Dato")
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    lane.write(operation="add", word="mutuallyExclusive", source=other, members=[rival])
    assert len(lane.operators(label="mutuallyExclusive")) == 2

    lane.rebuild()

    result = lane.write(operation="retire", word="mutuallyExclusive", source=other,
                        retire=[rival])

    # ⛔ §6.3 pins ONE noun for couplings — `couplings`, never `coupling` — so the
    # singular count keeps the plural noun (`1 pair skipped` is the other rule).
    assert _receipt(result) == "retired 1 · 1 couplings removed · now 0 live"
    assert len(lane.operators(label="mutuallyExclusive")) == 1
    assert lane.read(read="competitors", source=me)["receipt"].splitlines()[0] == (
        "1 competitor")


def test_a_journal_records_the_fold_needs_are_replayed_not_dropped(lane):
    """§9 `rebuild parity` (the carrier half): the `:GraphEvent` store is wiped by a
    rebuild and re-written from the journal, and the `hasMember` edges come back, so
    a rebuilt set is the same set — not "no sets recorded" over live memberships."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])

    lane.rebuild()

    assert lane.set_records() != []
    assert lane.members(me) == [rival]
    assert len(lane.operators(label="mutuallyExclusive")) == 1


def test_two_simultaneous_appends_in_one_process_mint_one_set(lane):
    """§9 `concurrency`: two simultaneous appends IN ONE PROCESS → one set (the
    resolve-or-mint lock)."""
    me = lane.product()
    rivals = [lane.point(f"rival {i}") for i in range(4)]
    results: list[dict] = []
    errors: list[BaseException] = []

    def append(member):
        try:
            results.append(lane.write(operation="add", word="mutuallyExclusive",
                                      source=me, members=[member]))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append, args=(m,)) for m in rivals]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert all(r["ok"] for r in results), results
    assert len({r["set_id"] for r in results}) == 1
    assert len(lane.set_records(cs.SET_CREATED)) == 1
    assert len(lane.members(me)) == 4


def test_a_duplicate_set_is_refused_by_name_and_repairable_by_set(lane):
    """§9 `concurrency residual`: a duplicate is detectable as two live sets sharing
    `(source, word)`; mint-or-find REFUSES naming both ids and EACH candidate's live
    members (the only listing a word with no read selector has), and the repair —
    `retire(set=<dupId>, retire=[<those ids>])` — clears it."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])

    # The cross-process duplicate, reproduced at its observable state: a second live
    # set over one (source, word), which only a cross-process race can produce.
    duplicate = "cs_duplicate"
    cs._emit_journal(lane.sdk, cs.SET_CREATED, duplicate, source=me,
                     word="mutuallyExclusive", charge="NAND")
    cs._emit_journal(lane.sdk, cs.MEMBER_ADDED, duplicate, member=rival,
                     operator_ids=[])

    refused = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[lane.point("Mem0")])

    assert not refused["ok"]
    assert cs.REFUSAL_AMBIGUOUS_SET in _receipt(refused)
    assert duplicate in _receipt(refused)
    assert rival in _receipt(refused)

    repair = lane.write(operation="retire", set=duplicate, retire=[rival])
    assert repair["ok"], repair
    after = lane.write(operation="add", word="mutuallyExclusive", source=me,
                       members=[lane.point("Mem0")])
    assert after["ok"], after
    assert "set reused" in _receipt(after)


def test_a_partial_close_is_not_resolvable_and_the_next_add_mints(lane):
    """§9 `partial close (stale id)`: a set whose fold rows are live but whose source
    carries NO `hasMember` edge is not resolvable, is not rendered by `browse`, and
    does not make `(source, word)` ambiguous — so the next `add` emits
    `set created`, and the write that puts the edge back is what revives it."""
    me = lane.product()
    rival = lane.point("Primitive")
    created = lane.write(operation="add", word="mutuallyExclusive", source=me,
                         members=[rival])
    # The partial close: the fold rows survive, the identity arm's edges are gone.
    lane.cypher("MATCH (s)-[r:hasMember]->() WHERE s.id = $id DELETE r", id=me)
    assert lane.read(read="browse")["receipt"].startswith("no sets recorded")

    result = lane.write(operation="add", word="mutuallyExclusive", source=me,
                        members=[lane.point("Mem0")])

    assert result["ok"], result
    assert _receipt(result).startswith("set created")
    assert result["set_id"] != created["set_id"]
    rendered = lane.read(read="browse")["receipt"]
    assert rendered.count("mutuallyExclusive") == 2, rendered

    # ... and from the NEXT call on, a genuine ambiguity exists (both ids pass the
    # two-arm predicate), which is exactly the state §7.6's repair addresses.
    ambiguous = lane.write(operation="add", word="mutuallyExclusive", source=me,
                           members=[lane.point("Zep")])
    assert not ambiguous["ok"]
    assert cs.REFUSAL_AMBIGUOUS_SET in _receipt(ambiguous)


# ══════════════════════════════════════════════════════════════════════════
# Review round 1 — the five behaviours a user would hit
# ══════════════════════════════════════════════════════════════════════════


def test_a_shared_set_we_do_not_source_still_counts_as_shared(lane):
    """§3/§7.4: "the number of live sets whose membership contains BOTH" — a
    `participants` set is sourced by a MARKET, never by us, so a source-filtered
    count would render §7.4's own example as `shares 0 sets with us`."""
    me = lane.product()
    rival = lane.point("Primitive")
    market = lane.market("agent memory")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])
    lane.write(operation="add", word="hasMember", source=market,
               members=[me, rival])

    reply = lane.read(read="competitors", source=me)
    assert reply["ok"], reply
    lines = reply["receipt"].splitlines()
    rival_line = next(ln for ln in lines if ln.startswith("Primitive"))
    assert "shares 2 sets with us" in rival_line, lines
    assert "hasMember (agent memory)" in rival_line, rival_line


def test_two_pairs_skipped_for_one_reason_render_one_clause():
    """§6.3 pins `N pairs skipped · <reason>` — two pairs skipped for the SAME
    cause must aggregate into ONE clause.

    Driven at the receipt, because the engine reaches this state only through an
    identifier-less reason (a bare edge), and a bare edge cannot be written
    through a door here. The receipt IS the product behaviour: before the fix the
    renderer emitted one `1 pair skipped` clause per PAIR, which is a shape §6.3
    does not list and reports the count wrong.
    """
    from tortoise.choice_sets import _receipt

    reason = "carries a bare NAND edge"
    line = _receipt(skipped=[(1, reason), (1, reason)],
                    label="deprecating product:acme-memory")

    assert "2 pairs skipped · " + reason in line, line
    assert line.count("pairs skipped") == 1, (
        f"two pairs with one cause must be ONE clause, not one per pair: {line!r}")
    # …and the combined form keeps the parenthesised shape.
    combined = _receipt(couplings_added=1, skipped=[(1, reason), (1, reason)],
                        label="promoting product:zep")
    assert combined.count("pairs skipped") == 1, combined
    assert f"2 pairs skipped ({reason})" in combined, combined


def test_a_delete_publishes_its_coupling_receipt_to_the_caller(lane):
    """§6.3/§9 `deleted member`: the counts must reach the caller, not only a log
    line. `delete_knowledge` returns a bool, so the additive seam is the instance
    attribute this asserts."""
    me = lane.product()
    rival = lane.point("Primitive")
    keeper = lane.point("Mem0")
    lane.write(operation="add", word="mutuallyExclusive", source=me,
               members=[rival, keeper])
    assert len(lane.operators(label="mutuallyExclusive")) == 3  # 2 members + 1 pair

    lane.sdk.delete_knowledge(rival)

    receipt = lane.sdk.last_choice_set_receipt
    assert receipt, "the cascade receipt must be published on the instance"
    assert "couplings removed" in receipt, receipt
    assert "deleting point:" in receipt, receipt
    assert len(lane.operators(label="mutuallyExclusive")) == 1  # keeper only

    # ⛔ A CASCADE-LESS DELETE MUST REPORT NOTHING. The attribute is the seam the
    # MCP door reads to build its `choice_sets` key, so a stale value would
    # attribute one entity's destroyed couplings to an unrelated delete. The
    # entity must be in NO set, or its own cascade legitimately reports.
    lane.sdk.delete_knowledge(lane.point("a lone claim in no set"))
    assert lane.sdk.last_choice_set_receipt is None, (
        "a delete with no set membership left the PREVIOUS delete's receipt "
        f"in place: {lane.sdk.last_choice_set_receipt!r}")


# ══════════════════════════════════════════════════════════════════════════
# 2026-12-07 — the approved surface: defaults, and the one-writer rule
# ══════════════════════════════════════════════════════════════════════════


def test_the_write_door_defaults_to_the_additive_operation(lane):
    """`operation` defaults to `add` (owner ruling 2026-12-07). An omitted
    operation must take the additive arm — never silence the destructive one."""
    me = lane.product()
    rival = lane.point("Primitive")

    reply = lane.sdk._choice_set_write(word="mutuallyExclusive", source=me,
                                       members=[rival])
    assert reply["ok"], reply
    assert "set created" in reply["receipt"], reply
    # And it ADDED: the membership is live, nothing was retired.
    assert lane.members(me) == [rival]


def test_the_choices_read_defaults_to_browse(lane):
    """`section="choices"` with no `read` answers BROWSE — "show me the choices"
    IS the orientation question, so the omitted selector must not fail."""
    me = lane.product()
    rival = lane.point("Primitive")
    lane.write(operation="add", word="mutuallyExclusive", source=me, members=[rival])

    reply = lane.sdk.graph_overview(section="choices")

    assert "mutuallyExclusive" in reply["receipt"], reply
    assert "1 member" in reply["receipt"], reply


def test_link_entities_refuses_hasMember_and_names_the_one_writer(lane):
    """§8.0: membership has ONE writer. A bare `hasMember` edge here would be
    invisible to the fold — a set with edges, no identity, no couplings — so it is
    refused with AX rule 2's three parts, the third naming the door to call."""
    me = lane.product()
    rival = lane.point("Primitive")

    with pytest.raises(ValueError) as excinfo:
        lane.sdk.link_entities(relation="hasMember", from_id=me, to_id=rival)

    message = str(excinfo.value)
    assert "Refused" in message, message                      # 1. that it refused
    assert "no set record" in message, message                # 2. what failed
    assert 'tortoise_admin_tool(name="manage_choices"' in message, message
    assert '"operation": "add"' in message, message
    assert 'tortoise_read_tool(name="graph_overview"' in message, message
    assert '"section": "choices"' in message, message
    # …and nothing was written: the refusal is not a partial write.
    assert lane.members(me) == []


# ══════════════════════════════════════════════════════════════════════════
# Atomicity & kind-pair pre-flight parity (#15195)
# ══════════════════════════════════════════════════════════════════════════


class TestAtomicKindPairPreflight:
    """Kind-pair refusals happen BEFORE any journal row, edge, or operator."""

    def test_all_invalid_create_writes_nothing_before_or_after_rebuild(self, lane):
        suite = lane.product("Suite")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]
        market_b = lane.sdk.create_entity(
            "object", "Market B", objectKind="product-strategy:market")["node"]["id"]

        result = lane.write(operation="add", word="hasPart", source=suite,
                            members=[market_a, market_b])

        assert not result["ok"], result
        assert cs.REFUSAL_KIND_PAIR in _receipt(result), result
        assert lane.members(suite) == []
        assert lane.operators() == []
        assert lane.set_records() == []
        assert lane.read(read="browse")["lines"] == []

        lane.rebuild()
        assert lane.members(suite) == []
        assert lane.operators() == []
        assert lane.set_records() == []
        assert lane.read(read="browse")["lines"] == []

    @pytest.mark.parametrize("order", ["valid_first", "invalid_first"])
    def test_mixed_valid_and_invalid_create_writes_nothing(self, lane, order):
        suite = lane.product("Suite")
        calendar = lane.feature("Calendar")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]
        members = [calendar, market_a] if order == "valid_first" else [market_a, calendar]

        result = lane.write(operation="add", word="hasPart", source=suite,
                            members=members)

        assert not result["ok"], result
        assert cs.REFUSAL_KIND_PAIR in _receipt(result), result
        assert lane.members(suite) == []
        assert lane.operators() == []
        assert lane.set_records() == []

        lane.rebuild()
        assert lane.members(suite) == []
        assert lane.operators() == []
        assert lane.set_records() == []

    def test_existing_live_set_invalid_add_leaves_set_intact(self, lane):
        suite = lane.product("Suite")
        calendar = lane.feature("Calendar")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[calendar])
        assert first["ok"], first
        ops_before = lane.operators()
        records_before = sorted(lane.set_records())

        bad = lane.write(operation="add", word="hasPart", source=suite,
                         members=[market_a])

        assert not bad["ok"], bad
        assert cs.REFUSAL_KIND_PAIR in _receipt(bad), bad
        assert lane.members(suite) == [calendar]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before

        lane.rebuild()
        assert lane.members(suite) == [calendar]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before

    def test_re_add_valid_after_refusal_creates_clean_set(self, lane):
        suite = lane.product("Suite")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]
        market_b = lane.sdk.create_entity(
            "object", "Market B", objectKind="product-strategy:market")["node"]["id"]
        calendar = lane.feature("Calendar")

        bad = lane.write(operation="add", word="hasPart", source=suite,
                         members=[market_a, market_b])
        assert not bad["ok"], bad

        good = lane.write(operation="add", word="hasPart", source=suite,
                          members=[calendar])
        assert good["ok"], good
        assert _receipt(good) == (
            "set created · 1 member · coherence · hasPart · 1 couplings added"
        ), good
        assert lane.members(suite) == [calendar]
        assert len(lane.operators(label="hasPart")) == 1

    def test_merge_retire_plus_invalid_add_keeps_retired_member_live(self, lane):
        suite = lane.product("Suite")
        calendar = lane.feature("Calendar")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[calendar])
        assert first["ok"], first
        ops_before = lane.operators()
        records_before = sorted(lane.set_records())

        bad = lane.write(operation="merge", word="hasPart", source=suite,
                         retire=[calendar], members=[market_a])

        assert not bad["ok"], bad
        assert cs.REFUSAL_KIND_PAIR in _receipt(bad), bad
        assert lane.members(suite) == [calendar]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

        lane.rebuild()
        assert lane.members(suite) == [calendar]
        assert lane.operators() == ops_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

    def test_merge_retire_and_readd_plus_invalid_add_keeps_set_intact(self, lane):
        suite = lane.product("Suite")
        calendar = lane.feature("Calendar")
        market_a = lane.sdk.create_entity(
            "object", "Market A", objectKind="product-strategy:market")["node"]["id"]

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[calendar])
        assert first["ok"], first
        ops_before = lane.operators()
        records_before = sorted(lane.set_records())

        bad = lane.write(operation="merge", word="hasPart", source=suite,
                         retire=[calendar], members=[calendar, market_a])

        assert not bad["ok"], bad
        assert cs.REFUSAL_KIND_PAIR in _receipt(bad), bad
        assert lane.members(suite) == [calendar]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

    def test_product_has_part_accepts_components_interfaces_and_workflows(self, lane):
        suite = lane.product("Suite")
        component = lane.sdk.create_entity(
            "object", "Auth", objectKind="product-strategy:component")["node"]["id"]
        interface = lane.sdk.create_entity(
            "object", "Auth API", objectKind="product-strategy:interface")["node"]["id"]
        workflow = lane.sdk.create_entity(
            "object", "CI", objectKind="core:workflow")["node"]["id"]
        market = lane.market("SMB")

        accepted = lane.write(
            operation="add", word="hasPart", source=suite,
            members=[component, interface, workflow])
        assert accepted["ok"], accepted
        assert sorted(lane.members(suite)) == sorted([component, interface, workflow])

        refused = lane.write(
            operation="add", word="hasPart", source=suite, members=[market])
        assert not refused["ok"], refused
        assert cs.REFUSAL_KIND_PAIR in _receipt(refused), refused

    def test_fractal_vp_and_jtbd_has_part_supports_shared_children(self, lane):
        vp_a = lane.sdk.create_entity(
            "object", "Hero A", objectKind="product-strategy:valueProposition")["node"]["id"]
        vp_b = lane.sdk.create_entity(
            "object", "Hero B", objectKind="product-strategy:valueProposition")["node"]["id"]
        sub_vp = lane.sdk.create_entity(
            "object", "Shared Promise", objectKind="product-strategy:valueProposition")["node"]["id"]
        jtbd_a = lane.sdk.create_entity(
            "object", "Job A", objectKind="product-strategy:jobToBeDone")["node"]["id"]
        jtbd_b = lane.sdk.create_entity(
            "object", "Job B", objectKind="product-strategy:jobToBeDone")["node"]["id"]
        sub_jtbd = lane.sdk.create_entity(
            "object", "Shared Sub Job", objectKind="product-strategy:jobToBeDone")["node"]["id"]
        market = lane.market("SMB")

        for parent, child in ((vp_a, sub_vp), (vp_b, sub_vp), (jtbd_a, sub_jtbd), (jtbd_b, sub_jtbd)):
            accepted = lane.write(operation="add", word="hasPart", source=parent, members=[child])
            assert accepted["ok"], accepted
            assert lane.members(parent) == [child]

        refused = lane.write(operation="add", word="hasPart", source=vp_a, members=[market])
        assert not refused["ok"], refused
        assert cs.REFUSAL_KIND_PAIR in _receipt(refused), refused

    def test_product_bundles_accept_multiple_suites_and_shared_features(self, lane):
        suite_a = lane.product("Suite A")
        suite_b = lane.product("Suite B")
        mail = lane.product("Mail")
        docs = lane.product("Docs")
        sso = lane.feature("SSO")

        res_a = lane.write(operation="add", word="hasPart", source=suite_a,
                           members=[mail, docs, sso])
        res_b = lane.write(operation="add", word="hasPart", source=suite_b,
                           members=[mail, sso])
        assert res_a["ok"], res_a
        assert res_b["ok"], res_b
        assert sorted(lane.members(suite_a)) == sorted([mail, docs, sso])
        assert sorted(lane.members(suite_b)) == sorted([mail, sso])

    def test_shared_feature_persists_under_multiple_products_without_cardinality_drop(self, lane):
        from tortoise.relation_write import (
            RELATION_STRUCTURAL,
            RelationEdge,
            _single_valued_violations,
        )

        edges = [
            RelationEdge(
                src_id="p_basic", dst_id="f_sso", predicate="hasPart",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="hasPart", src_name="Basic", dst_name="SSO",
            ),
            RelationEdge(
                src_id="p_pro", dst_id="f_sso", predicate="hasPart",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="hasPart", src_name="Pro", dst_name="SSO",
            ),
            RelationEdge(
                src_id="p_basic", dst_id="f_sso", predicate="contains",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="contains", src_name="Basic", dst_name="SSO",
            ),
            RelationEdge(
                src_id="p_pro", dst_id="f_sso", predicate="contains",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="contains", src_name="Pro", dst_name="SSO",
            ),
        ]
        entity_index = {
            "Basic": [("p_basic", "product-strategy:product")],
            "Pro": [("p_pro", "product-strategy:product")],
            "SSO": [("f_sso", "product-strategy:feature")],
        }
        kept, drops = _single_valued_violations(edges, [], entity_index=entity_index)
        assert len(kept) == 4 and drops == [], (kept, drops)

        # Negative control: `market -> customerSegment` remains `one_to_many`,
        # so a second parent market into the same segment is dropped.
        seg_edges = [
            RelationEdge(
                src_id="m_a", dst_id="seg_1", predicate="hasPart",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="hasPart", src_name="Market A", dst_name="SMB",
            ),
            RelationEdge(
                src_id="m_b", dst_id="seg_1", predicate="hasPart",
                write_path=RELATION_STRUCTURAL, declared_by="product-strategy",
                stated_predicate="hasPart", src_name="Market B", dst_name="SMB",
            ),
        ]
        seg_index = {
            "Market A": [("m_a", "product-strategy:market")],
            "Market B": [("m_b", "product-strategy:market")],
            "SMB": [("seg_1", "product-strategy:customerSegment")],
        }
        seg_kept, seg_drops = _single_valued_violations(
            seg_edges, [], entity_index=seg_index)
        assert len(seg_kept) == 1 and len(seg_drops) == 1, (seg_kept, seg_drops)

    def test_merge_readd_checks_readded_pair_in_preflight(self, lane):
        """A NAND set retiring and re-adding member A alongside new member B
        must still validate (A, B) in pre-flight before retiring A."""
        me = lane.product("Tortoise")
        a = lane.point("Alpha")
        b = lane.point("Beta")

        first = lane.write(operation="add", word="mutuallyExclusive",
                           source=me, members=[a])
        assert first["ok"], first
        # Conflicting IMPL operator on (a, b) belongs to no set.
        lane.sdk._create_operator("IMPL", a, [b])
        records_before = sorted(lane.set_records())
        ops_before = lane.operators()

        bad = lane.write(operation="merge", word="mutuallyExclusive",
                         source=me, retire=[a], members=[a, b])

        assert not bad["ok"], bad
        assert cs.REFUSAL_PAIR_PRICED in _receipt(bad), bad
        assert lane.members(me) == [a]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before

    def test_promoting_draft_invalid_member_skips_instead_of_raising(self, lane):
        suite = lane.product("Suite")
        draft_market = lane.sdk.create_entity(
            "object", "SMB Market", objectKind="product-strategy:market",
            status="draft")["node"]["id"]

        added = lane.write(operation="add", word="hasPart", source=suite,
                           members=[draft_market])
        assert added["ok"], added
        assert lane.operators() == []

        reply = lane.sdk.update_knowledge(draft_market, status="live")
        note = reply.get("choice_sets") or ""
        assert "1 pair skipped" in note, reply
        assert "hasPart not permitted" in note, reply
        assert lane.operators() == []

    def test_kind_pair_refusal_suppresses_member_unresolved(self, lane):
        suite = lane.product("Suite")
        market = lane.sdk.create_entity(
            "object", "SMB Market", objectKind="product-strategy:market")["node"]["id"]

        result = lane.write(operation="add", word="hasPart", source=suite,
                            members=[market, "nonexistent-member"])

        assert not result["ok"], result
        assert cs.REFUSAL_KIND_PAIR in _receipt(result), result
        assert cs.REFUSAL_MEMBER_UNRESOLVED not in _receipt(result), result
        assert lane.members(suite) == []
        assert lane.set_records() == []

    def test_unexpected_create_operator_failure_rolls_back_partial_mints(
        self, lane, monkeypatch
    ):
        suite = lane.product("Suite")
        f1 = lane.feature("Calendar")
        f2 = lane.feature("Search")
        real_create = lane.sdk._create_operator
        calls = 0

        def flaky_create(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated operator failure")
            return real_create(*args, **kwargs)

        monkeypatch.setattr(lane.sdk, "_create_operator", flaky_create)

        with pytest.raises(RuntimeError, match="simulated operator failure"):
            lane.write(operation="add", word="hasPart", source=suite,
                       members=[f1, f2])

        assert calls == 2
        assert lane.operators() == []
        assert lane.members(suite) == []
        assert lane.set_records() == []

        lane.rebuild()
        assert lane.operators() == []
        assert lane.members(suite) == []
        assert lane.set_records() == []

    def test_merge_readd_preflights_changed_kind_before_retiring(self, lane):
        """A `readded` member whose kind changed to an invalid pair must be
        refused in pre-flight before emitting `MemberRetired` or deleting its
        prior operator."""
        suite = lane.product("Suite")
        cal = lane.feature("Calendar")
        srch = lane.feature("Search")

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[cal])
        assert first["ok"], first
        ops_before = lane.operators()
        records_before = sorted(lane.set_records())
        lane.cypher(
            "MATCH (o:Object {id: $id}) SET o.objectKind = 'product-strategy:market'",
            id=cal,
        )

        bad = lane.write(operation="merge", word="hasPart", source=suite,
                         retire=[cal], members=[cal, srch])

        assert not bad["ok"], bad
        assert cs.REFUSAL_KIND_PAIR in _receipt(bad), bad
        assert lane.members(suite) == [cal]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

        lane.rebuild()
        assert lane.members(suite) == [cal]
        assert lane.operators() == ops_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

    def test_merge_readd_operator_failure_keeps_prior_member_and_operator(
        self, lane, monkeypatch
    ):
        """In `_merge` with `readded`, an unexpected failure during operator
        minting must roll back new mints and leave the prior member, operator,
        and journal intact across `rebuild_all`."""
        suite = lane.product("Suite")
        cal = lane.feature("Calendar")
        srch = lane.feature("Search")

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[cal])
        assert first["ok"], first
        ops_before = lane.operators()
        records_before = sorted(lane.set_records())
        real_create = lane.sdk._create_operator
        calls = 0

        def flaky_create(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("boom on 2nd mint in readded")
            return real_create(*args, **kwargs)

        monkeypatch.setattr(lane.sdk, "_create_operator", flaky_create)

        with pytest.raises(RuntimeError, match="boom on 2nd mint in readded"):
            lane.write(operation="merge", word="hasPart", source=suite,
                       retire=[cal], members=[cal, srch])

        assert calls == 2
        assert lane.members(suite) == [cal]
        assert lane.operators() == ops_before
        assert sorted(lane.set_records()) == records_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

        lane.rebuild()
        assert lane.members(suite) == [cal]
        assert lane.operators() == ops_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []

    def test_merge_readd_rolls_back_minted_pairs_when_membership_write_fails(
        self, lane, monkeypatch
    ):
        """A failure in `_write_membership` after a re-add mints operators must
        roll back newly minted unreferenced operators, keep prior operators and
        members intact (no premature `MemberRetired`), and stay clean across
        `rebuild_all` and retry."""
        suite = lane.product("Suite")
        f1 = lane.feature("Calendar")
        f2 = lane.feature("Search")

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[f1, f2])
        assert first["ok"], first
        ops_before = set(lane.operators())
        members_before = set(lane.members(suite))

        def boom(*args, **kwargs):
            raise RuntimeError("simulated membership write failure")

        monkeypatch.setattr(cs, "_write_membership", boom)

        with pytest.raises(RuntimeError,
                           match="simulated membership write failure"):
            lane.write(operation="merge", word="hasPart", source=suite,
                       retire=[f1], members=[f1])

        monkeypatch.undo()
        assert set(lane.operators()) == ops_before
        assert set(lane.members(suite)) == members_before
        assert lane.set_records(cs.MEMBER_RETIRED) == []
        lane.rebuild()
        assert set(lane.operators()) == ops_before
        assert set(lane.members(suite)) == members_before

        again = lane.write(operation="merge", word="hasPart", source=suite,
                           retire=[f1], members=[f1])
        assert again["ok"], again
        assert len(lane.operators()) == len(ops_before)
        lane.rebuild()
        assert len(lane.operators()) == len(ops_before)

    def test_add_record_snapshots_failure_keeps_committed_membership_and_operators_consistent(
        self, lane, monkeypatch
    ):
        """If `_record_snapshots` fails after `_write_membership` commits, the
        already-referenced operators must NOT be deleted (no zero-operator live
        membership across `rebuild_all`)."""
        suite = lane.product("Suite")
        f1 = lane.feature("Calendar")
        f2 = lane.feature("Search")

        def boom(*args, **kwargs):
            raise RuntimeError("simulated snapshot write failure")

        monkeypatch.setattr(cs, "_record_snapshots", boom)

        with pytest.raises(RuntimeError, match="simulated snapshot write failure"):
            lane.write(operation="add", word="hasPart", source=suite,
                       members=[f1, f2])

        monkeypatch.undo()
        assert len(lane.members(suite)) == 2
        assert len(lane.operators()) == len(lane.members(suite))
        lane.rebuild()
        assert len(lane.members(suite)) == 2
        assert len(lane.operators()) == len(lane.members(suite))

    def test_merge_record_snapshots_failure_keeps_prior_and_new_operators_consistent(
        self, lane, monkeypatch
    ):
        """If `_record_snapshots` fails in `_merge` after `_write_membership`
        commits, prior operators are not prematurely deleted and newly
        referenced operators are preserved across `rebuild_all`."""
        suite = lane.product("Suite")
        f1 = lane.feature("Calendar")
        f2 = lane.feature("Search")
        f3 = lane.feature("Billing")

        first = lane.write(operation="add", word="hasPart", source=suite,
                           members=[f1, f2])
        assert first["ok"], first
        ops_before = set(lane.operators())

        def boom(*args, **kwargs):
            raise RuntimeError("simulated merge snapshot failure")

        monkeypatch.setattr(cs, "_record_snapshots", boom)

        with pytest.raises(RuntimeError, match="simulated merge snapshot failure"):
            lane.write(operation="merge", word="hasPart", source=suite,
                       retire=[f1], members=[f1, f3])

        monkeypatch.undo()
        assert ops_before <= set(lane.operators())
        assert len(lane.members(suite)) == 3
        assert len(lane.operators()) >= len(lane.members(suite))
        lane.rebuild()
        assert ops_before <= set(lane.operators())
        assert len(lane.members(suite)) == 3
        assert len(lane.operators()) >= len(lane.members(suite))

    def test_preflight_preserves_full_namespaced_kind(self, lane):
        """`NodeInfo.kind` strips the namespace; pre-flight must pass full
        namespaced kinds (`extract_kind_from_props`) so `_pair_refusal` agrees
        with `sdk._create_operator` in both directions:
        - `product-strategy:product -> core:Product` is `unbound` (allowed),
          whereas bare `product -> product` would falsely collide with the
          pack's `product-strategy:product` rule.
        - `product-strategy:product -> product-strategy:market` is `mismatch`
          (refused), matching `KindPairViolationError`."""
        from tortoise.kind_pair_binding import KindPairViolationError

        proj = lane.sdk._get_proj()
        suite = lane.sdk.create_entity(
            "object", "Suite", objectKind="product-strategy:product")["node"]["id"]
        core_prod = lane.sdk.create_entity("object", "Legacy")["node"]["id"]
        proj.g.query("MATCH (n:Object {id:$id}) SET n.objectKind='core:Product'",
                     params={"id": core_prod})
        market = lane.sdk.create_entity(
            "object", "SMB Market", objectKind="product-strategy:market")["node"]["id"]

        sets = cs.fold_journal(cs.read_journal(proj))
        r_cross = cs._pair_refusal(
            lane.sdk, proj, (suite, core_prod), "coherence", set(), sets,
            word="hasPart")
        assert r_cross is None, r_cross
        ok_add = lane.write(operation="add", word="hasPart", source=suite,
                            members=[core_prod])
        assert ok_add["ok"], ok_add

        r_same = cs._pair_refusal(
            lane.sdk, proj, (suite, market), "coherence", set(), sets,
            word="hasPart")
        assert r_same is not None and cs.REFUSAL_KIND_PAIR in r_same[0], r_same
        with pytest.raises(KindPairViolationError):
            lane.sdk._create_operator(
                "coherence", suite, [market], label="hasPart", direction="<-")
