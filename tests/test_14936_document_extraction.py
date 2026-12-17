"""#14936 — typed bucket routing in S2 + piece-by-piece ``extract_mode="document"``.

THE OWNER RULING THIS PINS (Decision 2 on #14936, 2026-12-12)
-------------------------------------------------------------
Ship BOTH halves:

(a) **generic typed bucket routing** in ``S2_TMPL`` — Objects/Subjects route to
    ``entities[]``, Events to ``events[]``, and ``points[]`` (``statement``) is
    reserved for rationales / evidence, relations and operators preserved. It is
    GENERIC: no S1/S3 example is in the prompt, and the block has to reach the
    core-only render too (that is the render the classify-later pipeline uses).
(b) **length-bounded piece-by-piece ``extract_mode="document"``** — a prose
    document is cut at structural boundaries, every piece is mapped directly by
    S2 (no S1 narrative, so the durable rules the document states are never
    compressed through a summary first), and the pieces' emit lists are merged
    with nothing discarded.

WHAT IS ASSERTED, AT THE COARSEST GRAIN
---------------------------------------
1. Both S2 renders route items to declared buckets and reserve ``points[]``;
   the core-only render still carries its pack-domain ("unclassified") rule and
   still drops chain reasoning.
2. ``_split_document_pieces`` loses nothing, keeps every piece inside the bound,
   and keeps a heading with the section it titles.
3. The document pipeline: S1 never runs, S2 runs ONCE PER PIECE, and the merge
   carries every bucket — including ``relations`` and ``operators`` — with a
   repeated entity folded onto one row that keeps its richest ``note`` and whose
   references agree with the kept spelling. S4 is skipped, the mode and piece
   count are recorded, and the payload passes Layer-1.
4. ``"session"`` is unchanged (S1 → S2, no pieces), the argument validation
   fires, and the SDK forwards the document front.

The tests run the REAL pipeline over a mocked model: no DB, no network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2  # noqa: E402, RUF100


#: A model adapter with the ``complete(system=, user=)`` interface — ``responses``
#: is a ``(system, user) -> str`` callable so one test can answer per PROMPT.
class MockModel:
    def __init__(self, responses):
        self._responses = responses
        self.calls: list[tuple[str, str]] = []
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        self.calls.append((system, user))
        return self._responses(system, user)

    def stage_calls(self, marker: str) -> list[tuple[str, str]]:
        return [c for c in self.calls if marker in c[0]]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    """No graph (S3 degrades), no ambient pipeline switches, no LLM."""
    for key in ("TORTOISE_DB_URI", "TORTOISE_API_URL", "TORTOISE_CLASSIFY_LATER",
                "TORTOISE_S2_DECISION_SEAM", "TORTOISE_REFERENTIALITY",
                "TORTOISE_EXTRACTOR_PROMPT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")


# ── the document fixture: three headed sections, each its own piece at 500 ──

DOCUMENT = """# Coordination layer

## PART-ONE

The coordinator never spawns an agent; it posts a Slack message to the shared
channel. Acme Corp owns the routing rule. Every dispatch is a message on the
shared channel, and that channel is the only coordination surface the fleet has.

## PART-TWO

Acme Corp owns the routing rule and it is the single authority for every dispatch
decision in the fleet. The rule was adopted after a measured incident in which two
dispatchers claimed the same unit of work at the same moment, and both started it.

## PART-THREE

The dispatch latency target is two seconds from post to claim, and the team
measures it every single week without exception. The target is a goal rather than
a promise, and a miss is a finding rather than a failure, so nobody is punished
for reporting one.
"""

#: The three pieces' S2 output. ⛔ Deliberately ACROSS pieces, so a merge that
#: dropped a section or kept only one piece's rows cannot pass:
#:   * ``Acme Corp`` is named in pieces 1 and 2 — under two spellings — with a
#:     shorter note first, so the fold must keep the LONGER note and every
#:     reference must follow the kept spelling (piece 2's event names the
#:     lowercase one);
#:   * the operator in piece 3 wires piece 3's point to piece 2's event, so an
#:     operator survives only if both pieces' rows did;
#:   * the relation in piece 1 names two entities that piece 1 emits.
_PIECE_ONE = {
    "entities": [
        {"name": "Acme Corp", "kind": "core:organization",
         "lifecycle": "created", "note": "owns the routing rule"},
        {"name": "the coordinator", "kind": "core:role",
         "lifecycle": "created", "note": "posts to the channel"},
    ],
    "events": [],
    "points": [{
        "content": "the coordinator posts a Slack message rather than spawning an agent",
        "pointKind": "statement", "about_entities": ["the coordinator"],
        "quote": "The coordinator never spawns an agent; it posts a Slack message"}],
    "relations": [{"src": "Acme Corp", "predicate": "ownedBy",
                   "dst": "the coordinator"}],
    "operators": [], "chain_notes": [], "link_before_create": [],
}
_PIECE_TWO = {
    "entities": [
        {"name": "acme corp", "kind": "core:organization",
         "lifecycle": "unchanged",
         "note": "owns the routing rule and it is the single authority for "
                 "every dispatch decision in the fleet"},
    ],
    "events": [{"content": "the team chose a single routing authority",
                "eventKind": "core:decision", "about_entities": ["acme corp"]}],
    "points": [],
    "relations": [],
    "operators": [],
    "chain_notes": [{"note": "routing authority has one owner"}],
    "link_before_create": [{"searched_for": "Acme Corp", "found": False,
                            "note": "no prior routing authority"}],
}
_PIECE_THREE = {
    "entities": [{"name": "dispatch latency target", "kind": "core:goal",
                  "lifecycle": "created", "note": "two seconds post to claim"}],
    "events": [],
    "points": [{
        "content": "the dispatch latency target is two seconds",
        "pointKind": "statement", "about_entities": ["dispatch latency target"],
        "quote": "The dispatch latency target is two seconds"}],
    # a single relation as a MAPPING, not a list — the other shape a model emits
    "relations": {"src": "dispatch latency target", "predicate": "dependsOn",
                  "dst": "Acme Corp"},
    "operators": [{"src": "the dispatch latency target is two seconds",
                   "dst": "the team chose a single routing authority",
                   "op_type": "IMPL"}],
    "chain_notes": [], "link_before_create": [],
}


def _document_model():
    """Answers per PIECE by the marker only that piece carries."""
    def resp(system: str, user: str) -> str:
        if "GRAPH MAPPER" in system:
            for marker, body in (("PART-ONE", _PIECE_ONE),
                                 ("PART-TWO", _PIECE_TWO),
                                 ("PART-THREE", _PIECE_THREE)):
                if marker in user:
                    return json.dumps(body)
            raise AssertionError(f"S2 called with an unmapped piece: {user[-300:]}")
        if "STORY SUMMARIZER" in system:
            raise AssertionError("document mode called S1 (no narrative exists here)")
        if "GAP REVIEWER" in system:
            raise AssertionError("document mode called S4 (it audits the S1 narrative)")
        raise AssertionError(f"unexpected stage prompt: {system[:120]}")

    return MockModel(resp)


# ── 1. the prompt routes items to declared buckets ──────────────────────────

class TestTypedBucketRouting:
    def test_both_renders_route_to_declared_buckets(self):
        """The routing block is in the VERBOSE and the CORE-ONLY render — the
        flag-on pipeline renders the latter, so a block added only to the base
        template would miss the render the classify-later lane actually uses."""
        verbose = v2.render_s2_prompt(core_only=False)
        core = v2.render_s2_prompt(core_only=True)
        for name, prompt in (("verbose", verbose), ("core-only", core)):
            assert "TYPED BUCKET ROUTING" in prompt, name
            # one line per declared bucket, each naming its own section
            assert "`entities[]` (Objects & Subjects)" in prompt, name
            assert "`events[]` (Events)" in prompt, name
            assert "`points[]` (`statement`)" in prompt, name
            # the reserved-for-rationale rule, which is the half that stops
            # `points[]` swallowing rules/targets/risks that HAVE a kind
            assert "Reserve `points[]` ONLY for rationales" in prompt, name
            # the entity field that carries the substantive rule
            assert "in `note`" in prompt, name
            # connectivity in BOTH channels, which is what keeps relations and
            # operators alive rather than trading one for the other
            assert "relations[]" in prompt and "operators[]" in prompt, name
            # the reservation must NOT read as absolute: the template's own
            # TIER-A / supersession / asserted-claim rules REQUIRE statement
            # Points, and a block that contradicts them silently deletes beliefs
            assert "Points BY\n  CONTRACT" in prompt or "BY\n  CONTRACT" in prompt, name
            assert "TIER-A user-personal-state value" in prompt, name
            # the block sits ABOVE the vocabulary it routes into
            assert (prompt.index("TYPED BUCKET ROUTING")
                    < prompt.index("\nMASTER LIST")), name

    def test_core_only_still_injects_the_pack_domain_rule_and_drops_chains(self):
        """The routing block must not disturb the core-only contract: pack-domain
        content still routes to ``unclassified`` and chain reasoning is still
        deterministic (the classifier/enforcer own those)."""
        core = v2.render_s2_prompt(core_only=True)
        verbose = v2.render_s2_prompt(core_only=False)
        assert "PACK-DOMAIN CONTENT" in core
        assert "unclassified" in core
        # ⛔ The routing block must not point the core-only render at a section
        # that render DELETES: naming `PACK KINDS` there sends the model after
        # vocabulary that is not in its prompt.
        assert "PACK KINDS" not in core
        verbose_preamble = verbose.split("\nMASTER LIST", 1)[0]
        core_preamble = core.split("\nMASTER LIST", 1)[0]
        core_doc_preamble = v2.render_s2_prompt(
            core_only=True, extract_mode="document",
        ).split("\nMASTER LIST", 1)[0]
        assert "declared pack kind" not in " ".join(core_preamble.split())
        assert "declared pack kind" not in " ".join(core_doc_preamble.split())
        assert "pack kind" not in " ".join(
            core_preamble.split("TYPED BUCKET ROUTING", 1)[1].split()
        ).lower()
        for pack_ns in ("product-strategy:", "venture:", "portfolio:"):
            assert pack_ns not in core_preamble, pack_ns
            assert pack_ns not in core_doc_preamble, pack_ns
            assert pack_ns not in verbose_preamble, pack_ns
        assert "core:document" not in core
        assert "core:document" not in core_doc_preamble
        assert "core:document" not in verbose
        assert "core:agreement" in core and "core:rule" in core
        assert "core:agreement" in verbose and "core:rule" in verbose
        assert "PACK KINDS" in verbose
        assert "CHAIN ENFORCEMENT IS DETERMINISTIC" in core
        assert "CHAIN ENFORCEMENT IS DETERMINISTIC" not in verbose
        assert "- CHAINS — mapping must respect the chain positions" in verbose

    def test_the_routing_block_names_no_document(self):
        """GENERIC, never an example: no S1/S3 document is named in the block —
        a prompt tuned on one corpus is a prompt that only works on it."""
        block = (v2.S2_TMPL.split("TYPED BUCKET ROUTING", 1)[1]
                 .split("\nMASTER LIST\n", 1)[0])
        assert len(block) > 500
        for leaked in ("agent-coordination", "state-lifecycle", "S1", "S3",
                       "okr", "solar", "cleaning"):
            assert leaked not in block, leaked


# ── 2. the splitter loses nothing ───────────────────────────────────────────

class TestDocumentPieces:
    def test_every_character_survives_and_every_piece_is_bounded(self):
        big = "# Head\n\n" + ("a paragraph of rules. " * 120) + "\n\n## Tail\n\n" \
              + ("x" * 4000)
        pieces = v2._split_document_pieces(big, max_chars=800)
        assert len(pieces) > 3
        assert "".join(pieces) == big, "zero discard: piece order, no rewrite"
        assert all(len(p) <= 800 for p in pieces), [len(p) for p in pieces]

    def test_a_heading_travels_with_the_section_it_titles(self):
        pieces = v2._split_document_pieces(DOCUMENT, max_chars=500)
        assert len(pieces) == 3, [p[:20] for p in pieces]
        assert pieces[0].startswith("# Coordination layer")
        assert pieces[1].startswith("## PART-TWO")
        assert pieces[2].startswith("## PART-THREE")
        assert "".join(pieces) == DOCUMENT

    def test_nothing_to_map_is_an_empty_list(self):
        assert v2._split_document_pieces("") == []
        assert v2._split_document_pieces("  \n\n\t ") == []

    def test_crlf_document_cuts_at_headings_and_paragraphs_losslessly(self):
        crlf_doc = DOCUMENT.replace("\n", "\r\n")
        pieces = v2._split_document_pieces(crlf_doc, max_chars=500)
        assert len(pieces) == 3, [p[:25] for p in pieces]
        assert pieces[0].startswith("# Coordination layer")
        assert pieces[1].startswith("## PART-TWO")
        assert pieces[2].startswith("## PART-THREE")
        assert "".join(pieces) == crlf_doc


# ── 3. the document pipeline ────────────────────────────────────────────────

class TestDocumentMode:
    """End-to-end over the real pipeline with a mocked model."""

    def _run(self, doc: str = DOCUMENT, **kwargs):
        model = _document_model()
        kwargs.setdefault("piece_chars", 500)
        out = v2.extract_session_v2(
            model, [{"role": "user", "content": doc}],
            extract_mode="document", session_id="doc-14936", **kwargs)
        return model, out

    def test_s1_never_runs_and_s2_runs_once_per_piece(self):
        model, out = self._run()
        assert model.stage_calls("STORY SUMMARIZER") == []
        pieces = out["stats"]["document_pieces"]
        assert pieces == 3
        assert len(model.stage_calls("GRAPH MAPPER")) == pieces
        assert out["stats"]["extract_mode"] == "document"
        assert out["stats"]["document_pieces_failed"] == 0
        # the chunk counters describe no cut, because no chunk was cut
        assert out["stats"]["chunks"] == 0 and out["stats"]["failed_chunks"] == 0
        assert out["stats"]["renarrate"] == {"fired": False,
                                             "skipped_reason": "document_mode"}
        assert out["errors"] == []

    def test_s4_is_skipped_and_every_bucket_is_merged(self):
        model, out = self._run()
        assert model.stage_calls("GAP REVIEWER") == []
        embed = out["embed_list"]
        # pieces 1+3 entities, the repeated one folded to ONE row
        names = [e["name"] for e in embed["entities"]]
        assert names == ["Acme Corp", "the coordinator", "dispatch latency target"]
        # every piece's points and events are present
        assert len(embed["points"]) == 2
        assert [e["content"] for e in embed["events"]] == [
            "the team chose a single routing authority"]
        # BOTH connectivity channels survived the merge — the reported defect
        # class is a merge that names its sections and silently omits others
        assert [r["predicate"] for r in embed["relations"]] == [
            "ownedBy", "dependsOn"]
        assert [o["op_type"] for o in embed["operators"]] == ["IMPL"]
        assert embed["chain_notes"] == [{"note": "routing authority has one owner"}]
        assert len(embed["link_before_create"]) == 1

    def test_the_fold_keeps_the_richest_note_and_its_references_agree(self):
        _model, out = self._run()
        acme = next(e for e in out["embed_list"]["entities"]
                    if e["name"] == "Acme Corp")
        assert acme["note"] == (
            "owns the routing rule and it is the single authority for every "
            "dispatch decision in the fleet"), "the LONGER note must win the fold"
        # `unchanged` from the duplicate must never downgrade the `created` fact
        assert acme["lifecycle"] == "created"
        # the event's reference was folded onto the emitted spelling — otherwise
        # Layer-1 refuses the payload (`about_entities ⊆ entities`) and the whole
        # document capture is lost to a spelling difference
        assert out["embed_list"]["events"][0]["about_entities"] == ["Acme Corp"]

    def test_a_name_with_two_declared_kinds_stays_two_entities(self):
        """The write path's identity is ``(name, kind)`` — folding on the name
        alone would destroy a distinct Object and re-point its references.
        When the second declared kind is normalized onto the first spelling,
        its references in points and relations must also fold to that spelling."""
        # Test WITHOUT a third no-kind row first so the different-kind branch
        # itself must populate `aliases[key] = canonical`.
        diff_only = v2._merge_piece_embeds([
            {"entities": [
                {"name": "the routing rule", "kind": "core:rule",
                 "note": "a rule"},
            ]},
            {"entities": [
                {"name": "THE ROUTING RULE", "kind": "core:target",
                 "note": "a target"},
            ],
             "points": [
                 {"content": "rule applies to the target",
                  "about_entities": ["THE ROUTING RULE"],
                  "slots": {"object": [{"name": "THE ROUTING RULE", "kind": "core:target"}]}},
             ],
             "relations": [
                 {"src": "THE ROUTING RULE", "predicate": "dependsOn",
                  "dst": "the routing rule"},
             ]},
        ])
        assert sorted((e["kind"], e["note"]) for e in diff_only["entities"]) == [
            ("core:rule", "a rule"),
            ("core:target", "a target"),
        ]
        assert {e["name"] for e in diff_only["entities"]} == {"the routing rule"}
        assert diff_only["points"][0]["about_entities"] == ["the routing rule"]
        assert diff_only["points"][0]["slots"]["object"][0]["name"] == "the routing rule"
        assert diff_only["relations"][0]["src"] == "the routing rule"

        # Same name, NO kind folds onto the existing entity.
        merged = v2._merge_piece_embeds([
            {"entities": [
                {"name": "the routing rule", "kind": "core:rule",
                 "note": "a rule"},
                {"name": "THE ROUTING RULE", "kind": "core:target",
                 "note": "a target"},
                {"name": "the routing rule", "note": "a rule, restated longer"},
            ]},
        ])
        assert sorted((e["kind"], e["note"]) for e in merged["entities"]) == [
            ("core:rule", "a rule, restated longer"),
            ("core:target", "a target"),
        ]

    def test_all_empty_piece_dicts_collapse_to_empty_dict(self):
        assert v2._merge_piece_embeds([{}, {}]) == {}

    def test_conflicting_created_and_superseded_folds_never_invert_supersedes(self):
        """When one piece emits ``created`` and another emits ``superseded`` with
        ``supersedes`` (#2164), fold order must not keep ``created`` while adopting
        ``supersedes`` (which would invert old/new in ``execute_embed``)."""
        forward = v2._merge_piece_embeds([
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "created"}]},
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "superseded", "supersedes": "Modern Auth"}]},
        ])
        reverse = v2._merge_piece_embeds([
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "superseded", "supersedes": "Modern Auth"}]},
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "created"}]},
        ])
        three_piece = v2._merge_piece_embeds([
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "created"}]},
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "superseded", "supersedes": "Modern Auth"}]},
            {"entities": [{"name": "Legacy Auth", "kind": "core:rule",
                           "lifecycle": "superseded", "supersedes": "Third Auth"}]},
        ])
        for merged in (forward, reverse, three_piece):
            assert len(merged["entities"]) == 1
            entity = merged["entities"][0]
            assert entity["lifecycle"] == "superseded"
            assert "supersedes" not in entity
            out = v2.execute_embed(
                {
                    "entities": merged["entities"],
                    "events": [], "points": [], "operators": [],
                    "relations": [], "chain_notes": [], "link_before_create": [],
                },
                {"entities": []},
                session_id="doc-supersedes-fold",
            )
            assert out["payload"]["supersessions"] == []

    def test_a_garbage_relation_reaches_the_stage_that_COUNTS_it(self):
        """Non-dict list items in ALL buckets (plus present-but-mistyped scalar
        ``relations`` values like ``""`` / ``0``) ride through to S5 so
        ``execute_embed`` / ``_assemble_relations`` warn and census them rather
        than silently discarding malformed piece entries."""
        merged = v2._merge_piece_embeds([
            {"entities": ["not an entity"]},
            {"relations": ["not a relation", {"src": "a", "dst": "b",
                                             "predicate": "owns"}]},
            {"relations": {"src": "c", "predicate": "serves", "dst": "d"}},
            {"relations": ""},
            {"relations": 0},
            {"relations": None},
            {"points": ["garbage", {"content": "a real claim"}]},
        ])
        assert merged["entities"] == ["not an entity"]
        assert merged["relations"][0] == "not a relation"
        assert "" in merged["relations"]
        assert 0 in merged["relations"]
        assert None not in merged["relations"]
        assert len(merged["relations"]) == 5
        assert merged["points"] == ["garbage", {"content": "a real claim"}]

        # Verify S5 (`execute_embed`) warns on malformed entity/point/relation
        # oddities and counts dropped relations rather than hiding them.
        s5 = v2.execute_embed(merged, {}, session_id="doc-oddities")
        assert any("non-dict entity entry" in w for w in s5["warnings"])
        assert any("non-dict point entry" in w for w in s5["warnings"])
        assert any("non-dict relation entry" in w for w in s5["warnings"])
        assert [p["content"] for p in s5["payload"]["points"]] == ["a real claim"]
        _kept, dropped = v2._assemble_relations(merged, [], [])
        assert dropped >= 3

    def test_a_failed_piece_is_recorded_and_the_rest_is_still_mapped(self):
        """A per-piece S2 failure is non-fatal, numbered, and censused — the
        document is not abandoned because one piece could not be mapped."""
        def resp(system, user):
            if "GRAPH MAPPER" not in system:
                raise AssertionError(f"unexpected stage prompt: {system[:80]}")
            if "PART-TWO" in user:
                raise RuntimeError("injected piece failure")
            for marker, body in (("PART-ONE", _PIECE_ONE),
                                 ("PART-THREE", _PIECE_THREE)):
                if marker in user:
                    return json.dumps(body)
            raise AssertionError(f"unmapped piece: {user[-200:]}")

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": DOCUMENT}],
            extract_mode="document", piece_chars=500, session_id="doc-fail")
        assert out["stats"]["document_pieces"] == 3
        assert out["stats"]["document_pieces_failed"] == 1
        assert any("S2 piece 2/3 failed" in e for e in out["errors"]), out["errors"]
        assert out["error_census"], "a failed piece must be censused"
        # the other two pieces still mapped and still reached the payload
        assert {p["content"] for p in out["payload"]["points"]} >= {
            "the coordinator posts a Slack message rather than spawning an agent",
            "the dispatch latency target is two seconds"}

    def test_a_wholly_failed_document_says_so(self):
        """When every piece fails there is no embed list — and that verdict must
        fire, or a fully-failed capture reads as a clean one."""
        def resp(system, user):
            raise RuntimeError("provider down")

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": DOCUMENT}],
            extract_mode="document", piece_chars=500, session_id="doc-dead")
        assert out["stats"]["document_pieces_failed"] == 3
        assert any("no embed list produced" in e for e in out["errors"]), out["errors"]
        assert out["error_census"].get("empty_embed_list") == 1

    def test_a_partial_piece_failure_keeps_a_real_coverage_verdict(self):
        """A per-piece failure is this front's ``failed_chunk``, NOT a failed S2
        STAGE (#14936 review at ``35da4c5b``, P3).

        The arm records ``coverage_suspect: None`` only when **S2 raised** — the
        one state whose batch is indistinguishable from a genuinely empty one.
        Setting that flag for a single failed piece threw away a real
        measurement (9 of 10 pieces answered; the run still had a verdict) and
        reported the no-verdict shape instead. Asserted at the ARM, because that
        is where the value is decided; document mode never arms the re-narrate
        retry, so nothing downstream re-reads it today.
        """
        def resp(system, user):
            if "GRAPH MAPPER" not in system:
                raise AssertionError(f"unexpected stage prompt: {system[:80]}")
            if "PART-TWO" in user:
                raise RuntimeError("injected piece failure")
            for marker, body in (("PART-ONE", _PIECE_ONE),
                                 ("PART-THREE", _PIECE_THREE)):
                if marker in user:
                    return json.dumps(body)
            raise AssertionError(f"unmapped piece: {user[-200:]}")

        arm = v2._document_arm(
            MockModel(resp), [{"text": DOCUMENT, "turn": 0}],
            master=None, session_date=None, piece_chars=500,
            classify_later=False, vet_enabled=False, vet_arbiter=None,
            llm_stats=v2._empty_llm_stats(), recovery_stats={}, errors=[],
            error_census={})
        assert (arm["pieces"], arm["pieces_failed"]) == (3, 1)
        assert arm["s2_failed"] is False, (
            "one failed piece is not a failed S2 stage — 2 of 3 pieces answered")
        assert arm["metrics"]["s2_failed"] is False
        assert arm["metrics"]["coverage_suspect"] is False, (
            "the surviving pieces produced candidates, so the coverage verdict is "
            "a real measurement — not `None` (the S2-raised shape)")

    def test_a_refused_supersedes_ref_is_recorded_not_silently_dropped(self):
        """The fold's one REFUSAL must reach the run's warnings.

        #2164 forbids writing ``lifecycle='superseded'`` beside a ``supersedes``
        ref (that is the OLD side pointing at its successor — recording it would
        invert the pair), so the fold drops the ref. A rule that forbids writing
        a fact is not allowed to lose it silently: the drop is named, with the
        entity and the refused ref, on the run's own warnings channel.
        """
        def resp(system, user):
            if "GRAPH MAPPER" not in system:
                raise AssertionError(f"unexpected stage prompt: {system[:80]}")
            if "PART-ONE" in user:
                return json.dumps({"entities": [{
                    "name": "Acme Corp", "kind": "core:organization",
                    "lifecycle": "created",
                    "supersedes": "the routing rule"}]})
            if "PART-TWO" in user:
                return json.dumps({"entities": [{
                    "name": "Acme Corp", "kind": "core:organization",
                    "lifecycle": "superseded"}]})
            return json.dumps({})

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": DOCUMENT}],
            extract_mode="document", piece_chars=500, session_id="doc-fold-note")
        entity = next(e for e in out["embed_list"]["entities"]
                      if e["name"] == "Acme Corp")
        assert entity["lifecycle"] == "superseded"
        assert "supersedes" not in entity, (
            "the ref must not survive beside `superseded` — that pair inverts #2164")
        assert any("supersedes='the routing rule'" in w for w in out["warnings"]), (
            "the fold dropped an observed supersession with no record; warnings "
            f"were {out['warnings']}")
        assert out["payload"]["supersessions"] == []

    def test_the_payload_is_valid_and_carries_the_merged_edges(self):
        _model, out = self._run()
        payload = out["payload"]
        assert payload is not None, out["errors"]
        from tortoise.commit_schema import validate_payload_dict
        report, _model_out = validate_payload_dict(payload)
        assert report.ok, report.errors
        assert {e["name"] for e in payload["entities"]} == {
            "Acme Corp", "the coordinator", "dispatch latency target"}
        # the cross-piece operator and BOTH relations reached the write (the
        # mapping-shaped relation from piece 3 included)
        assert [op["op_type"] for op in payload["operators"]] == ["IMPL"]
        assert sorted(r["predicate"] for r in out.get("relations") or []) == [
            "dependsOn", "ownedBy"]


# ── 4. session mode is untouched, and the front is validated/forwarded ──────

class TestModeSelection:
    def test_session_mode_still_runs_s1_then_s2_and_cuts_no_pieces(self):
        story = "We shipped the ticket fix."
        s2_body = {
            "entities": [{"name": "the ticket fix", "kind": "core:plan",
                          "lifecycle": "created", "note": None}],
            "events": [], "points": [], "operators": [], "relations": [],
            "chain_notes": [], "link_before_create": [],
        }

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return story
            if "GRAPH MAPPER" in system:
                return json.dumps(s2_body)
            if "GAP REVIEWER" in system:
                return json.dumps({"entities": [], "events": [], "points": [],
                                   "operators": [], "chain_notes": [],
                                   "link_before_create": []})
            raise AssertionError(f"unexpected stage prompt: {system[:120]}")

        model = MockModel(resp)
        out = v2.extract_session_v2(model, [{"role": "user", "content": story}],
                                    session_id="sess-14936")
        assert len(model.stage_calls("STORY SUMMARIZER")) == 1
        assert len(model.stage_calls("GRAPH MAPPER")) == 1
        assert len(model.stage_calls("GAP REVIEWER")) == 1
        assert out["stats"]["extract_mode"] == "session"
        assert out["stats"]["document_pieces"] == 0
        assert out["stats"]["document_pieces_failed"] == 0
        assert out["stats"]["chunks"] == 1
        assert out["story_arc"] == story

    @pytest.mark.parametrize("kwargs", [
        {"extract_mode": "documents"},       # a typo is not a silent fallback
        {"extract_mode": "document", "piece_chars": 499},
    ])
    def test_the_front_is_validated_before_any_work(self, kwargs):
        model = _document_model()
        with pytest.raises(ValueError):
            v2.extract_session_v2(model, [{"role": "user", "content": DOCUMENT}],
                                  session_id="bad-14936", **kwargs)
        assert model.calls == [], "no stage may run for a rejected front"

    def test_the_sdk_forwards_the_document_front(self, monkeypatch, tmp_path):
        from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, TortoiseSDK

        seen: dict = {}

        def fake(model, conversation, **kwargs):
            # ⛔ `seen[...] =` and NOT `seen.update(...)`: `tools/sdk_privatise.py
            # --check` is a RATCHET on untyped `.update(`/`.query(`/`.delete(`
            # receivers, and a test-local dict named for what it records is
            # indistinguishable to that walk from a graph receiver.
            seen["conversation"] = conversation
            seen["kwargs"] = kwargs
            return {"payload": {"entities": [], "points": [], "events": [],
                                "operators": []},
                    "errors": [], "warnings": []}

        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        monkeypatch.setattr(v2, "extract_session_v2", fake)
        sdk = TortoiseSDK(str(tmp_path / "sdk14936.db"), namespace="test_14936")

        long_doc = "R" * 7200
        oversized_non_str_role = ["x" * 6000]
        sdk._extract_session_v2(
            [{"role": oversized_non_str_role, "content": long_doc}],
            "sess-sdk-14936-doc",
            "2026-12-12T00:00:00+00:00",
            extract_mode="document", piece_chars=2500)
        assert seen["kwargs"]["extract_mode"] == "document"
        assert seen["kwargs"]["piece_chars"] == 2500
        # Document mode must NOT clip content at the 5,000-char turn window,
        # while role coercion+capping (#5445/#5775) still caps role at 5,000.
        assert seen["conversation"][0]["content"] == long_doc
        assert _CAPTURE_TRUNCATION_SENTINEL not in seen["conversation"][0]["content"]
        assert isinstance(seen["conversation"][0]["role"], str)
        assert len(seen["conversation"][0]["role"]) == 5000

        # Session mode on the same >5,000-char turn keeps the #4897 cap.
        sdk._extract_session_v2(
            [{"role": "user", "content": long_doc}], "sess-sdk-14936-sess",
            "2026-12-12T00:00:00+00:00",
            extract_mode="session")
        assert len(seen["conversation"][0]["content"]) == 5000
        assert _CAPTURE_TRUNCATION_SENTINEL in seen["conversation"][0]["content"]

    def test_empty_document_conversation_records_skipped_renarrate_reason(self):
        doc_out = v2.extract_session_v2(
            _document_model(), [], extract_mode="document", session_id="empty-doc")
        assert doc_out["stats"]["renarrate"] == {
            "fired": False, "skipped_reason": "document_mode"}
        assert doc_out["stats"]["extract_mode"] == "document"

        sess_out = v2.extract_session_v2(
            _document_model(), [], extract_mode="session", session_id="empty-sess")
        assert sess_out["stats"]["renarrate"] == {"fired": False}
