"""#15389 — the part-whole deprecation cascade, on top of the choice-set engine.

Every test asserts a PRODUCT behaviour from the issue's verification checklist:
this preview names these entities and computes these couplings without writing
anything; this confirmed call ends exactly that set and deletes exactly those
operators; this part survives because one of its wholes is still live; a second
run is a no-op. Nothing here asserts a line count, a file size, or a string's
presence in a doc.

The design that governs it: #15389's owner rulings (2026-12-04 — `superseded`
cascades too, arguments never cascade, a part survives while ANY whole is live,
the cascade is a pruning to a fixpoint, un-ending does not cascade) and
`docs/architecture/CHOICE-SETS.md` §6.1/§6.2/§9 (a member's or a source's ending
re-derives the set and DELETES its pair operators, so the preview must count
them and the count must be the one that happens).

Runnable:
  uv run python tools/test_lane.py run -- tests/test_15389_deprecation_cascade.py -q
"""
from __future__ import annotations

import pytest

from tortoise import choice_sets as cs
from tortoise.deprecation_cascade import (
    REFUSAL_CONFIRMATION_REQUIRED,
    REFUSAL_CONFIRMATION_STALE,
    REFUSAL_ENTITY_UNRESOLVED,
    REFUSAL_MAX_DEPTH_INVALID,
    REFUSAL_NOT_AN_ENDING,
    REFUSAL_NOT_STRUCTURE,
    REFUSAL_SUCCESSOR_REQUIRED,
    CascadeRefused,
)
from tortoise.sdk import TortoiseSDK

# ── the lane ────────────────────────────────────────────────────────────────

class Lane:
    """A fresh SDK on its own graph WITH a journal, plus the doors under test."""

    def __init__(self, sdk: TortoiseSDK, events):
        self.sdk = sdk
        self.events = events

    # ── entity constructors (the kinds the cascade keys on) ──────────────
    def point(self, text, **props):
        return self.sdk._create_point("statement", text, **props)["id"]

    def object(self, name, kind="component"):
        return self.sdk.create_entity(
            "object", name, objectKind=f"product-strategy:{kind}")["node"]["id"]

    # `product-strategy:component` is the declared self-kind `hasPart` pair
    # (#11656 endpoint-kind gate); the cascade is kind-agnostic structure.
    def product(self, name="acme memory"):
        return self.object(name, "component")

    def feature(self, name):
        return self.object(name, "component")

    def api(self, name):
        return self.object(name, "component")

    def event(self, subject):
        return self.sdk.create_entity(
            "event", subject, eventKind="decision")["node"]["id"]

    # ── the doors ────────────────────────────────────────────────────────
    def set_write(self, **kwargs) -> dict:
        return self.sdk._choice_set_write(**kwargs)

    def link(self, whole, part):
        """A bare `hasPart` edge — composition's structural spelling (ONTOLOGY §3.6)."""
        self.sdk.link_entities(relation="hasPart", from_id=whole, to_id=part)

    def preview(self, entity, **kwargs) -> dict:
        return self.sdk._deprecation_cascade_preview(entity, **kwargs)

    def apply(self, entity, **kwargs) -> dict:
        return self.sdk._deprecation_cascade_apply(entity, **kwargs)

    def deprecate(self, entity, **kwargs) -> dict:
        """Preview then confirm — the two-call flow the AX pins."""
        preview = self.preview(entity, **kwargs)
        return self.apply(entity, confirmation=preview["confirmation"], **kwargs)

    def dampen(self, operator_id, reason="a control-group problem", strength=0.3):
        self.sdk._mitigate_operator(operator_id, reason=reason, strength=strength)

    # ── graph probes (state, not spelling) ───────────────────────────────
    def query(self, cypher, **params):
        return self.sdk._get_proj().g.query(cypher, params=params).result_set

    def operators(self, label=None):
        if label is None:
            rows = self.query(
                "MATCH (o:Point) WHERE o.is_operator = true RETURN o.id")
        else:
            rows = self.query(
                "MATCH (o:Point) WHERE o.is_operator = true AND o.label = $l "
                "RETURN o.id", l=label)
        return sorted(r[0] for r in rows or [])

    def operator_ids(self, label):
        return self.operators(label)

    def status(self, node_id):
        rows = self.query("MATCH (n) WHERE n.id = $i RETURN n.status", i=node_id)
        return rows[0][0] if rows else None

    def journal_rows(self):
        return self.query(
            "MATCH (e:GraphEvent) WHERE e.type IN $types RETURN e.event_id",
            types=list(cs.JOURNAL_TYPES))

    def events_of_type(self, event_type: str) -> list:
        """Event ids of ONE journal type, read through the READ-ONLY door.

        A named probe so the "the event TYPE is the CamelCase constant" assertion
        cannot be written against the payload's `recordKind` spelling, and typed
        (`ro_query`) rather than an untyped receiver — the `sdk_privatise` ratchet
        counts `.query(` receivers and this read is not a write path.
        """
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:GraphEvent) WHERE e.type = $t RETURN e.event_id",
            params={"t": event_type}).result_set
        return [row[0] for row in rows or []]

    def event_rows(self):
        return self.query("MATCH (e:GraphEvent) RETURN e.event_id")

    def rebuild(self):
        self.sdk._get_proj().rebuild_all(str(self.events), confirm_destructive=True)


@pytest.fixture()
def lane(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(tmp_path / "cascade.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        yield Lane(sdk, events)
    finally:
        sdk.close()


def _ids(rows) -> list[str]:
    return [row["id"] for row in rows]


def _impact(reply, set_id) -> dict:
    return next(entry for entry in reply["sets"] if entry["set_id"] == set_id)


# ══════════════════════════════════════════════════════════════════════════
# The two calls: the preview writes nothing, the confirmation performs it
# ══════════════════════════════════════════════════════════════════════════

def test_the_preview_writes_nothing_and_the_confirmed_call_performs_exactly_it(lane):
    """The issue's `preview writes nothing` and `confirmation performs exactly the
    preview` rows, plus the relayed obligation: the preview COUNTS the pair
    couplings and the distinct mitigations the cascade loses, and the count is the
    one that actually happens.

    `acme` sources two sets (`hasPart` over two features, `competesWith` over two
    rivals) — 2 + 3 couplings — and one of the `hasPart` couplings carries a
    mitigation, which losing the operator destroys.
    """
    acme = lane.product()
    features = [lane.feature("vector recall"), lane.feature("hybrid ranking")]
    rivals = [lane.point("Primitive"), lane.point("Mem0")]
    part_set_id = lane.set_write(operation="add", word="hasPart", source=acme,
                                 members=features)["set_id"]
    rivals_set_id = lane.set_write(operation="add", word="competesWith",
                                   source=acme, members=rivals)["set_id"]
    damped = lane.operator_ids("hasPart")[0]
    lane.dampen(damped)

    before = {
        "statuses": [lane.status(node) for node in [acme, *features, *rivals]],
        "operators": lane.operators(),
        "journal": len(lane.journal_rows()),
        "events": len(lane.event_rows()),
    }

    preview = lane.preview(acme)

    # ── 1. NOTHING was written by the preview ────────────────────────────
    assert preview["preview"] is True
    assert preview["changed"] is False
    assert [lane.status(node) for node in [acme, *features, *rivals]] == before["statuses"]
    assert lane.operators() == before["operators"]
    assert len(lane.journal_rows()) == before["journal"]
    assert len(lane.event_rows()) == before["events"]

    # ── 2. the preview NAMES the exact tree, with a reason per row ────────
    receipt = preview["receipt"]
    assert "WOULD DEPRECATE" in receipt
    assert "component:acme memory" in receipt
    assert "component:vector recall" in receipt
    assert "component:hybrid ranking" in receipt
    assert preview["would_end"][0]["reason"] == "you asked"
    assert _ids(preview["would_end"]) == [acme, *features]
    assert all(row["reason"].startswith("all 1 of its wholes")
               for row in preview["would_end"][1:])
    # the rivals are alternatives, NOT parts: the cascade does not touch them
    assert all(rival not in _ids(preview["would_end"]) for rival in rivals)

    # ── 3. the preview COUNTS the couplings, per set, and the mitigations ─
    assert preview["couplings_removed"] == 5          # 2 hasPart + 3 competesWith
    assert preview["mitigations_lost"] == 1
    assert len(preview["sets"]) == 2
    assert sum(entry["couplings"] for entry in preview["sets"]) == 5
    assert all(entry["arm"] == "source" for entry in preview["sets"])
    # ⛔ §6.1: a source arm stops the set pricing but does NOT retire its
    # memberships — the members are still rendered and stay live. The line must
    # say that, not that they close or ended.
    rivals_line = next(row for row in preview["lines"] if rivals_set_id in row)
    # ⛔ `"read as ended"` is NOT asserted absent: `_render` emits no such phrase
    # on any path, so that assertion could never fail (a pin that grades nothing).
    # The sibling below CAN fail — reverting to the old wording reddens it — and
    # the positive claim is pinned on the next line.
    assert "memberships close" not in rivals_line
    assert f"its {len(rivals)} memberships are not retired" in rivals_line

    # ⛔ …and the SAME arm must not count a member this call ENDS as one that
    # "still renders". Both `features` are in `would_end` (they are `acme`'s own
    # parts — the canonical cascade), so after the apply they are non-current and
    # `browse` stops counting them as members. §6.1 still holds — no membership
    # edge is retired — but the surviving count is the render set MINUS the parts
    # this call ends, and the line must say both numbers.
    part_line = next(row for row in preview["lines"] if part_set_id in row)
    assert "not retired" not in part_line          # they DO stop rendering
    assert f"its {len(features)} memberships end with this call" in part_line
    assert "none still renders" in part_line
    # the two payload sets say the same thing the line does, per arm
    part_impact = _impact(preview, part_set_id)
    assert part_impact["members"] == []
    assert sorted(part_impact["ending_members"]) == sorted(features)
    rivals_impact = _impact(preview, rivals_set_id)
    assert sorted(rivals_impact["members"]) == sorted(rivals)
    assert rivals_impact["ending_members"] == []

    # ── 4. the confirmation performs EXACTLY that ─────────────────────────
    applied = lane.apply(acme, confirmation=preview["confirmation"])

    assert applied["changed"] is True
    assert _ids(applied["applied"]) == [acme, *features]
    assert applied["couplings_removed"] == preview["couplings_removed"]
    assert applied["mitigations_lost"] == preview["mitigations_lost"]
    assert applied["couplings_survived"] == []
    assert [lane.status(node) for node in [acme, *features]] == ["deprecated"] * 3
    assert [lane.status(node) for node in rivals] == before["statuses"][3:]
    # …and no membership edge was retired: §6.1, which is exactly what the preview
    # line says. ⛔ The event TYPE is the CamelCase constant
    # (`choice_sets.MEMBER_RETIRED == "MemberRetired"`); querying the lowercase
    # spelling matches nothing and made this assertion a guaranteed pass.
    assert lane.events_of_type(cs.MEMBER_RETIRED) == []
    # ⛔ the part set's line told the truth: its members are non-current after the
    # apply, so `browse` counts 0 of them — the count the preview line called
    # "0 still renders".
    browse = lane.sdk._choice_set_read(read="browse")
    part_browse = next(row for row in browse["lines"] if part_set_id in row)
    assert "0 members" in part_browse
    assert lane.operators() == []                     # both sets priced nothing left
    assert applied["receipt"] == (
        "ended 3 · 5 couplings removed · 1 mitigation lost · "
        "deprecating component:acme memory")


def test_a_member_arm_removes_only_that_members_pairs_and_the_source_arm_the_whole_set(lane):
    """The relayed obligation's third point: **the source case is not the member
    case**, and the preview must say which one it is.

    `acme` sources the `hasPart` set (a source ending empties the whole set), and
    `vector recall` — a part of `acme` — is also a live member of a decision's
    NAND `options` set (a member ending removes only that member's pairs, and a
    member of a 2-member NAND set costs 2 couplings, not 1).
    """
    acme = lane.product()
    vector, ranking = lane.feature("vector recall"), lane.feature("hybrid ranking")
    lane.set_write(operation="add", word="hasPart", source=acme,
                   members=[vector, ranking])
    decision = lane.event("q3 build-or-buy")
    build = lane.point("build")
    options = lane.set_write(operation="add", word="options", source=decision,
                             members=[vector, build])["set_id"]

    preview = lane.preview(acme)

    source_impacts = [entry for entry in preview["sets"] if entry["arm"] == "source"]
    member_impacts = [entry for entry in preview["sets"] if entry["arm"] == "member"]
    assert len(source_impacts) == 1 and source_impacts[0]["set_id"] != options
    assert len(member_impacts) == 1
    assert member_impacts[0]["set_id"] == options
    assert member_impacts[0]["members"] == [vector]
    # a member arm DISCLOSES its endings, and `ending_members` promises the same
    # thing on both arms — it is not a source-arm-only field.
    assert member_impacts[0]["ending_members"] == [vector]
    # the options set priced (decision,vector), (decision,build), (vector,build);
    # ending ONE member costs the two pairs it is incident to, never three.
    assert member_impacts[0]["couplings"] == 2
    assert "member ending" in preview["receipt"]

    applied = lane.apply(acme, confirmation=preview["confirmation"])

    assert applied["couplings_removed"] == preview["couplings_removed"]
    # the pair between the decision and the surviving option is untouched. The
    # operator's `label` is the engine's spelling of the charge (#15641) — not
    # the set word `options` — so the survivor is selected by the SHAPE the
    # assertion is about, never by a label the engine may re-spell.
    left = lane.operators()
    assert len(left) == 1
    pair = lane.query("MATCH (o:Point {id:$o})-[:IMPL|NAND]->(p) RETURN p.id",
                      o=left[0])
    assert sorted(row[0] for row in pair) == sorted([decision, build])


def test_a_source_arms_membership_count_is_the_set_that_still_renders(lane):
    """§6.1's count is the RENDER set: a DRAFT member renders (it just prices no
    pairs, §6.3) and an ended member does not. Counting only priceable members
    under-reports the line the human confirms."""
    acme = lane.product()
    live = lane.point("Primitive")
    draft = lane.sdk.create_entity(
        "object", "Mem0 draft", objectKind="product-strategy:component",
        status="draft")["node"]["id"]
    ended = lane.point("Mem0")
    set_id = lane.set_write(operation="add", word="competesWith", source=acme,
                            members=[live, draft, ended])["set_id"]
    lane.sdk.update_knowledge(ended, status="deprecated")

    preview = lane.preview(acme)

    impact = _impact(preview, set_id)
    assert impact["arm"] == "source"
    assert sorted(impact["members"]) == sorted([live, draft])
    assert impact["ending_members"] == []          # nothing here ends as a part
    line = next(row for row in preview["lines"] if set_id in row)
    assert "its 2 memberships are not retired" in line


def test_a_source_ending_with_nothing_left_to_render_claims_only_what_it_does(lane):
    """`n == 0`: every member already ended, or the memberships retired before this
    call. "its 0 memberships are not retired — §6.1: a non-current source still
    renders them" would claim a render that does not happen — and on a drained set
    a retirement that already happened. The line claims only this call's doing."""
    acme = lane.product()
    rivals = [lane.point("Primitive"), lane.point("Mem0")]
    set_id = lane.set_write(operation="add", word="competesWith", source=acme,
                            members=rivals)["set_id"]
    for rival in rivals:
        lane.sdk.update_knowledge(rival, status="deprecated")

    preview = lane.preview(acme)

    impact = _impact(preview, set_id)
    assert impact["arm"] == "source"
    assert impact["members"] == [] and impact["ending_members"] == []
    line = next(row for row in preview["lines"] if set_id in row)
    assert "no membership renders" in line
    assert "still renders them" not in line
    assert "not retired" not in line
    # …and the set really renders nothing, which is what the line now says
    browse = lane.sdk._choice_set_read(read="browse")
    assert "0 members" in next(row for row in browse["lines"] if set_id in row)


def test_a_source_arm_names_both_counts_when_a_member_ends_as_a_part(lane):
    """The only source-arm phrasing that prints TWO counts: a member this call
    ENDS as a part (`S`, `R`'s own part) and a member that survives (`T`). The
    surviving count and the ending count are different numbers, so swapping them
    must be caught — and `browse` after the apply must agree with the survivor."""
    root = lane.product("R")
    part = lane.object("S")                    # R's own part → THIS call ends it
    rivals = [lane.object("T"), lane.object("U")]
    lane.link(root, part)
    set_id = lane.set_write(operation="add", word="competesWith", source=root,
                            members=[part, *rivals])["set_id"]

    preview = lane.preview(root)

    impact = _impact(preview, set_id)
    assert impact["arm"] == "source"
    assert sorted(impact["members"]) == sorted(rivals)    # what still renders
    assert impact["ending_members"] == [part]             # what this call ends
    line = next(row for row in preview["lines"] if set_id in row)
    # ⛔ the two counts differ (2 survive, 1 ends), so swapping them reddens
    assert "2 memberships still render" in line
    assert "1 more ends with this call" in line

    lane.apply(root, confirmation=preview["confirmation"])

    browse = lane.sdk._choice_set_read(read="browse")
    assert "2 members" in next(row for row in browse["lines"] if set_id in row)


def test_a_source_arm_does_not_call_the_root_a_part_below(lane):
    """The ending member can be the ROOT, which ends because the caller asked —
    not "as a part below this call".

    `R -> F`, and `F` sources a set citing `R` itself. Deprecating `R` ends `R`
    (row reason `you asked`) and `F` (a part below), so the set's ending
    membership is the root: the count is right and only the relation was
    invented. An invented relation in the line a human confirms is the same
    defect class as the count it replaced.
    """
    root = lane.product("R")
    part = lane.object("F")
    other = lane.object("O")
    lane.link(root, part)
    set_id = lane.set_write(operation="add", word="mutuallyExclusive",
                            source=part, members=[root, other])["set_id"]

    preview = lane.preview(root)

    impact = _impact(preview, set_id)
    assert impact["arm"] == "source"
    assert impact["ending_members"] == [root]      # the ROOT is what this call ends
    line = next(row for row in preview["lines"] if set_id in row)
    assert "1 membership still renders" in line
    assert "1 more ends with this call" in line
    assert "as a part below this call" not in line, (
        f"the root is not a part below: {line!r}")


def test_the_distinct_mitigation_count_is_counted_once_across_sets(lane):
    """§6.2's definition: mitigations lost are DISTINCT Points reached from the
    deleted operators. ONE mitigation damping two couplings in two different sets
    is ONE loss — the count is per mitigation, not per operator."""
    acme = lane.product()
    lane.set_write(operation="add", word="hasPart", source=acme,
                   members=[lane.feature("vector recall")])
    lane.set_write(operation="add", word="competesWith", source=acme,
                   members=[lane.point("Primitive")])
    shared = lane.point("the whole portfolio is unproven")
    for operator_id in lane.operators():
        lane.query("MATCH (m:Point {id:$m}) MATCH (op:Point {id:$o}) "
                   "MERGE (op)-[:mitigated_by]->(m)", m=shared, o=operator_id)

    preview = lane.preview(acme)

    assert preview["couplings_removed"] == 2
    assert preview["mitigations_lost"] == 1
    applied = lane.apply(acme, confirmation=preview["confirmation"])
    assert (applied["couplings_removed"], applied["mitigations_lost"]) == (2, 1)


def test_a_mitigation_on_a_coupling_that_survived_is_not_reported_lost(lane):
    """The mitigation is the UNRECOVERABLE half of the write (#15195), so the
    confirmed call must report the loss that actually happened, not the loss the
    preview predicted.

    The predicted delete can leave a coupling alive (the delete door refuses one
    operator — the way this path is reached, which is why no existing test covers
    it: every other test asserts `couplings_survived == []`). That operator still
    carries its mitigation, so `mitigations_lost` must not count it — reporting
    `1 mitigation lost` next to `1 couplings NOT removed` claims a destruction the
    same receipt says did not happen.
    """
    acme = lane.product()
    features = [lane.feature("vector recall"), lane.feature("hybrid ranking")]
    lane.set_write(operation="add", word="hasPart", source=acme, members=features)
    kept = lane.operator_ids("hasPart")[0]
    lane.dampen(kept)

    preview = lane.preview(acme)
    assert (preview["couplings_removed"], preview["mitigations_lost"]) == (2, 1)

    real_delete = lane.sdk._delete_point
    lane.sdk._delete_point = lambda op_id: (
        False if op_id == kept else real_delete(op_id))

    applied = lane.apply(acme, confirmation=preview["confirmation"])

    assert applied["couplings_survived"] == [kept]
    assert applied["couplings_removed"] == 1
    # the surviving coupling still holds its mitigation: nothing was lost
    assert applied["mitigations_lost"] == 0
    assert "mitigation" not in applied["receipt"]
    assert "1 couplings NOT removed" in applied["receipt"]


# ══════════════════════════════════════════════════════════════════════════
# The pruning rule: a part survives while ANY whole is live
# ══════════════════════════════════════════════════════════════════════════

def test_a_part_with_another_live_whole_survives_and_is_listed_with_why(lane):
    """`0 parts deprecated when at least one whole above them is still live`, and
    the "would not" list is what makes the answer trustworthy.

    One carrier is a `hasPart` SET (`acme` → `auth endpoint`), the other a bare
    `hasPart` EDGE (`beta` → the same endpoint): the multi-parent rule is over the
    union of both, which is the only way it can be true of a graph written either
    way.
    """
    acme, beta = lane.product("acme memory"), lane.product("beta memory")
    endpoint = lane.api("auth endpoint")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[endpoint])
    lane.link(beta, endpoint)
    priced = lane.operators("hasPart")

    preview = lane.preview(acme)

    assert _ids(preview["would_end"]) == [acme]
    spared = {row["id"]: row for row in preview["would_not"]}
    assert endpoint in spared
    assert "still used by component:beta memory" in spared[endpoint]["reason"]
    assert "WOULD NOT DEPRECATE" in preview["receipt"]

    applied = lane.apply(acme, confirmation=preview["confirmation"])

    assert lane.status(endpoint) is None                  # untouched, still live
    assert lane.status(beta) is None
    assert applied["couplings_removed"] == len(priced)    # acme's pairs only
    assert lane.operators("hasPart") == []                # beta's bare edge prices nothing
    # …and beta's edge still holds the endpoint up, so a later cascade from beta
    # is the one that ends it.
    assert lane.preview(endpoint)["would_end"][0]["depth"] == 0


def test_a_part_held_up_by_a_live_whole_is_spared_for_that_reason_even_under_a_bound(lane):
    """The issue names THREE distinct reasons a part does not end — an argument, a
    live whole, and the depth bound — so a preview that reports the wrong one
    fails the row it exists to satisfy.

    `deep` is held up by a live `beta` that nothing is ending, so raising
    `max_depth` would change NOTHING: the bound is not what spared it. Reporting
    "deeper than the cascade bound" would, and `bounded=True` would invite exactly
    that pointless retry (and a second walk of the graph).
    """
    acme, beta = lane.product("acme memory"), lane.product("beta memory")
    middle = lane.feature("hybrid ranking")
    deep = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[middle])
    lane.set_write(operation="add", word="hasPart", source=middle, members=[deep])
    lane.link(beta, deep)                     # a second, LIVE whole above `deep`

    unbounded = {row["id"]: row["reason"] for row in lane.preview(acme)["would_not"]}
    assert unbounded[deep] == "still used by component:beta memory (live)"

    bounded = lane.preview(acme, max_depth=1)

    spared = {row["id"]: row["reason"] for row in bounded["would_not"]}
    assert _ids(bounded["would_end"]) == [acme, middle]
    assert spared[deep] == "still used by component:beta memory (live)"
    assert "deeper than the cascade bound" not in spared[deep]
    # nothing was cut by the bound, so nothing invites a retry that cannot help.
    # ⛔ This is the whole assertion for that claim: the truncation DISCLOSURE is
    # pinned positively where it happens (the beyond-bound preview below and
    # `test_a_bound_that_stops_at_an_ended_part_is_reported_and_a_deeper_one_heals`),
    # because the receipt's "(the walk stopped at the depth bound)" suffix is only
    # emitted for an EMPTY plan — asserting its absence here would grade nothing.
    assert bounded["bounded"] is False

    # ⛔ an ALREADY-ENDED part is not the bound's doing either: it can never be
    # ended by this call at ANY bound, so it must be neither spared as bound-cut
    # nor allowed to set `bounded`.
    ended = lane.feature("legacy import")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[ended])
    lane.sdk.update_knowledge(ended, status="deprecated")

    still = lane.preview(acme, max_depth=1)

    assert ended not in {row["id"] for row in still["would_not"]}
    assert ended not in _ids(still["would_end"])      # never re-planned
    assert still["bounded"] is False

    # ⛔ and the ordering is what makes the REASON right, not the depth: at
    # `max_depth=0` every part is beyond the bound, and a currency check BELOW the
    # bound branch would file the already-ended part under "deeper than the
    # cascade bound" — a cut that never happened to it. What the bound DID cut is
    # its PARTS, and that truncation must be disclosed (and `bounded` set, because
    # a deeper bound can still find a live orphan below an ended part).
    #
    # ⛔ `ended` gets a part of its own for THIS arm, because the disclosure is
    # true only where the walk actually stopped short of something: as a bare LEAF
    # it was cut by nothing, and sparing it there was the over-claim
    # `test_an_ended_part_is_not_disclosed_as_bound_cut_when_nothing_was_cut` pins.
    orphan = lane.feature("orphan below the ended part")
    lane.set_write(operation="add", word="hasPart", source=ended, members=[orphan])

    beyond = lane.preview(acme, max_depth=0)

    beyond_reasons = {row["id"]: row["reason"] for row in beyond["would_not"]}
    assert "already ended — the walk stopped at the depth bound" \
        in beyond_reasons[ended]
    assert "deeper than the cascade bound" not in beyond_reasons[ended]
    assert ended not in _ids(beyond["would_end"])


def test_a_bound_that_stops_at_an_ended_part_is_reported_and_a_deeper_one_heals(lane):
    """The bound truncates the HEAL, not only the planning: `root` and `mid` are
    already ended and `leaf` below `mid` is live with nothing live above it — the
    state an interrupted run leaves. A walk that stops at `mid` must SAY the bound
    stopped it (a retry genuinely can end something new), and a deeper walk heals.
    Sparing it silently would report "nothing to cascade" over a live orphan."""
    root = lane.product("acme")
    mid, leaf = lane.feature("mid"), lane.feature("leaf")
    lane.link(root, mid)
    lane.link(mid, leaf)
    lane.sdk.update_knowledge(root, status="deprecated")
    lane.sdk.update_knowledge(mid, status="deprecated")

    cut = lane.preview(root, max_depth=0)

    assert cut["would_end"] == []
    assert cut["bounded"] is True
    assert [(row["id"], row["reason"]) for row in cut["would_not"]] == [
        (mid, "already ended — the walk stopped at the depth bound "
              "(max_depth=0) before its parts")]
    assert "the walk stopped at the depth bound" in cut["receipt"]

    healed = lane.preview(root, max_depth=2)

    assert healed["bounded"] is False
    assert _ids(healed["would_end"]) == [leaf]


def test_an_ended_part_whose_parts_are_held_up_is_not_reported_as_bound_cut(lane):
    """Having PARTS is not the same as having something a deeper walk could END.

    `acme -> beta -> mid -> leaf`, `gamma -> leaf`, `mid` already ended. At
    `max_depth=1` the walk does stop at `mid`, but `leaf` is held up by a LIVE
    `gamma`, so no deeper bound ends anything new: the true reason is the live
    whole, and `bounded` must stay False. Reporting the bound there names the
    wrong one of the issue's three reasons and invites a retry that cannot help —
    the same rule the live-part branch applies, one level down through the ended
    spine instead of assumed from a "has parts" check (the `_has_parts` guard
    deleted in this PR — the row and `bounded` are gated on the descent itself).

    The sibling arms keep the disclosure where it is owed: a live orphan under the
    ended part with nothing live above it still reports the bound and sets
    `bounded` (`test_a_bound_that_stops_at_an_ended_part_is_reported_and_a_deeper
    _one_heals`).
    """
    acme = lane.product("acme")
    beta = lane.feature("beta")
    mid, leaf = lane.feature("mid"), lane.feature("leaf")
    gamma = lane.product("gamma")
    lane.link(acme, beta)
    lane.link(beta, mid)
    lane.link(mid, leaf)
    lane.link(gamma, leaf)                    # a second, LIVE whole above `leaf`
    lane.sdk.update_knowledge(mid, status="deprecated")

    cut = lane.preview(acme, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    # ⛔ the row must not say `mid` itself is "still used by" `gamma`: `mid` is
    # ALREADY ENDED and `gamma` holds `leaf`, not `mid` — the reason names a holder
    # of a PART BELOW it, and a relation that does not exist would be a false claim
    # in the surface a human confirms.
    assert reasons[mid] == "already ended; a part below it is still used by " \
        "component:gamma (live)"
    assert reasons[mid] != "still used by component:gamma (live)"
    assert "the walk stopped at the depth bound" not in cut["receipt"]
    assert cut["bounded"] is False

    # the deeper run is the same answer — which is what makes a retry pointless
    deeper = lane.preview(acme, max_depth=2)
    assert _ids(deeper["would_end"]) == _ids(cut["would_end"])
    assert deeper["bounded"] is False


def test_an_ended_part_is_not_disclosed_as_bound_cut_when_nothing_was_cut(lane):
    """An already-ended node the walk had ALREADY walked past — or one with no
    parts at all — is not the bound's doing, and claiming it was promises a retry
    that ends nothing new.

    Shape (the first case): `acme -> beta`, `acme -> feat`, `beta -> feat` with
    `feat` already ended and a leaf. At `max_depth=1` `feat` is a candidate in
    the SAME round its own parts are candidated — it is in the frontier because
    `beta` (planned at the boundary) is its whole. A disclosure that does not
    check that reports “the walk stopped … before its parts” about a node whose
    parts were enumerated right there, and sets `bounded`, whose whole purpose is
    to invite a retry. A retry at `max_depth=2` ends exactly the same entities.

    The second case is the ended LEAF beyond the bound: it has nothing below it,
    so nothing was truncated and no retry can help.
    """
    acme = lane.product("acme")
    beta, feat = lane.feature("beta"), lane.feature("auth endpoint")
    lane.link(acme, beta)
    lane.link(acme, feat)
    lane.link(beta, feat)
    # ⛔ `feat` MUST HAVE A PART for this case to exercise the guard it names.
    # Without one, `feat` is a LEAF and the empty-descent arm suppresses the row
    # (there is nothing below to truncate), so `part not in expanded` is never
    # reached — MEASURED: a mutant deleting only that guard left the file GREEN.
    # The leaf is held by a LIVE whole OUTSIDE the cascade on purpose: that is the
    # shape where the `expanded` guard is the ONLY thing that keeps the row off,
    # and where `bounded` must stay False because no deeper bound ends anything new.
    leaf = lane.feature("session token")
    gamma = lane.product("gamma")
    lane.link(feat, leaf)
    lane.link(gamma, leaf)                    # a live whole outside the cascade
    # ⛔ `leaf` stays LIVE and `gamma` stays LIVE: `_live_below` collects only a
    # LIVE bottom row, so deprecating the leaf empties `below` and the disclosure
    # branch is never reached at all (measured: the mutant stayed green with a
    # deprecated leaf and only reddens with a live one).
    lane.sdk.update_knowledge(feat, status="deprecated")

    cut = lane.preview(acme, max_depth=1)
    # nothing was cut by the bound, so no row and no retry invitation
    assert feat not in {row["id"] for row in cut["would_not"]}
    # ⛔ no receipt check here: the "(the walk stopped at the depth bound)" suffix
    # is emitted only for an EMPTY plan, and this plan is not empty, so asserting
    # its absence would grade nothing. The positive pin is the disclosure test.
    assert cut["bounded"] is False

    # …and the deeper run is the SAME answer, which is what makes the retry pointless
    deeper = lane.preview(acme, max_depth=2)
    assert _ids(deeper["would_end"]) == _ids(cut["would_end"])
    assert deeper["bounded"] is False

    # the ended LEAF beyond the bound: no parts, so no truncation to disclose
    other = lane.product("other")
    leaf = lane.feature("legacy import")
    lane.link(other, leaf)
    lane.sdk.update_knowledge(leaf, status="deprecated")

    at_zero = lane.preview(other, max_depth=0)

    assert leaf not in {row["id"] for row in at_zero["would_not"]}
    assert at_zero["bounded"] is False


def test_a_part_held_by_a_whole_the_bound_cut_is_told_the_bound_not_that_whole(lane):
    """One row's reason must not name as live a whole another row reports as cut.

    `R -> W1 -> W2 -> P` with `W1 -> P`, every node live. At `max_depth=1` the walk
    plans `R` and `W1`, and BOTH `W2` and `P` are candidates past the bound: `W2`
    is spared as bound-cut (its only whole, `W1`, is planned), so `P` — held by
    `W1` (planned) and `W2` (cut in this same round) — used to be spared with
    "still used by <W2> (live)", naming as live the very whole the receipt one
    line above reports as cut. Raising the bound DOES end something new there
    (`W2`, and with it `P`), so the bound is the true reason and `bounded` is
    owed.

    The control that must NOT move: a part held by a live whole OUTSIDE the
    cascade keeps the live reason and `bounded` stays False — that is
    `test_a_part_held_up_by_a_live_whole_is_spared_for_that_reason_even_under_a_bound`.
    """
    r = lane.product("acme")
    w1, w2 = lane.feature("beta"), lane.feature("mid")
    p = lane.feature("leaf")
    lane.link(r, w1)
    lane.link(w1, w2)
    lane.link(w2, p)
    lane.link(w1, p)                          # `P` has TWO wholes: one planned, one cut

    cut = lane.preview(r, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    # the whole the bound cut says so…
    assert reasons[w2] == "deeper than the cascade bound (max_depth=1)"
    # …and the part it holds says so too, instead of blaming a "live" whole
    assert reasons[p] == "deeper than the cascade bound (max_depth=1)", (
        f"P's reason names a whole the same receipt cut: {reasons[p]!r}")
    assert "(live)" not in reasons[p]
    assert cut["bounded"] is True

    # a deeper bound really does end something new, which is what `bounded` claims
    deeper = lane.preview(r, max_depth=2)
    assert w2 in _ids(deeper["would_end"]), (
        "`bounded` invited a retry that ended nothing new")

    # and the retry chain finishes at the unbounded walk
    full = lane.preview(r, max_depth=3)
    assert p in _ids(full["would_end"])
    assert full["bounded"] is False


def _no_live_reason_names_a_bound_cut(preview: dict) -> None:
    """The invariant both new tests below turn on, asserted as a BEHAVIOUR.

    A row spared `… (live)` names a whole that holds it up. The receipt must never
    name, in the same breath, a whole THIS call reports as cut by the bound: a
    deeper walk ends that whole (and the part with it), so `(live)` is false and
    the two rows contradict each other. Phrased over the rendered receipt rather
    than over ids, because the contradiction is what a human reads.
    """
    rows = preview["would_not"]
    cut = {row["entity"] for row in rows
           if row["reason"].startswith("deeper than the cascade bound")}
    for row in rows:
        if not row["reason"].endswith("(live)"):
            continue
        # ⛔ BOTH wordings the two branches emit, so this stays a real check after
        # the held-up row was reworded: "still used by X (live)" (a holder of the
        # PART) and "already ended; a part below it is still used by X (live)"
        # (a holder of a part BELOW). Parse on the marker, not on the prefix.
        marker = "still used by "
        assert marker in row["reason"], (
            f"a `(live)` row that does not say who holds it: {row['reason']!r}")
        named = row["reason"].split(marker, 1)[1].removesuffix(" (live)")
        assert named not in cut, (
            f"{row['entity']!r} is spared as held by {named!r} (live), but the same "
            f"receipt reports {named!r} as cut by the bound — a deeper walk ends it, "
            f"and this part with it. Reason: {row['reason']!r}")


def test_a_live_whole_that_is_itself_bound_cut_is_not_named_as_the_live_holder(lane):
    """`(live)` must name a whole the bound did NOT cut, even when several wholes exist.

    `R -> W1 -> W2 -> P`, `W1 -> W3`, `W1 -> P`, `W2 -> P`, `W3 -> P`, with `W3` held
    by a live `gamma` outside the cascade. At `max_depth=1` the walk plans `R` and
    `W1`; `W2` is spared as bound-cut (only whole `W1` is planned) while `W3` is NOT
    (its live whole `gamma` is untouched by the cascade). `P` is therefore not
    cut — but the pre-fix picker was `next(w for w in live_wholes if w not in
    planned)`, which can land on the CUT `W2` and report "still used by W2 (live)"
    with `W2` disclosed as cut one line above.
    """
    r = lane.product("acme")
    w1, w2, w3 = lane.feature("beta"), lane.feature("mid"), lane.feature("delta")
    p = lane.feature("leaf")
    gamma = lane.product("gamma")
    lane.link(r, w1)
    lane.link(w1, w2)
    lane.link(w1, w3)
    lane.link(w1, p)
    lane.link(w2, p)
    lane.link(w3, p)
    lane.link(gamma, w3)                      # W3 is held by something outside the cascade

    cut = lane.preview(r, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[w2] == "deeper than the cascade bound (max_depth=1)"
    assert w3 not in reasons or not reasons[w3].startswith("deeper than"), (
        "W3 must stay live — its holder is outside the cascade")
    _no_live_reason_names_a_bound_cut(cut)
    assert reasons[p].endswith("(live)"), reasons[p]


def test_an_ended_spine_is_judged_with_the_same_cut_set_as_a_live_part(lane):
    """The ended spine asks the bound question with the SAME `cut` set — not `planned` alone.

    `acme -> beta`, `beta -> mid` (ALREADY ENDED), `beta -> wholesaler`,
    `mid -> leaf`, `wholesaler -> leaf`. At `max_depth=1` the walk plans `acme` and
    `beta`; `wholesaler` is spared as bound-cut, and `leaf` — live, held up by
    `wholesaler` — is exactly what a deeper walk reaches. So the truncation at
    `mid` is REAL and must be disclosed. Judged against `planned` alone, `leaf`
    looked held by a live whole, the bound was withheld and `wholesaler` was named
    as live while the receipt disclosed it as cut.
    """
    acme = lane.product("acme")
    beta = lane.feature("beta")
    mid, wholesaler, leaf = (lane.feature("mid"), lane.feature("wholesaler"),
                             lane.feature("leaf"))
    lane.link(acme, beta)
    lane.link(beta, mid)
    lane.link(beta, wholesaler)
    lane.link(mid, leaf)
    lane.link(wholesaler, leaf)
    lane.sdk.update_knowledge(mid, status="deprecated")

    cut = lane.preview(acme, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[wholesaler] == "deeper than the cascade bound (max_depth=1)"
    assert reasons[mid] == (
        "already ended — the walk stopped at the depth bound (max_depth=1) "
        "before its parts"), reasons[mid]
    assert cut["bounded"] is True
    _no_live_reason_names_a_bound_cut(cut)

    # the deeper walk really does end something new, which is what `bounded` claims
    deeper = lane.preview(acme, max_depth=3)
    assert {wholesaler, leaf} <= set(_ids(deeper["would_end"]))


def test_the_bound_cut_set_is_closed_before_any_reason_is_written(lane):
    """The `cut_here` fixpoint is load-bearing for CORRECTNESS, not just ordering.

    `R -> W1`, `W1 -> W2`, `W2 -> P`, `W1 -> P`, and here `P` is created BEFORE
    `W2` so it sorts FIRST among the round's candidates. A single pass in candidate
    order would judge `P` while `W2` is not yet known to be cut, find no
    planned-free and cut-free whole, and raise on the `(live)` pick; at head the
    fixpoint closes first and both rows are the truth.
    """
    r = lane.product("acme")
    w1 = lane.feature("beta")
    p = lane.feature("leaf")                  # ⛔ created BEFORE `w2` on purpose
    w2 = lane.feature("mid")
    lane.link(r, w1)
    lane.link(w1, w2)
    lane.link(w2, p)
    lane.link(w1, p)

    cut = lane.preview(r, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[w2] == "deeper than the cascade bound (max_depth=1)"
    assert reasons[p] == "deeper than the cascade bound (max_depth=1)", reasons[p]
    _no_live_reason_names_a_bound_cut(cut)


def test_an_ended_spines_live_pick_names_only_a_whole_the_bound_did_not_cut(lane):
    """The ended-spine `(live)` PICK is pinned, not just the arm above it.

    Same shape as the disclosure test, plus a live `gamma -> leaf`: `leaf` now has
    TWO live wholes — `wholesaler` (which this round cuts by the bound) and
    `gamma` (which it does not). The arm that decides endable-vs-held is reached
    either way, so only the PICKER decides, and dropping `and w not in cut` from
    it re-emits the exact contradiction this branch removed: `mid` spared as held
    by a `wholesaler` the same receipt reports as cut.
    """
    acme = lane.product("acme")
    beta = lane.feature("beta")
    mid, wholesaler, leaf = (lane.feature("mid"), lane.feature("wholesaler"),
                             lane.feature("leaf"))
    gamma = lane.product("gamma")
    lane.link(acme, beta)
    lane.link(beta, mid)
    lane.link(beta, wholesaler)
    lane.link(mid, leaf)
    lane.link(wholesaler, leaf)
    lane.link(gamma, leaf)                    # a second live whole the bound does NOT cut
    lane.sdk.update_knowledge(mid, status="deprecated")

    cut = lane.preview(acme, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[wholesaler] == "deeper than the cascade bound (max_depth=1)"
    assert reasons[mid] == (
        "already ended; a part below it is still used by component:gamma (live)"), (
        reasons[mid])
    _no_live_reason_names_a_bound_cut(cut)


def test_an_ended_part_whose_only_child_is_an_argument_claims_no_cut(lane):
    """`_live_below` must not descend through an ARGUMENT, or it claims a cut that never happened.

    `acme -> beta -> mid`, `mid` ALREADY ENDED, and `mid`'s only child is a live
    `Point` (an argument — `link_entities(relation="hasPart")`, the same shape
    `test_arguments_are_listed_but_never_ended_by_a_cascade` uses). Arguments never
    cascade, so no deeper walk ends that point: disclosing a truncation here would
    name a cut that does not exist and set `bounded`, inviting a retry that ends
    exactly the same entities. The `_is_structure` filter in `_live_below` is what
    keeps the descent out of the argument.
    """
    acme = lane.product("acme")
    beta = lane.feature("beta")
    mid = lane.feature("mid")
    lane.link(acme, beta)
    lane.link(beta, mid)
    argument = lane.point("the endpoint is fast")
    lane.link(mid, argument)                  # an argument below an ENDED part
    lane.sdk.update_knowledge(mid, status="deprecated")

    cut = lane.preview(acme, max_depth=1)

    assert mid not in {row["id"] for row in cut["would_not"]}
    assert cut["bounded"] is False
    # and no deeper walk ends anything new — which is what makes the claim true
    deeper = lane.preview(acme, max_depth=5)
    assert _ids(deeper["would_end"]) == _ids(cut["would_end"])


def test_a_node_already_walked_that_returns_through_a_cycle_is_not_reported_as_cut(lane):
    """The cycle spelling of the same rule: `root <-> bee`, both already ended. At
    `max_depth=1` the node arriving past the bound is the ROOT itself, whose parts
    the walk already enumerated — so the truncation report would name the root as
    "1 entity below it ... stopped at the depth bound", which is both a cut that
    did not happen and a row about the root sitting under its own headline."""
    root, bee = lane.feature("root"), lane.feature("bee")
    lane.link(root, bee)
    lane.link(bee, root)
    # ⛔ a LIVE part under the root keeps this shape from being vacuous: without it
    # `_live_below(root)` is empty and the row is suppressed by the empty descent
    # rather than by anything about the cycle. WITH it a guard-less walk used to
    # claim the bound cut `orphan`; after the ended arm's `planned` filter landed it
    # is refused for a second reason too (orphan is planned at depth 1 — this call
    # ends it anyway), so this test now pins the CYCLE spelling of the rule and the
    # `part not in expanded` guard's pin is
    # test_an_ended_part_is_not_disclosed_as_bound_cut_when_nothing_was_cut
    # (measured: deleting the guard reddens that one, not this one).
    orphan = lane.feature("orphan under the cycle")
    lane.link(root, orphan)
    for node in (root, bee):
        lane.sdk.update_knowledge(node, status="deprecated")

    cyclic = lane.preview(root, max_depth=1)

    assert cyclic["bounded"] is False
    assert cyclic["would_not"] == []
    assert orphan in _ids(cyclic["would_end"])


def test_a_live_part_below_an_ended_part_is_not_a_bound_claim_when_this_call_ends_it(lane):
    """A truncation is owed only where a deeper walk ends something NEW.

    `root` live, `leaf` ended, `root <-> leaf`: the cycle sends the ended leaf back
    past the bound as a part of the root, so at `max_depth=0` it is disclosed and
    `bounded` set — but the only live row below `leaf` is the ROOT, which this call
    ends anyway (`you asked`, depth 0). No deeper bound ends anything new: measured,
    `max_depth=1` ends the identical set and reports `bounded=False`, so the
    receipt's “the walk stopped at the depth bound” was a retry invitation that
    cannot help — the over-claim this branch exists to remove, one level down.
    """
    root, leaf = lane.feature("root"), lane.feature("leaf")
    lane.link(root, leaf)
    lane.link(leaf, root)
    lane.sdk.update_knowledge(leaf, status="deprecated")

    cut = lane.preview(root, max_depth=0)

    assert cut["would_not"] == []
    assert cut["bounded"] is False
    assert "the walk stopped at the depth bound" not in cut["receipt"]

    deeper = lane.preview(root, max_depth=1)
    assert _ids(deeper["would_end"]) == _ids(cut["would_end"]) == [root]
    assert deeper["bounded"] is False


def test_a_spare_row_from_an_earlier_round_is_rejudged_against_the_last_cut_set(lane):
    """`cut_here` is round-local; the receipt is not.

    `R -> P`, `R -> A`, `A -> W`, `W -> P`, all live, `max_depth=1`: `P` is spared in
    round 1 — “still used by W (live)”, because `W` was unplanned then — and `W` is
    CUT by the bound in the boundary round. A spared part is re-candidated only when
    its named whole gets PLANNED, and a cut whole never does, so the stale reason
    survived into a receipt that reports `W` as “deeper than the cascade bound”
    (measured). The boundary round now re-judges every part it still holds a spare
    row for, so one predicate decides both.
    """
    r = lane.product("acme")
    p, a, w = lane.feature("p"), lane.feature("a"), lane.feature("w")
    lane.link(r, p)
    lane.link(r, a)
    lane.link(a, w)
    lane.link(w, p)

    cut = lane.preview(r, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[w] == "deeper than the cascade bound (max_depth=1)"
    assert reasons[p] == "deeper than the cascade bound (max_depth=1)", (
        f"P still blames a whole the same receipt reports as cut: {reasons[p]!r}")
    assert cut["bounded"] is True
    _no_live_reason_names_a_bound_cut(cut)

    # the bound is the true reason: a deeper walk ends the whole chain
    deeper = lane.preview(r, max_depth=3)
    assert {w, p} <= set(_ids(deeper["would_end"]))


def test_a_reconsidered_spare_row_that_is_not_bound_cut_keeps_its_live_holder(lane):
    """`reconsider` must be able to answer NO — and that answer must be pinned.

    Same `R -> P`, `R -> A`, `A -> W`, `W -> P` chain, but `W` is now ALSO held by a
    live `gamma` outside the cascade, so the bound cuts nothing: `P` is re-candidated
    in the boundary round only because it holds a spare row (`P` is a child of `R`,
    not of the depth-1 frontier `{A}`), and the re-judgement must keep the live
    holder, `bounded` must stay False and every deeper bound must end the same set.

    A `reconsider` that declared its parts cut instead printed “deeper than the
    cascade bound (max_depth=1)” with `bounded=True` over a retry that ends nothing
    (`max_depth=2` ends the identical set) — measured, and it left the whole suite
    GREEN, because only the positive direction of the new branch was pinned.

    ⛔ WHAT THIS TEST DOES *NOT* DISCRIMINATE (measured): zeroing `reconsider` leaves
    this receipt BYTE-IDENTICAL — the round-1 spared row already says `still used by
    component:w (live)`, which is also the correct answer — so no assertion here
    depends on the row having been reconsidered. The removal of `reconsider` is
    caught by its sibling `test_a_spare_row_from_an_earlier_round_is_rejudged_
    against_the_last_cut_set`; this one pins the other half, that a reconsidered part
    is not DECLARED cut.
    """
    r = lane.product("acme")
    p, a, w = lane.feature("p"), lane.feature("a"), lane.feature("w")
    gamma = lane.product("gamma")
    lane.link(r, p)
    lane.link(r, a)
    lane.link(a, w)
    lane.link(w, p)
    lane.link(gamma, w)                  # a live whole OUTSIDE the cascade holds W up

    cut = lane.preview(r, max_depth=1)

    reasons = {row["id"]: row["reason"] for row in cut["would_not"]}
    assert reasons[p] == "still used by component:w (live)", (
        f"P was reconsidered and nothing cut it, so it keeps its live holder: "
        f"{reasons[p]!r}")
    assert reasons[w] == "still used by component:gamma (live)", reasons[w]
    assert cut["bounded"] is False
    # ⛔ no `_no_live_reason_names_a_bound_cut(cut)` here, deliberately: with
    # `bounded is False` no row can start with “deeper than the cascade bound”, so
    # that helper's cut set is necessarily empty and the call would grade nothing.
    # It grades where `bounded` is True (the sibling positive test).

    # …and the bound really is not the reason: a deeper walk ends the same set
    deeper = lane.preview(r, max_depth=2)
    assert _ids(deeper["would_end"]) == _ids(cut["would_end"])
    assert deeper["bounded"] is False


def test_a_chain_prunes_to_the_fixpoint_and_a_depth_bound_is_reported(lane):
    """`a chain of 3 deprecates only when each link's last whole is gone` — the
    part that becomes deprecated this way is itself the last whole above something
    further down — and the bound TRUNCATES LOUDLY rather than silently."""
    acme = lane.product()
    feature = lane.feature("vector recall")
    sub = lane.feature("hybrid recall tuning")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    lane.set_write(operation="add", word="hasPart", source=feature, members=[sub])

    full = lane.preview(acme)
    assert [(row["id"], row["depth"]) for row in full["would_end"]] == [
        (acme, 0), (feature, 1), (sub, 2)]

    bound = lane.preview(acme, max_depth=1)

    assert bound["bounded"] is True
    assert _ids(bound["would_end"]) == [acme, feature]
    spared = {row["id"]: row["reason"] for row in bound["would_not"]}
    assert "deeper than the cascade bound" in spared[sub]
    lane.apply(acme, max_depth=1, confirmation=bound["confirmation"])
    assert lane.status(acme) == "deprecated"
    assert lane.status(feature) == "deprecated"
    assert lane.status(sub) is None            # reported, never silently pruned


def test_a_parts_depth_is_structural_not_the_order_its_id_sorts_in(lane):
    """A part's depth is 1 + the deepest whole that must end before it, so a part
    that is the member of TWO wholes is always reported one level below the
    deeper one.

    `acme` sources `{middle, shared}` and `middle` also sources `{shared}`, so
    `shared` must end after `middle`. The intermediate is created FIRST on
    purpose: ids sort with creation order, and a depth taken from the round a
    sibling happened to be planned in would put `shared` at `middle`'s own depth
    — and at `max_depth=1` would END it inside a bound it is actually beyond.
    """
    acme = lane.product()
    middle = lane.feature("hybrid ranking")      # created BEFORE the shared part
    shared = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme,
                   members=[middle, shared])
    lane.set_write(operation="add", word="hasPart", source=middle,
                   members=[shared])

    full = lane.preview(acme)

    assert [(row["display"], row["depth"]) for row in full["would_end"]] == [
        ("acme memory", 0), ("hybrid ranking", 1), ("vector recall", 2)]

    bound = lane.preview(acme, max_depth=1)

    assert bound["bounded"] is True
    assert _ids(bound["would_end"]) == [acme, middle]
    spared = {row["id"]: row["reason"] for row in bound["would_not"]}
    assert shared in spared
    assert "deeper than the cascade bound" in spared[shared]


def test_a_has_part_cycle_terminates_and_ends_both_sides(lane):
    """`hasPart` is `<->` and nothing forbids a cycle: the walk must terminate on a
    bound it can report, never hang. A two-node cycle is the smallest one."""
    left = lane.product("left half")
    right = lane.product("right half")
    lane.set_write(operation="add", word="hasPart", source=left, members=[right])
    lane.set_write(operation="add", word="hasPart", source=right, members=[left])

    preview = lane.preview(left)

    assert sorted(_ids(preview["would_end"])) == sorted([left, right])
    assert preview["bounded"] is False
    lane.apply(left, confirmation=preview["confirmation"])
    assert lane.status(left) == "deprecated"
    assert lane.status(right) == "deprecated"


# ══════════════════════════════════════════════════════════════════════════
# Arguments never cascade — they are reported, not changed
# ══════════════════════════════════════════════════════════════════════════

def test_arguments_are_listed_but_never_ended_by_a_cascade(lane):
    """`0 Points (arguments) deprecated by a cascade, ever` — a Point that argued
    about the product stays exactly as it was, and the preview says so (`REFERENCED
    ARGUMENTS — NOT deprecated, review for mootness`), because a human who expected
    the claims cleaned up must learn that here, not later.

    A Point that is a `hasPart` PART is the harder half: it is in the tree, and it
    still does not cascade — an argument is not structure.
    """
    acme = lane.product()
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    claim = lane.point("vector recall is the differentiator")
    lane.sdk.link_entities(relation="references", from_id=claim, to_id=acme)
    argument_part = lane.point("a note that hangs off the product")
    lane.link(acme, argument_part)
    before = {node: lane.status(node) for node in (claim, argument_part)}

    preview = lane.preview(acme)

    assert claim in [point["id"] for entry in preview["arguments"]
                     for point in entry["points"]]
    assert "REFERENCED ARGUMENTS" in preview["receipt"]
    assert "vector recall is the differentiator" in preview["receipt"]
    spared = {row["id"]: row["reason"] for row in preview["would_not"]}
    assert "arguments never cascade" in spared[argument_part]

    lane.apply(acme, confirmation=preview["confirmation"])

    assert lane.status(acme) == "deprecated"
    assert {node: lane.status(node) for node in (claim, argument_part)} == before


def test_the_argument_listing_does_not_depend_on_something_being_spared(lane):
    """The referenced-arguments block must stand on its own: when every part in
    the tree is being ended, nothing is spared, so the citing Point is disclosed
    by the arguments block alone — and the block names the entity it argues about.

    Reading the argued-about entity off the spared list makes the block work only
    by accident: an empty spared list raises instead of listing the argument, and
    a non-empty one names the wrong entity.
    """
    acme = lane.product()
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    claim = lane.point("vector recall is the differentiator")
    lane.sdk.link_entities(relation="references", from_id=claim, to_id=acme)

    preview = lane.preview(acme)

    assert preview["would_not"] == []
    assert [(entry["entity"], entry["rendered"]) for entry in preview["arguments"]] == [
        (acme, "component:acme memory")]
    assert [point["id"] for entry in preview["arguments"]
            for point in entry["points"]] == [claim]
    argued = next(row for row in preview["lines"] if "Point argues" in row)
    assert "about component:acme memory" in argued

    lane.apply(acme, confirmation=preview["confirmation"])
    assert lane.status(claim) == "live"        # reported, never ended


# ══════════════════════════════════════════════════════════════════════════
# The confirmation is bound to the plan it previewed
# ══════════════════════════════════════════════════════════════════════════

def test_a_graph_that_changed_between_the_calls_is_refused_and_nothing_is_written(lane):
    """`a changed graph between the two calls is refused, not silently applied` —
    including a change that ADDS a coupling, which a node-set-only token would have
    missed (the confirmed call would then delete a coupling the human never saw)."""
    acme = lane.product()
    feature = lane.feature("vector recall")
    rival = lane.point("Primitive")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    lane.set_write(operation="add", word="competesWith", source=acme, members=[rival])

    preview = lane.preview(acme)
    # the graph moves: a fourth coupling appears on a set this cascade empties
    lane.set_write(operation="add", word="competesWith", source=acme,
                   members=[lane.point("Mem0")])
    operators_after_drift = lane.operators()

    with pytest.raises(CascadeRefused) as excinfo:
        lane.apply(acme, confirmation=preview["confirmation"])

    message = str(excinfo.value)
    assert REFUSAL_CONFIRMATION_STALE in message
    assert "graph changed" in message
    assert lane.status(acme) is None                   # nothing was written
    assert lane.status(feature) is None
    assert lane.operators() == operators_after_drift

    # the repair the refusal names works
    fresh = lane.preview(acme)
    assert fresh["couplings_removed"] == preview["couplings_removed"] + 2
    applied = lane.apply(acme, confirmation=fresh["confirmation"])
    assert applied["couplings_removed"] == fresh["couplings_removed"]
    assert lane.operators() == []


def test_a_mitigation_added_after_the_preview_is_refused_not_lost_unannounced(lane):
    """The confirmation is bound to the LOSS the preview disclosed, not only to
    the nodes and the couplings: a mitigation attached between the two calls would
    be deleted by a call whose preview promised the human the loss was zero — and
    a mitigation is the one thing deleting an operator makes unrecoverable
    (#15195's obligation, which is why the loss is disclosed at all).

    The operator ids are unchanged by that edit, so a token bound only to the node
    set and the couplings would confirm it.
    """
    acme = lane.product()
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    preview = lane.preview(acme)
    assert (preview["couplings_removed"], preview["mitigations_lost"]) == (1, 0)

    late = lane.point("a mitigation added after the preview")
    for operator_id in lane.operators():
        lane.query("MATCH (m:Point {id:$m}) MATCH (op:Point {id:$o}) "
                   "MERGE (op)-[:mitigated_by]->(m)", m=late, o=operator_id)

    with pytest.raises(CascadeRefused) as excinfo:
        lane.apply(acme, confirmation=preview["confirmation"])

    assert REFUSAL_CONFIRMATION_STALE in str(excinfo.value)
    assert lane.status(acme) is None                   # nothing was written
    assert lane.status(feature) is None
    assert lane.operators()                            # no operator was deleted

    fresh = lane.preview(acme)
    assert fresh["mitigations_lost"] == 1
    applied = lane.apply(acme, confirmation=fresh["confirmation"])
    assert (applied["couplings_removed"], applied["mitigations_lost"]) == (1, 1)


def test_a_confirmation_is_required_and_a_second_run_is_a_no_op(lane):
    """The two-call protocol is not a flag: a call with no token writes nothing.
    And `running it twice must not double-count or double-delete` — the second
    preview finds nothing live to prune and the second confirmed call writes
    nothing at all."""
    acme = lane.product()
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])

    with pytest.raises(CascadeRefused) as excinfo:
        lane.apply(acme)
    assert REFUSAL_CONFIRMATION_REQUIRED in str(excinfo.value)
    assert lane.status(acme) is None

    first = lane.deprecate(acme)
    assert first["couplings_removed"] == 1
    journal_after_first = len(lane.journal_rows())

    second_preview = lane.preview(acme)
    assert second_preview["would_end"] == []
    assert second_preview["couplings_removed"] == 0
    assert second_preview["receipt"].startswith("nothing to cascade")

    second = lane.apply(acme, confirmation=second_preview["confirmation"])
    assert second["changed"] is False
    assert second["applied"] == []
    assert second["couplings_removed"] == 0
    assert lane.status(acme) == "deprecated"
    assert lane.status(feature) == "deprecated"
    assert lane.operators() == []
    assert len(lane.journal_rows()) == journal_after_first


def test_an_interrupted_cascade_is_completed_by_the_next_run(lane):
    """Idempotence must also heal a PARTIAL run: if the whole was ended and the
    parts were not (a crash between the writes), the next preview finds the parts
    held up by no live whole and finishes the pruning."""
    acme = lane.product()
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=acme, members=[feature])
    lane.sdk.update_knowledge(acme, status="deprecated")   # the interrupted half
    assert lane.status(feature) is None

    preview = lane.preview(acme)

    assert _ids(preview["would_end"]) == [feature]
    assert preview["would_end"][0]["reason"] == "no live whole is left"
    # ⛔ The receipt is the contract the human confirms, so its header must name
    # what THIS call ends. `acme` is already deprecated and `apply` deliberately
    # does not re-write it, so heading the receipt "deprecating acme" names a
    # write that will not happen.
    header = preview["receipt"].splitlines()[0]
    assert "already ended" in header
    assert "component:acme memory" in header
    assert "deprecating component:acme memory" not in preview["receipt"]
    assert "component:vector recall" in preview["receipt"]

    applied = lane.apply(acme, confirmation=preview["confirmation"])

    assert lane.status(feature) == "deprecated"
    assert "deprecating component:acme memory" not in applied["receipt"]
    assert "component:acme memory, which was already ended" in applied["receipt"]


def test_a_nothing_to_cascade_headline_does_not_claim_the_subtree_is_ended(lane):
    """The headline states only what is KNOWN: when the root is already ended but
    a part below it is held up by another live whole, that part is SPARED — and
    the reply must say so rather than claim no live part is left, which the
    `WOULD NOT DEPRECATE` row a few lines below would contradict."""
    root = lane.product("acme memory")
    other = lane.product("beta memory")
    endpoint = lane.api("auth endpoint")
    lane.set_write(operation="add", word="hasPart", source=root, members=[endpoint])
    lane.link(other, endpoint)                     # a second, live whole
    lane.sdk.update_knowledge(root, status="deprecated")

    preview = lane.preview(root)

    assert preview["would_end"] == []
    assert [row["id"] for row in preview["would_not"]] == [endpoint]
    assert "no live part below it is left" not in preview["receipt"]
    assert "1 entity below it is NOT ended by this call" in preview["receipt"]

    # ⛔ an ALREADY-ENDED argument is still spared, and the sentence must not
    # call it "live" — it was ended, just not by this call.
    note = lane.point("a note that is already ended")
    lane.link(root, note)
    lane.sdk.update_knowledge(note, status="deprecated")

    argued = lane.preview(root)

    assert note in [row["id"] for row in argued["would_not"]]
    assert "live entity" not in argued["receipt"]
    assert "2 entities below it are NOT ended by this call" in argued["receipt"]

    # the same headline when the walk was cut by the bound. The part added here
    # has NO live whole left (its only whole is the already-ended root), so the
    # bound is exactly what stopped the walk — the bound is the real reason, and
    # `endpoint` above is spared for the other one.
    leftover = lane.feature("legacy import")
    lane.set_write(operation="add", word="hasPart", source=root, members=[leftover])
    cut = lane.preview(root, max_depth=0)

    assert cut["would_end"] == []
    assert {row["id"]: row["reason"] for row in cut["would_not"]}[leftover] \
        == "deeper than the cascade bound (max_depth=0)"
    assert cut["bounded"] is True
    assert "the walk stopped at the depth bound" in cut["receipt"]


def test_a_cascade_interrupted_two_levels_deep_is_healed(lane):
    """The idempotent repair is not one level deep. A run that ended the root AND
    an intermediate — what a `CascadeIncomplete` refusal at depth 2 leaves, or two
    hand endings — must still find the leaf that nothing live holds up, even
    though the whole it hangs from is already ended: the walk TRAVERSES an ended
    whole instead of stopping at it."""
    root = lane.product("acme memory")
    mid = lane.feature("vector recall")
    leaf = lane.feature("hybrid recall tuning")
    lane.set_write(operation="add", word="hasPart", source=root, members=[mid])
    lane.set_write(operation="add", word="hasPart", source=mid, members=[leaf])
    lane.sdk.update_knowledge(root, status="deprecated")
    lane.sdk.update_knowledge(mid, status="deprecated")   # the interrupted half
    assert lane.status(leaf) is None

    preview = lane.preview(root)

    assert _ids(preview["would_end"]) == [leaf]
    assert preview["would_end"][0]["reason"] == "no live whole is left"

    lane.apply(root, confirmation=preview["confirmation"])
    assert lane.status(leaf) == "deprecated"


# ══════════════════════════════════════════════════════════════════════════
# The words: superseded cascades, and un-ending does not
# ══════════════════════════════════════════════════════════════════════════

def test_superseded_cascades_and_a_part_mirrors_the_word_only_where_it_can(lane):
    """The owner ruling `superseded cascades too`, and the one detail it left to the
    implementation: a part mirrors the whole's word where a successor is named for
    it, and is `deprecated` where none is — because `superseded` MEANS replaced, so
    it cannot be said about a part whose replacement the cascade would be inventing.
    """
    old, new = lane.product("acme v1"), lane.product("acme v2")
    mirrored, unreplaced = lane.feature("vector recall"), lane.feature("legacy import")
    replaced_by = lane.feature("vector recall v2")
    lane.set_write(operation="add", word="hasPart", source=old,
                   members=[mirrored, unreplaced])

    preview = lane.preview(old, word="superseded", successor=new,
                           successors={mirrored: replaced_by})

    assert "WOULD SUPERSEDE" in preview["receipt"]
    rows = {row["id"]: row for row in preview["would_end"]}
    assert rows[old]["word"] == "superseded" and rows[old]["successor"] == new
    assert rows[mirrored]["word"] == "superseded"
    assert rows[mirrored]["successor"] == replaced_by
    assert rows[unreplaced]["word"] == "deprecated"
    assert "deprecated — all 1 of its wholes are being superseded" in preview["receipt"]

    lane.apply(old, word="superseded", successor=new,
               successors={mirrored: replaced_by},
               confirmation=preview["confirmation"])

    assert lane.status(old) == "superseded"
    assert lane.status(mirrored) == "superseded"
    assert lane.status(unreplaced) == "deprecated"
    superseded_by = lane.query(
        "MATCH (n) WHERE n.id = $i RETURN n.supersededBy", i=mirrored)
    assert superseded_by[0][0] == replaced_by


def test_superseding_without_a_successor_is_refused_before_anything_is_promised(lane):
    """`superseded` names the replacement (ONTOLOGY §4.3, enforced by the door), so a
    preview that cannot name one must refuse rather than return a plan the confirmed
    call could never perform."""
    acme = lane.product()
    lane.set_write(operation="add", word="hasPart", source=acme,
                   members=[lane.feature("vector recall")])

    with pytest.raises(CascadeRefused) as excinfo:
        lane.preview(acme, word="superseded")

    assert REFUSAL_SUCCESSOR_REQUIRED in str(excinfo.value)
    assert "`deprecated`" in str(excinfo.value)        # the writable alternative
    assert lane.status(acme) is None


def test_un_ending_does_not_cascade_and_the_verb_refuses_a_non_ending_word(lane):
    """`un-deprecating does not cascade` — bringing a whole back must not resurrect
    what was ended below it — and the cascade verb REFUSES a non-ending word
    outright rather than doing half of it.

    ⚠️ Scope, stated rather than hidden: a terminal `:Object`/`:Subject` cannot be
    raised at all through `update_knowledge` (ONTOLOGY §4.3), so the only reachable
    "raise" on a whole is `draft → live`. That path is what this asserts: a
    promotion ends nothing below it, because the cascade is never a promotion's
    caller.
    """
    draft = lane.sdk.create_entity(
        "object", "acme preview", objectKind="product-strategy:component",
        status="draft")["node"]["id"]
    feature = lane.feature("vector recall")
    lane.set_write(operation="add", word="hasPart", source=draft, members=[feature])
    lane.deprecate(draft)
    assert lane.status(feature) == "deprecated"

    with pytest.raises(CascadeRefused) as excinfo:
        lane.preview(draft, word="live")
    assert REFUSAL_NOT_AN_ENDING in str(excinfo.value)
    assert "update_knowledge" in str(excinfo.value)    # the performable repair

    # a promotion of a WHOLE ends nothing below it
    fresh_whole = lane.sdk.create_entity(
        "object", "acme two", objectKind="product-strategy:component",
        status="draft")["node"]["id"]
    child = lane.feature("hybrid ranking")
    lane.set_write(operation="add", word="hasPart", source=fresh_whole,
                   members=[child])
    before = lane.status(child)

    lane.sdk.update_knowledge(fresh_whole, status="live")

    assert lane.status(fresh_whole) == "live"
    assert lane.status(child) == before


# ══════════════════════════════════════════════════════════════════════════
# Refusals: three parts, and nothing written
# ══════════════════════════════════════════════════════════════════════════

def test_the_root_must_resolve_and_be_structure(lane):
    """An argument is not structure (arguments never cascade), and a name that
    matches nothing is not guessed at — each with the repair that works."""
    acme = lane.product()
    claim = lane.point("vector recall is the differentiator")

    with pytest.raises(CascadeRefused) as excinfo:
        lane.preview("no such entity anywhere")
    assert REFUSAL_ENTITY_UNRESOLVED in str(excinfo.value)

    with pytest.raises(CascadeRefused) as excinfo:
        lane.preview(claim)
    assert REFUSAL_NOT_STRUCTURE in str(excinfo.value)
    assert "update_knowledge" in str(excinfo.value)

    assert lane.status(acme) is None
    assert lane.status(claim) == "live"


def test_a_negative_depth_bound_is_refused_not_silently_ignored(lane):
    """A caller can compute a bound (`depth - 1`) and hand it over negative. The
    walk must refuse that, not end the root and report `bounded=False` — the
    silent truncation the bound exists to make loud.

    `0` stays meaningful: end only the root, and SAY every part was cut.
    """
    acme = lane.product()
    lane.set_write(operation="add", word="hasPart", source=acme,
                   members=[lane.feature("vector recall")])

    with pytest.raises(CascadeRefused) as excinfo:
        lane.preview(acme, max_depth=-1)
    assert REFUSAL_MAX_DEPTH_INVALID in str(excinfo.value)
    assert "`0`" in str(excinfo.value)         # the writable alternative
    assert lane.status(acme) is None

    root_only = lane.preview(acme, max_depth=0)

    assert _ids(root_only["would_end"]) == [acme]
    assert root_only["bounded"] is True
