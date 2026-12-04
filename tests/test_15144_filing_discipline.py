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


def test_contradiction_needs_the_marker_on_exactly_one_side(sdk):
    """The pre-#15144 heuristic fired if EITHER side was marked negative.

    So two claims that BOTH say "not" were reported as contradicting, and any
    claim containing "not" generated NAND noise against unrelated rows.
    """
    subject = _uniq("the retry storm")
    sdk.create_entity("point", f"{subject} does not cause deadline slips.",
                      pointKind="statement")
    sdk.create_entity("point", f"{subject} causes the outage in billing.",
                      pointKind="statement")
    claim = sdk.create_entity(
        "point", f"{subject} causes deadline slips in checkout.",
        pointKind="statement")
    stored = claim["connections"]["stored"]

    assert stored["contradicts"], "the negated twin IS a real tension"
    assert all(row["relation"] == "NAND" for row in stored["contradicts"])
    # …and the positive twin is a SUPPORT, not a contradiction.
    assert any(row["relation"] == "IMPL" for row in stored["supports"])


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
    """I2: a failure holds the item or records the loss — never a silent drop."""
    out = sdk.create_entity("object", _uniq("Thing"), objectKind="dev:api",
                            source={"quote": "a span with no url"})
    assert out["node"]["id"], "the write must still land"
    assert out["provenance_gaps"][0]["code"] == "source_unaddressable"
    assert out["provenance_gaps"][0]["remedy"]["shape"]["url"] == "<url>"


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
    assert out["relation_write"]["mechanism"] == "IMPL"
    assert _edges(sdk, epic["node"]["id"], issue["node"]["id"]) == [
        ["IMPL", "decomposesInto", "bidirectional"]]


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
