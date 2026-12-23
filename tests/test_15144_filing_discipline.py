"""#15144 — the extractor's filing discipline, carried into the MCP doors.

Five transfers, each pinned by a test that FAILS on the head this issue was
filed against:

1. **Identity (S3)** — the write doors resolve before minting and SAY which
   happened (`minted` / `resolved` / `merged`), so a caller can tell an
   idempotent re-mention from a second node (invariant **I1**).
2. **Connections (S5)** — the write reply carries the two S5 jobs as STRUCTURE:
   the batch's own unwired pieces, and the stored beliefs this write supports /
   contradicts / supersedes. (#11796's placeholder is the concrete defect.)
3. **Provenance (S6)** — attaching a Source is the easy default (one argument on
   the write), and a caller who supplied none gets a STRUCTURED gap.
4. **Pack business logic (§9)** — a `dev:epic -> dev:issue`-style link is
   creatable through the pack's own declaration, not refused for naming it.
5. **Refusal audit** — recorded on #15144; the removals are pinned here where
   they are mechanical.

⛔ Every graph name is minted through `_uniq`: a URI-set lane (`tools/
test_lane.py run`) redirects `tmp_path` to a SHARED container graph, so a fixed
name would hand two runs the same node — and the create door is idempotent on a
name by design (that is the point of transfer 1).
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.connection_dispatch import stated_opposition
from tortoise.sdk import TortoiseSDK

TEST_GRAPH = "tortoise_test_15144_filing"


def _uniq(prefix: str) -> str:
    """A name no other run can collide with (see the module docstring)."""
    return f"{prefix} {uuid.uuid4().hex[:10]}"


@pytest.fixture
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "filing.db"), namespace=TEST_GRAPH,
                    event_log_path=str(events / "events.jsonl"))
    yield s
    # No graph wipe: under a URI-set lane this graph IS the shared container,
    # where a graph-wide DELETE would destroy every other test's nodes. Every
    # endpoint is minted through `_uniq`, so residue is harmless.
    s.close()


def _edges(sdk, src, dst):
    return sdk._get_proj().g.query(
        "MATCH (a {id:$a})-[r]->(b {id:$b}) "
        "RETURN type(r), r.label, r.direction",
        params={"a": src, "b": dst}).result_set


# ── transfer 1 — S3 identity, REPORTED ───────────────────────────────────


def test_entity_create_reports_minted_then_resolved(sdk):
    """A second write of a held name must SAY it resolved, not stay silent.

    MEASURED on the issue's head: the two calls returned the SAME id and the
    reply carried no key at all about identity — the resolution was invisible,
    which is the blindness I1 exists to prevent.
    """
    name = _uniq("Acme Holdings")
    first = sdk.create_entity("object", name, objectKind="dev:api")
    second = sdk.create_entity("object", name, objectKind="dev:api")

    assert first["identity"]["outcome"] == "minted"
    assert second["identity"]["outcome"] == "resolved"
    assert first["identity"]["id"] == second["identity"]["id"]
    assert second["identity"]["basis"], "the reply must say WHY it resolved"


def test_subject_create_reports_the_same_way(sdk):
    name = _uniq("Ada Lovelace")
    first = sdk.create_entity("subject", name, subjectKind="core:naturalPerson")
    second = sdk.create_entity("subject", name, subjectKind="core:naturalPerson")
    assert first["identity"]["outcome"] == "minted"
    assert second["identity"]["outcome"] == "resolved"
    assert first["identity"]["id"] == second["identity"]["id"]


def test_point_create_reports_a_dedup_fold_as_merged(sdk):
    """A dedup hit is a MERGE, and the reply must not call it a mint.

    The claim door already folded on `(pointKind, content_hash)`; nothing said
    so, so a caller re-running a batch could not tell a fold from a duplicate.
    """
    content = _uniq("The retry storm causes the deadline slip.")
    first = sdk.create_entity("point", content, pointKind="statement")
    second = sdk.create_entity("point", content, pointKind="statement")
    assert first["identity"]["outcome"] == "minted"
    assert second["identity"]["outcome"] == "merged"
    assert second["identity"]["id"] == first["identity"]["id"]


# ── transfer 2 — S5's two jobs, structured ───────────────────────────────


def test_write_reply_carries_the_two_s5_jobs(sdk):
    claim = sdk.create_entity(
        "point", _uniq("The retry storm causes the deadline slip."),
        pointKind="statement")
    connections = claim["connections"]

    assert set(connections) == {"stored", "batch"}
    assert set(connections["stored"]) == {
        "supports", "contradicts", "supersedes", "checked"}
    # `supersedes` is an OBJECT while no detector exists — an empty list would
    # claim "nothing supersedes" about a question that was never asked (AX §2).
    assert connections["stored"]["supersedes"]["available"] is False
    assert connections["stored"]["checked"]["rows_scanned"] >= 0
    # A single write has no batch, and says so instead of pretending it checked.
    assert connections["batch"]["checked"] is False


def test_a_nand_needs_asserted_incompatibility_not_a_shared_word(sdk):
    """`#15452` — BOTH directions of the one decider, in one test.

    The door announced a contradiction from a marker word plus ONE shared term
    (`"2 shared term(s) with 'written'; one side is marked negative and the other
    is not"`), which is how the issue's probe — a sentence asserting nothing about
    the candidates — was reported as three contradictions. `#14924`'s ruling: a
    NAND may be announced only when the TEXT asserts incompatibility, so a shared
    word must not be one, and a stated opposition must still be one.
    """
    shared = uuid.uuid4().hex[:8]
    # ⛔ THE SEED CARRIES THE MARKER ON PURPOSE. A "no NAND" assertion whose two
    # sides contain NO marker word passes on the pre-fix tree as well — the deleted
    # rule required exactly one side marked, so such a fixture discriminates nothing
    # (measured: both halves of this test were green at `8af6e1845c` (the base) before the seed
    # gained its `not`). With the marker on one side, the old substring XOR emits a
    # NAND here and the assertion reds.
    sdk.create_entity(
        "point", f"Durability note {shared} was not written to the staging ledger.",
        pointKind="statement")
    probe = sdk.create_entity(
        "point", f"Record durability probe {shared}: this exact claim must appear "
                 "in the Postgres record", pointKind="statement")
    stored = probe["connections"]["stored"]
    assert stored["contradicts"] == [], (
        "a shared word is a candidate filter, never an assertion of "
        "incompatibility — a contradiction here is the lexical rule #15452 is about")
    assert any(row["relation"] == "IMPL" for row in stored["supports"]), (
        "the shared-term row must still surface as a candidate")

    # …and the feature is not disabled: a stated opposition is still a NAND.
    subject = _uniq("the field battery")
    twin = sdk.create_entity("point", f"{subject} is replaceable.",
                            pointKind="statement")
    claim = sdk.create_entity("point", f"{subject} is not replaceable.",
                             pointKind="statement")
    pairs = [(row["candidate"], row["relation"])
             for row in claim["connections"]["stored"]["contradicts"]]
    assert (twin["identity"]["id"], "NAND") in pairs, (
        f"a stated opposition must still be announced: {pairs}")

    # ⛔ The decider itself, on the input that has no assertion in it at all: two
    # statements that reduce to nothing but cues were `∅ == ∅` by the equality test
    # and returned True, announcing a NAND between claims that say nothing. The
    # seam's own callers cannot reach it; the write door and any SDK caller can.
    assert stated_opposition("the battery is replaceable",
                             "the battery is not replaceable")[0] is True
    assert stated_opposition("not", "") == (False, frozenset())

    # …and the per-call cache is keyed by the text the decision SEES, so two
    # different non-string inputs cannot collapse onto one entry (the constant-key
    # spelling reused the first text's tokens for the second and switched the
    # decider off — measured).
    class _Text:
        def __init__(self, value: str) -> None:
            self.value = value

        def __str__(self) -> str:
            return self.value

    cache: dict = {}
    assert stated_opposition(_Text("the battery is replaceable"),
                             _Text("the battery is not replaceable"),
                             _seq_cache=cache)[0] is True


def test_two_marked_claims_agree_rather_than_contradict(sdk):
    """The OTHER half of the XOR — the case the change is FOR (#15163 P2-5).

    ⛔ THE MUTANT THIS ROW EXISTS FOR: reverting `row_neg != call_neg` to
    `row_neg or call_neg` left every assertion in the row above GREEN — the
    negated twin still reported NAND (its own mark), the positive twin still
    IMPL — so the changed half of the heuristic had no discriminating test at
    all. A marker on BOTH sides is AGREEMENT (two negations agree), which the
    code's own comment says and no row built.
    """
    subject = _uniq("the nightly compaction")
    sdk.create_entity(
        "point", f"{subject} never loses the journal tail.",
        pointKind="statement")
    claim = sdk.create_entity(
        "point", f"{subject} does not lose the journal tail.",
        pointKind="statement")
    stored = claim["connections"]["stored"]

    assert stored["contradicts"] == [], (
        "both claims are marked negative, so they AGREE on the negation — a "
        "contradiction here is the `or` heuristic the change exists to remove")
    assert [row["relation"] for row in stored["supports"]], (
        "the agreeing twin is still a stored-graph connection (IMPL)")


def test_ingest_nudges_are_not_keyed_on_the_word_related(sdk):
    """The #11796 pin, verbatim from that issue.

    The placeholder scored every written point against the literal string
    "related", so an `ingest` returned noise keyed on one English word and cost
    one 400-row scan PER written point. An ingest of a point whose content does
    not contain "related" must return no nudges from that word.
    """
    sdk.create_entity("point", "A claim that mentions related work somewhere.",
                      pointKind="statement")
    out = sdk.write_knowledge_batch({
        "points": [{"content": _uniq("Quarterly revenue grew in Lisbon.")}],
    })
    assert out["nudges"] == [], (
        "a written point that shares no term with the stored graph must produce "
        "no nudges; non-empty here means the scan is still keyed on a constant")


def test_batch_reports_its_own_unwired_pieces(sdk):
    """S5 Job 1: an item no connection names is the batch's own gap."""
    tag = uuid.uuid4().hex[:8]
    out = sdk.write_knowledge_batch({
        "points": [
            {"content": f"Batch claim one {tag}", "ref": "p1"},
            {"content": f"Batch claim two {tag}", "ref": "p2"},
            {"content": f"Orphan claim {tag}", "ref": "p3"},
        ],
        "connections": [{"from": "p1", "to": "p2", "operator": "IMPL",
                         "reify": True}],
    })
    batch = out["connections"]["batch"]
    assert batch["checked"] is True
    assert set(batch["wired"]) == {"p1", "p2"}
    assert batch["unwired"] == ["p3"]


# ── transfer 3 — S6 provenance, the easy default ─────────────────────────


def test_inline_source_wires_a_references_edge_on_an_entity(sdk):
    url = f"https://example.com/doc-{uuid.uuid4().hex[:8]}"
    out = sdk.create_entity("object", _uniq("Widget"), objectKind="dev:api",
                            source={"url": url, "quote": "the widget is old"})

    assert out["provenance"]["linked"]["url"] == url
    assert out["provenance"]["linked"]["edge"] == "references"
    assert _edges(sdk, out["node"]["id"], out["node"]["id"]) == []  # no self loop
    wired = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u})-[r]->(o {id:$i}) RETURN type(r)",
        params={"u": url, "i": out["node"]["id"]}).result_set
    assert wired == [["references"]]


def test_inline_source_on_a_point_wires_the_span(sdk):
    url = f"https://example.com/doc-{uuid.uuid4().hex[:8]}"
    out = sdk.create_entity(
        "point", _uniq("The queue drains at dusk."), pointKind="statement",
        source={"url": url, "quote": "drains at dusk",
                "span_start": 4, "span_end": 18})
    node = out["node"]
    assert node.get("quote") == "drains at dusk"
    assert node.get("span_start") == 4
    assert node.get("span_end") == 18
    wired = sdk._get_proj().g.query(
        "MATCH (p:Point {id:$i})-[:extractedFrom]->(s) RETURN s.url",
        params={"i": node["id"]}).result_set
    assert wired == [[url]]


def test_an_unsourced_entity_write_returns_a_structured_gap(sdk):
    """The gap is STRUCTURED, and it exists for entities — not just documents.

    MEASURED before this change: `create_entity("object", …)` returned no
    `advisories` at all, because `no_source`'s advice was inert on an entity.
    The advisory is now correct because the door can PERFORM the fix.
    """
    out = sdk.create_entity("object", _uniq("Gadget"), objectKind="dev:api")
    codes = [a["code"] for a in out.get("advisories") or []]
    assert "no_source" in codes
    gap = next(a for a in out["advisories"] if a["code"] == "no_source")
    # Machine-readable repair, not prose to parse.
    assert gap["remedy"]["kind"] == "inline_source"
    assert "url" in gap["remedy"]["shape"]
    assert gap["entity_type"] == "object"


def test_an_unaddressable_source_is_recorded_not_refused(sdk):
    """I2: a failure holds the item or records the loss — never a silent drop.

    ⛔ THE POINT/DIARY ARMS TOO (#15163 review P2-4): those arms RETURN EARLY
    out of `create_entity`, and `_absorbed_point_result` built a fixed dict with
    no `provenance_gaps`, so `create_entity("point", …, source={"quote": …})`
    dropped the supplied source in silence — the one failure policy I2 forbids,
    on the type S6 is mostly about.
    """
    for type_, kwargs in (
            ("object", {"objectKind": "dev:api"}),
            ("point", {"pointKind": "statement"}),
            ("diary", {"authoredBy": "core:agent"})):
        out = sdk.create_entity(type_, _uniq("Thing"),
                                source={"quote": "a span with no url"}, **kwargs)
        assert out["node"]["id"], "the write must still land"
        assert out["provenance_gaps"][0]["code"] == "source_unaddressable", (
            f"type={type_!r} dropped the unaddressable source instead of "
            "recording the loss (I2)")
        assert out["provenance_gaps"][0]["remedy"]["shape"]["url"] == "<url>"
        assert "provenance" not in out, (
            "nothing was wired, so a `provenance` block would claim a link")


def test_a_point_with_both_refs_reports_the_one_it_wrote(sdk):
    """The receipt describes the WRITE, not the argument (#15163 review P2-3).

    `extractedFrom` is wired by the point door and the inline envelope is
    translated into that SAME slot only when the caller declared no ref of its
    own — so with both supplied the envelope's url was never attached, while the
    receipt claimed `edge: extractedFrom` for it. A false statement about what
    the graph holds, on the door whose whole value is that its receipts can be
    trusted.
    """
    declared = f"session:{uuid.uuid4().hex[:8]}"
    envelope = f"https://example.com/doc-{uuid.uuid4().hex[:8]}"
    out = sdk.create_entity(
        "point", _uniq("The queue drains at dawn."), pointKind="statement",
        extractedFrom=declared,
        source={"url": envelope, "quote": "drains at dawn"})
    node = out["node"]

    assert out["provenance"]["linked"] is None, (
        "the envelope's url was NOT attached to this node, so the receipt must "
        "not say it was")
    gap = out["provenance"]["gap"]
    assert gap["code"] == "source_superseded_by_extractedFrom"
    assert declared in gap["message"] and envelope in gap["message"], (
        "the gap must name both refs, so the caller can see which one won")
    # …and the graph really does hold only the declared ref.
    wired = sdk._get_proj().g.query(
        "MATCH (p:Point {id:$i})-[:extractedFrom]->(s) RETURN s.url",
        params={"i": node["id"]}).result_set
    assert wired == [[declared]]
    assert node.get("quote") is None, (
        "the envelope's span is not stored either when the translation is skipped")


# ── transfer 4 — §9 pack business logic, on the link door ────────────────


def test_the_pack_declared_verb_is_writable(sdk):
    """`dev:epic -> dev:issue` is declared for `decomposesInto`, and was refused.

    MEASURED on the issue's head: the pack's own verb was refused by the
    plain-edge writer, with advice to call `create_operator` /
    `create_direct_edge` — both RETIRED from the approved surface, so the
    refusal's third part named an action the caller could not perform.
    """
    epic = sdk.create_entity("object", _uniq("Epic"), objectKind="dev:epic")
    issue = sdk.create_entity("object", _uniq("Issue"), objectKind="dev:issue")
    out = sdk.link_entities("decomposesInto",
                            epic["node"]["id"], issue["node"]["id"])

    assert out["relation_write"]["predicate"] == "decomposesInto"
    assert out["relation_write"]["mechanism"] == "coherence"
    assert out["relation_write"]["path"] == "create_operator"
    op_rows = sdk._get_proj().g.query(
        "MATCH (a {id:$a})-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[:IMPL {idx: 1}]->(b {id:$b}) "
        "RETURN op.op_type, op.label, op.direction",
        params={"a": epic["node"]["id"], "b": issue["node"]["id"]},
    ).result_set
    assert op_rows == [["coherence", "decomposesInto", "<-"]], op_rows


def test_omitting_the_relation_infers_the_one_declared_verb(sdk):
    epic = sdk.create_entity("object", _uniq("Epic"), objectKind="dev:epic")
    issue = sdk.create_entity("object", _uniq("Issue"), objectKind="dev:issue")
    out = sdk.link_entities("", epic["node"]["id"], issue["node"]["id"])

    assert out["relation_inferred"]["relation"] == "decomposesInto"
    assert out["relation_inferred"]["from_kind"] == "dev:epic"
    assert out["relation_write"]["predicate"] == "decomposesInto"


def test_an_undeclared_pair_names_the_verbs_that_are_declared(sdk):
    """Rule 2's third part: a refusal that names a correction, not a shrug."""
    with pytest.raises(ValueError) as exc:
        sdk.link_entities("", "no-such-node-1", "no-such-node-2")
    message = str(exc.value)
    assert "refused" in message
    assert "relation=" in message, "the repair must be stated"


def test_an_ambiguous_pair_names_BOTH_candidate_verbs(sdk):
    """The candidate-list arm, which no row drove (#15163 review P3-6).

    The row above is named for this branch but drives the UNRESOLVED-IDS path, so
    the branch that lists two declared verbs — the one place the door must not
    pick a meaning for the caller — was covered by nothing. `venture:asset ->
    venture:program` declares exactly two (`producedBy`, `protects`), read from
    the shipped packs rather than a fixture.
    """
    asset = sdk.create_entity("object", _uniq("Fund"),
                              objectKind="venture:asset")
    program = sdk.create_entity("object", _uniq("Program"),
                                objectKind="venture:program")
    with pytest.raises(ValueError) as exc:
        sdk.link_entities("", asset["node"]["id"], program["node"]["id"])
    message = str(exc.value)

    assert "2 relations" in message, "the refusal must say how many it found"
    assert "producedBy" in message and "protects" in message, (
        "Rule 2: a refusal between two declared verbs must name both, or the "
        "caller cannot perform the third part")
    assert "relation=" in message


def test_a_missing_id_is_refused_for_the_ID_not_the_relation(sdk):
    """The id guard runs BEFORE the inference (#15163 review P3-6).

    Inference answers "which verb does THIS pair declare", and a blank id is not
    a pair — `_endpoint_kind_map` answers `(None, None)` for it — so inferring
    first refused with the no-declared-relation message and sent the caller to
    change `relation`, which cannot fix a missing id. They only reached
    `from_id and to_id are required` on the SECOND round trip (AX Rule 2's
    admission test, asked of the advice).
    """
    with pytest.raises(ValueError) as exc:
        sdk.link_entities("", "", "")
    message = str(exc.value)

    assert "from_id and to_id are required" in message
    assert "relation=" not in message, (
        "the refusal must not send the caller to change the relation when the "
        "ids are what is missing")


def test_a_document_reports_the_edge_it_actually_wired(sdk):
    """The document arm's provenance shape, untested before (#15163 P3-7).

    The self-provenance branch that stood in `_wire_inline_source` could never
    fire (the document arm mints its own url-key, so no create call can name
    it), and it read as covered behaviour while the ONE reachable shape was
    unpinned. Asserted against the GRAPH rather than the receipt alone — a
    receipt nobody verifies is how the false-link class survives.
    """
    envelope = f"https://example.com/doc-{uuid.uuid4().hex[:8]}"
    out = sdk.create_entity("document", _uniq("Linked"),
                            documentKind="dev:spec",
                            source={"url": envelope})
    assert out["provenance"]["linked"]["edge"] == "references"
    assert out["provenance"]["linked"]["url"] == envelope
    wired = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u})-[:references]->(e) WHERE e.id = $i "
        "RETURN count(*)",
        params={"u": envelope, "i": out["node"]["id"]}).result_set
    assert wired == [[1]], (
        "the receipt claims a `references` link, so the graph must hold it")
    # A document created WITHOUT an inline source gets the `no_source` advisory
    # instead of a receipt — the two shapes are distinguishable.
    bare = sdk.create_entity("document", _uniq("Bare"),
                             documentKind="dev:spec")
    assert "provenance" not in bare
    assert "no_source" in [a["code"] for a in bare.get("advisories") or []]


def test_the_identity_basis_does_not_claim_a_fresh_node_on_adopt(sdk):
    """`identity.basis` names the FLAG, not a conclusion (#15163 review P3-8).

    `created=True` covers the #3590 ADOPT path — one live id-less legacy holder
    gets the minted id, so a live node DID carry the name — and the basis said
    "no live Subject carried this name (an id was minted)" anyway. The two
    shapes are not separable from the flag (`resolve_or_mint` returns
    `(id, created)`), so the honest reply names the flag and both shapes rather
    than asserting the one it cannot see.
    """
    out = sdk.create_entity("subject", _uniq("Grace Hopper"),
                            subjectKind="core:naturalPerson")
    basis = out["identity"]["basis"]
    assert "no live Subject carried this name" not in basis, (
        "that claim is false on the ADOPT path, which `created=True` also covers")
    assert "ADOPT" in basis and "created=True" in basis, (
        "the basis must name the flag and the shape it cannot separate")


def test_a_declared_structural_verb_still_takes_the_plain_edge(sdk):
    """The new arm must not hijack a verb the plain-edge writer already writes."""
    theme = sdk.create_entity("object", _uniq("Theme"), objectKind="dev:theme")
    epic = sdk.create_entity("object", _uniq("Epic"), objectKind="dev:epic")
    out = sdk.link_entities("hasPart",
                            theme["node"]["id"], epic["node"]["id"])
    assert "relation_write" not in out, (
        "hasPart is a structural predicate the plain-edge writer has always "
        "written; routing it through the pack arm would be a second spelling")
    assert out["edge"]["relation"] == "hasPart"


# ── transfer 5 — the refusal audit's mechanical half ─────────────────────


def test_a_missing_required_kind_names_the_vocabulary(sdk):
    """Rule 2's third part: "requires eventKind" left the caller to guess which.

    The audit found both kind refusals with NO third part. They are kept (the
    value is genuinely required) and now name the axis and the declared words.
    """
    for type_, argument, match in (
            ("event", "eventKind", "eventKind="),
            ("document", "documentKind", "documentKind=")):
        with pytest.raises(ValueError) as exc:
            sdk.create_entity(type_, _uniq("Missing kind"))
        message = str(exc.value)
        assert argument in message
        assert match in message, "the refusal must name the argument to pass"
        # …and a word from the declared vocabulary, so the caller can act.
        assert "one of:" in message and ", " in message.split("one of:")[1]


def test_a_pack_verb_never_reaches_the_retired_writer_advice(sdk):
    """The refusal's third part must be PERFORMABLE (#12901 retired both writers).

    An undeclared verb still refuses; what it says must be a call the caller can
    make on the approved surface.
    """
    epic = sdk.create_entity("object", _uniq("Epic"), objectKind="dev:epic")
    issue = sdk.create_entity("object", _uniq("Issue"), objectKind="dev:issue")
    with pytest.raises(ValueError) as exc:
        sdk.link_entities("frobnicates", epic["node"]["id"], issue["node"]["id"])
    message = str(exc.value)
    assert "link_entities" in message
    assert "create_operator" not in message
    assert "create_direct_edge" not in message
