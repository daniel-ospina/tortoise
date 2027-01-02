"""Tests for the v2 5-stage extractor pipeline (issue #1350).

Covers the verification checklist surfaces: chunker+compiler (unit),
S2 map-to-embed (unit, mock), S3 graph search (graceful degradation +
integration with the real backend, skip-if-unavailable), S5 embed execution
(dependency order, link-before-create, supersession, minted kinds),
and the extract_session_v2 orchestrator (mock model, no LLM). Chain
enforcement scenarios live in tests/test_chain_enforcer.py (issue #1695,
Task 1 — the deterministic validate_and_rewire superset; this module keeps
validate_chains' warn-only backstop unit surface).
"""
from __future__ import annotations

import json
import os  # noqa: F401
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2  # noqa: E402, RUF100


class MockModel:
    """Deterministic adapter with the complete(system=, user=) interface.

    ``responses`` may be a list (consumed in order) or a callable
    (system, user) -> str.
    """

    def __init__(self, responses):
        self._responses = responses
        self._i = 0
        self.calls: list[tuple[str, str]] = []
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        self.calls.append((system, user))
        if callable(self._responses):
            return self._responses(system, user)
        if self._i >= len(self._responses):
            raise AssertionError("MockModel exhausted")
        resp = self._responses[self._i]
        self._i += 1
        return resp


#: #10997 — the search result a MINT is licensed by. `#2552`'s mint-before-wire
#: fabricates a `statement` Point out of a model ref, which is an identity
#: ASSERTION; §4.4's I1 licenses it only on a lookup that RESOLVED. A test that
#: exercises the mint must therefore pass a COMPLETE lookup — `{}` means "the
#: lookup did not run", and the pre-pass now HOLDS the edge instead (pinned in
#: `tests/test_10997_identity_hold.py`).
RESOLVED_SEARCH = {
    "mode": "real", "degraded": False, "reason": None,
    "entities": [], "points": [], "events": [], "queries_run": 5,
    "query_coverage": {"derived": {"object": 2, "event": 1, "point": 2},
                       "ran": {"object": 2, "event": 1, "point": 2},
                       "failed": {"object": 0, "event": 0, "point": 0}},
}

S2_FIXTURE = {
    "entities": [
        {"name": "single-flash pipeline", "kind": "core:plan", "lifecycle": "created",
         "supersedes": None, "note": None},
        {"name": "cleaning-pass tier", "kind": "core:plan", "lifecycle": "superseded",
         "supersedes": None, "note": None},
    ],
    "events": [
        {"content": "The owner paused the solar cleaning tier",
         "eventKind": "core:decision", "about_entities": ["cleaning-pass tier"]},
    ],
    "points": [
        {"content": "single-flash with granularity is the working path",
         "pointKind": "statement", "about_entities": ["single-flash pipeline"]},
    ],
    "operators": [
        {"src": "single-flash with granularity is the working path",
         "dst": "The owner paused the solar cleaning tier", "op_type": "IMPL"},
        {"src": "single-flash with granularity is the working path",
         "dst": "The owner paused the solar cleaning tier", "op_type": "MITIGATES",
         "target_edge": {"src": "single-flash with granularity is the working path",
                         "dst": "The owner paused the solar cleaning tier",
                         "op_type": "IMPL"},
         "strength": 0.3},
    ],
    "chain_notes": [],
    "link_before_create": [],
}


# ── Master list ────────────────────────────────────────────────────────────

class TestMasterList:
    def test_sections_present(self):
        m = v2.build_master_list()
        for sec in ("objects", "subjects", "points", "events", "pack_kinds",
                    "chains", "memory_granularity"):
            assert sec in m
        assert "core:organization" in m["subjects"]
        assert "statement" in m["points"]
        assert "core:decision" in m["events"]
        assert "productDelivery" in m["chains"]

    def test_chains_have_paths_and_notes(self):
        m = v2.build_master_list()
        for name, c in m["chains"].items():
            assert c["path"], f"chain {name} has an empty path"
            assert c["note"]
        # #15643: the terminal step is `component`, not `architecture` — the
        # latter is not a declared kind any more, and a chain that ends at a kind
        # no pack declares has no position, so its last hop is unenforceable.
        assert m["chains"]["productDelivery"]["path"][-1] == "component"

    def test_master_kind_forms(self):
        m = v2.build_master_list()
        forms = v2.master_kind_forms(m)
        assert "core:goal" in forms
        assert "goal" in forms
        assert "core:occurrence" in forms

    def test_memory_granularity_rides_through(self):
        m = v2.build_master_list()
        assert m["memory_granularity"], "packs must declare memory_granularity"

    def test_master_list_user_personal_state_section(self):
        """E2 (#1534): the master list gains the user-personal-state vocabulary
        — personal bests, schedules, preferences — the operative Tier-A
        criterion. The VALUE is the fact; retain it verbatim."""
        m = v2.build_master_list()
        section = m["user_personal_state"]
        assert set(section) == {"personal_best", "schedule", "preference"}
        assert "27:12" in section["personal_best"]          # value = the fact
        assert ("verbatim" in section["schedule"].lower()
                or "verbatim" in section["preference"].lower())

    def test_vocabulary_not_a_kind(self):
        """E2 (D1/D2): the hint vocabulary NEVER becomes a kind —
        master_kind_forms iterates a fixed section tuple; no vocabulary
        entry may leak into the closed-kind set."""
        m = v2.build_master_list()
        forms = v2.master_kind_forms(m)
        for cat in m["user_personal_state"]:
            assert cat not in forms            # hint vocabulary never becomes a kind
            assert f"core:{cat}" not in forms

    def test_render_master_marks_vocab_as_hint_not_kind(self):
        """E2 (D2): the rendered master list marks the vocabulary as a
        classification hint, explicitly NOT kinds."""
        rendered = v2._render_master(v2.build_master_list())
        assert "USER-PERSONAL-STATE VOCABULARY" in rendered
        assert "NOT kinds" in rendered

    def test_granularity_carve_out_surfaces(self):
        """E2 (D3): the state-value carve-out surfaces in S1's
        memory_granularity slot AND in the S2/S4 rendered master list —
        state values are protected from the mechanics-token filter."""
        # S1's memory_granularity slot carries the carve-out
        assert "STATE-VALUE CARVE-OUT" in v2._granularity_text()
        assert "27:12" in v2._granularity_text()
        # and S2/S4's rendered master list carries it too
        assert "STATE-VALUE CARVE-OUT" in v2._render_master(v2.build_master_list())

    def test_operational_value_carve_out_surfaces(self):
        """#2453: the value carve-out EXTENDS to operational/decision values
        — a concrete value (measurement, deadline/freeze, threshold/TTL,
        version, count) that is the SUBJECT of a decision/observation/plan
        is durable and carried VERBATIM (wp04 aurora_perf 0/13 root cause:
        every gold unit was a value the mapper treated as disposable). The
        clause rides the SAME shared block as the state clause, so it
        surfaces wherever the state carve-out does — S1's granularity slot
        AND the S2/S4 rendered master list (both verbose and core-only)."""
        # S1's memory_granularity slot carries the operational clause too
        gt = v2._granularity_text()
        assert "OPERATIONAL-VALUE CARVE-OUT" in gt
        assert "4.2 seconds" in gt
        # S2/S4's rendered master list carries it (verbose + core-only)
        for rendered in (v2._render_master(v2.build_master_list()),
                         v2._render_master(v2.build_master_list(),
                                           core_only=True)):
            assert "OPERATIONAL-VALUE CARVE-OUT" in rendered
            assert "VERBATIM" in rendered
            assert "800 milliseconds" in rendered
        # end-to-end: the rendered S2/S4 prompts carry it through the
        # master-list slot
        assert "OPERATIONAL-VALUE CARVE-OUT" in v2.render_s2_prompt()
        assert "OPERATIONAL-VALUE CARVE-OUT" in v2.render_s4_prompt(
            "STORY", {}, S2_FIXTURE)
        # incidental logistics stay droppable — the carve-out must not
        # become a hoarding licence (#2453 pairs with #2424)
        assert "INCIDENTAL process logistics" in v2.STATE_VALUE_CARVE_OUT
        assert "ids, hashes" in v2.STATE_VALUE_CARVE_OUT

    def test_the_declared_guarantee_rides_every_prompt_render_path(self, monkeypatch):
        """#9775 / #10360 E2: the carve-out is a GUARANTEE, not string presence.

        §7 of `EXTRACTOR-V4-ARCHITECTURE.md` declares it: *"any mechanical filter
        MUST carry this carve-out"*. The compact render
        (`TORTOISE_EXTRACTOR_PROMPT=compact`) once appended nothing — no
        `STATE_VALUE_CARVE_OUT`, no user-personal-state vocabulary — so a
        documented render toggle silently removed a declared guarantee on the
        S2/S4 write path (measured on the capstone corpus: 8 of 14 value-bearing
        planted units survived, against a bar of 13 — `#10610`).

        ONE test for ONE functionality, at the coarsest sensible grain, because
        the guarantee is only a guarantee if it holds on EVERY path: the S1
        granularity slot, the three master renders, and the S2/S4 dispatcher
        prompts, each asserted the same way. Two assertions are what make that
        true rather than decorative:

        * the BOUNDARY SENTENCE as a literal, not through the constant — an edit
          to the sentence moves both sides of `STATE_VALUE_CARVE_OUT in rendered`
          together, so the constant alone cannot see it go (measured);
        * the compact render in THREE story shapes — a matched story, `None`, and
          a story matching no trigger. A carve-out appended INSIDE the render's
          `if story:` gate passes the first and reds the other two, which is the
          regression that would re-open #9775 in a form a single-case assertion
          cannot see.

        `core_only=False` is passed EXPLICITLY on the dispatcher calls:
        `render_s2_prompt`/`render_s4_prompt` resolve it from
        `TORTOISE_CLASSIFY_LATER` when `None`, and with that flag on the assertions
        would silently test the CORE-ONLY render instead of the compact one.
        """
        boundary = "Only INCIDENTAL process logistics remain droppable"
        ups_header = "USER-PERSONAL-STATE VOCABULARY (Tier-A classification"
        master = v2.build_master_list()
        assert master.get("user_personal_state"), (
            "the master carries no user-personal-state vocabulary, so the "
            "vocabulary half of this guard would prove nothing")

        def assert_guarantee(where: str, rendered: str, *,
                             vocabulary: bool = True) -> None:
            assert v2.STATE_VALUE_CARVE_OUT in rendered, (
                f"{where} dropped the declared state-value carve-out (~#9775): "
                "the guarantee is the constant rendered whole, not a header")
            assert boundary in rendered, (
                f"{where} carries the carve-out but not its boundary sentence "
                f"({boundary!r}) — what may still be dropped is unpinned by the "
                "constant alone")
            if vocabulary:
                assert ups_header in rendered, (
                    f"{where} dropped the user-personal-state vocabulary the "
                    "carve-out names — S2's Tier-A rule points the mapper at "
                    "that block")
                for cat in master["user_personal_state"]:
                    assert f"- {cat}: " in rendered, (
                        f"{where} carries the vocabulary header but not the "
                        f"`{cat}` line, so the block S2's Tier-A rule points at "
                        "is empty")

        # S1 renders granularity, not the master list, and its template never
        # points at the vocabulary block — so that half is asserted only where a
        # master render exists.
        assert_guarantee("S1 (`_granularity_text`)", v2._granularity_text(master),
                         vocabulary=False)
        assert_guarantee("the core-only master render",
                         v2._render_master_core_only(master))
        assert_guarantee("the verbose master render",
                         v2._render_master_verbose(master))

        matched_story = "we shipped the dev: extractor change"
        assert "MEMORY GRANULARITY" in v2._render_master_compact(master, matched_story), (
            "the compact render no longer emits its granularity hint for a "
            "dev:-matched story, so the story-gate half of this guard is vacuous")
        for story in (matched_story, None, "lunch was fine"):
            assert_guarantee(f"the compact render (story={story!r})",
                             v2._render_master_compact(master, story))

        # …and through the dispatcher the S2/S4 write path actually CALLS: a fix
        # that only touched `_render_master_compact` while the prompt path
        # bypassed it cannot pass. Exactly ONCE per prompt — the seam rule is
        # single-render.
        monkeypatch.setenv("TORTOISE_EXTRACTOR_PROMPT", "compact")
        compact_header = "from this list. Do NOT mint kinds."
        for name, prompt in (
            ("S2 (`render_s2_prompt`)",
             v2.render_s2_prompt(master=master, story=matched_story,
                                 core_only=False)),
            ("S4 (`render_s4_prompt`)",
             v2.render_s4_prompt(matched_story, {"results": []}, {},
                                 master=master, core_only=False)),
        ):
            assert "PACK KINDS" in prompt, (
                f"{name} carries no PACK KINDS section, so it rendered the "
                "CORE-ONLY master and this guard is not testing the compact "
                "path at all (pass `core_only=False` explicitly — the flag "
                "default is `TORTOISE_CLASSIFY_LATER`)")
            assert compact_header in prompt, (
                f"{name} does not carry the compact master header, so it "
                "rendered the VERBOSE master and the compact path is unpinned")
            assert_guarantee(name, prompt)
            assert prompt.count("STATE-VALUE CARVE-OUT") == 1, (
                f"{name} renders the carve-out "
                f"{prompt.count('STATE-VALUE CARVE-OUT')} times — one prompt, "
                "one copy of the guarantee")

        # `VALUE_FIDELITY_RULE` rides the S2/S4 `{anti_routine}` slot ONLY. Both
        # directions: present-if-moved, absent-if-duplicated — a lane appending it
        # to a master render would ship the same instruction twice in one prompt
        # with every gate green (measured: 484 passed).
        assert v2.VALUE_FIDELITY_RULE in v2._s2s4_rules(master), (
            "the S2/S4 rules block no longer carries VALUE_FIDELITY_RULE at the "
            "`{anti_routine}` slot — that slot is the only place it rides")
        for where, render in (
            ("S1 (`_granularity_text`)", v2._granularity_text),
            ("the core-only master render", v2._render_master_core_only),
            ("the verbose master render", v2._render_master_verbose),
        ):
            assert v2.VALUE_FIDELITY_RULE not in render(master), (
                f"{where} now carries VALUE_FIDELITY_RULE — it is already "
                "emitted by `_s2s4_rules()`, so that is the same instruction "
                "twice in one prompt")


# ── Chunker + compiler ─────────────────────────────────────────────────────

class TestChunker:
    def test_splits_contiguous(self):
        # #16916: the token budget is far below 7 tiny turns, so the fixed
        # target acts as the max-turns guardrail and the min-turns guardrail
        # absorbs the 1-turn tail into the previous chunk.
        edus = [{"index": i, "role": "user", "text": f"t{i}"}
                for i in range(7)]
        chunks = v2.chunk_transcript(edus, target=3)
        assert [len(c) for c in chunks] == [3, 4]
        assert chunks[1][0]["index"] == 3

    def test_target_validation(self):
        with pytest.raises(ValueError):
            v2.chunk_transcript([], target=0)


class TestCompiler:
    def test_stitches_arc_and_dedups_cross_chunk(self):
        s1 = ("We believed X. The session revealed Y. "
              "The reasoning supports Z.")
        s2 = ("We believed X. The session revealed Y and changed our "
              "approach to W. A new fact supports Q.")
        compiled = v2.compile_stories([s1, s2])
        # Cross-chunk duplicates dropped (entity preserved once).
        assert compiled.count("We believed X.") == 1
        # The arc is preserved — the new/changed parts survive.
        assert "changed our approach to W" in compiled
        assert "supports Q" in compiled
        assert compiled.index("We believed X.") < compiled.index("supports Q")

    def test_no_false_dedup_of_token_subset(self):
        """Review fix: a shorter NEW sentence that is a token-subset of an
        earlier one must NOT be dropped (asymmetric-overlap false dedup)."""
        s1 = "We chose the cleaning tier for the extraction pipeline."
        s2 = "We chose the tier."
        compiled = v2.compile_stories([s1, s2])
        assert "We chose the tier." in compiled
        assert "We chose the cleaning tier for the extraction pipeline." in compiled

    def test_empty(self):
        assert v2.compile_stories([]) == ""
        assert v2.compile_stories(["", ""]) == ""


# ── S2 map-to-embed (mock) ─────────────────────────────────────────────────

class TestS2:
    def test_parses_embed_list(self):
        model = MockModel([json.dumps(S2_FIXTURE)])
        out = v2.run_s2(model, "STORY")
        assert out["entities"][0]["name"] == "single-flash pipeline"
        assert out["events"][0]["eventKind"] == "core:decision"
        assert out["points"][0]["pointKind"] == "statement"

    def test_rejects_unparseable(self):
        # S2 retries once on parse failure (pilot #1549 fix) then raises.
        # #1746 (D3): the retry is ERROR-INFORMED — the attempt-2 user
        # message carries the parse-error block ("did not parse" + the
        # offending region), never a same-prompt echo.
        model = MockModel(["no json here", "no json here"])
        with pytest.raises(ValueError):
            v2.run_s2(model, "STORY")
        assert len(model.calls) == 2  # one parse-retry happened before raising
        user2 = model.calls[1][1]
        assert "did not parse" in user2
        assert "no json here" in user2  # the offending region rides along

    def test_parse_retry_recovers(self):
        """Parse-retry (pilot #1549 + #1746 D3): an unparseable first output
        is re-prompted ERROR-INFORMED and a valid second output succeeds."""
        model = MockModel(["not json", json.dumps(S2_FIXTURE)])
        out = v2.run_s2(model, "STORY")
        assert out  # recovered after the parse retry
        user2 = model.calls[1][1]
        assert "did not parse" in user2
        assert "not json" in user2  # the offending region rides along

    def test_prompt_contains_master_and_chains(self):
        model = MockModel([json.dumps(S2_FIXTURE)])
        v2.run_s2(model, "STORY")
        system = model.calls[0][0]
        assert "MASTER LIST" in system
        assert "productDelivery" in system
        assert "TRUTH vs WEIGHT" in system
        assert "LINK-BEFORE-CREATE" in system
        assert "STRICT EXCLUSION" in system

    def test_prompt_strip_dont_drop_operational(self):
        """Parity-tuning (issue #1350): S1/S2/S4 must capture durable
        operational lessons + strip-not-drop mechanics-bearing decisions."""
        assert "STRIP, DON'T DROP" in v2.S1_TMPL
        assert "OPERATIONAL KNOWLEDGE" in v2.S1_TMPL
        assert "STRIP, DON'T DROP" in v2.S2_TMPL
        assert "cause-effect" in v2.S2_TMPL
        assert "operational/process lessons" in v2.S4_TMPL

    def test_output_contract_has_tier_and_quote(self):
        """E2 (D4): the OUTPUT_CONTRACT points carry the tier marker
        ("A|B") and the verbatim quote field."""
        assert '"tier": "A|B"' in v2.OUTPUT_CONTRACT
        assert '"quote"' in v2.OUTPUT_CONTRACT

    def test_s2_prompt_value_filter_carve_out(self):
        """E2 (D3): S2's VALUE FILTER excludes PROCESS ARTIFACTS only —
        user-personal-state values are the FACT, not mechanics tokens."""
        assert "CARVE-OUT" in v2.S2_TMPL
        assert "not a mechanics token" in v2.S2_TMPL
        assert "27:12" in v2.S2_TMPL

    def test_s2_prompt_tier_a_classification_rule(self):
        """E2 (D1/D4): S2's Tier-A rule — statement kind, verbatim content
        + quote, hint-not-kind / no-per-tier-pipeline language."""
        assert 'tier:"A"' in v2.S2_TMPL
        assert "NOT a kind" in v2.S2_TMPL or "not a kind" in v2.S2_TMPL
        assert "no per-tier" in v2.S2_TMPL or "per-tier pipeline" in v2.S2_TMPL
        assert 'pointKind stays "statement"' in v2.S2_TMPL
        assert "verbatim" in v2.S2_TMPL

    def test_s4_prompt_carve_out_and_keep_tier_a(self):
        """E2 (D5): S4 applies the same carve-out and NEVER drops Tier-A
        state-value points from the S2 list (merge-not-replace at the
        prompt layer; E4's deterministic union supersedes this later)."""
        assert "CARVE-OUT" in v2.S4_TMPL
        assert "NEVER dropped" in v2.S4_TMPL or "never dropped" in v2.S4_TMPL
        assert "Tier-A" in v2.S4_TMPL

    def test_s2_prompt_anti_routine_exclusion(self):
        """#2424: S2 (the GRAPH MAPPER) carries the anti-routine exclusion
        gate — true-but-routine content (routine operational asides,
        status-quo/banal remarks, filler, small talk) is a NOOP for memory
        (Mem0 semantics), NEVER emitted as a point/entity/event. The rule
        lives in ONE shared constant and renders into BOTH mapping stages
        (S2 and S4) from the {anti_routine} template slot; a future edit
        cannot silently drop it from one prompt.

        #2424 residual (clause-level): the same shared constant ALSO carries
        the CLAUSE-LEVEL STRIP — the emission NOOP alone cannot stop a
        routine aside that rides inside the prose of an otherwise-durable
        point (the sealed run leaked BOTH wp03 distractors that way). The
        strip instruction must render into both stages just like the NOOP.
        """
        assert "ANTI-ROUTINE EXCLUSION" in v2.ANTI_ROUTINE_EXCLUSION
        assert "NOOP" in v2.ANTI_ROUTINE_EXCLUSION
        assert "points, entities, or events" in v2.ANTI_ROUTINE_EXCLUSION
        assert "the on-call room has been quiet lately" \
            in v2.ANTI_ROUTINE_EXCLUSION
        assert "CLAUSE-LEVEL STRIP" in v2.ANTI_ROUTINE_EXCLUSION
        assert "NEVER a whole point" in v2.ANTI_ROUTINE_EXCLUSION
        assert "When in doubt, EMIT" in v2.ANTI_ROUTINE_EXCLUSION
        # the durable-claim example keeps a routine clause separable: the
        # quiet-room aside must not ride the routing decision's prose
        assert "emits the routing decision" \
            in v2.ANTI_ROUTINE_EXCLUSION
        assert "double duty IS durable entity state" \
            in v2.ANTI_ROUTINE_EXCLUSION
        assert "{anti_routine}" in v2.S2_TMPL       # the single-source slot
        assert "{anti_routine}" in v2.S4_TMPL       # both mapping stages wire it
        for prompt in (v2.render_s2_prompt(),
                       v2.render_s2_prompt(core_only=True)):
            assert "ANTI-ROUTINE EXCLUSION" in prompt
            assert "VALUE FIDELITY" in prompt  # #2453 rides the same slot
            assert "NOOP" in prompt
            assert "the on-call room has been quiet lately" in prompt
            assert "CLAUSE-LEVEL STRIP" in prompt
            assert "emits the routing decision" in prompt
            assert "When in doubt, EMIT" in prompt
            assert "{anti_routine}" not in prompt   # placeholder fully filled
        # S1 (narrative story register) deliberately gets the value clause
        # but NOT the anti-routine gate — lock the asymmetry (the clause
        # strip is part of the anti-routine block, so it is absent too).
        s1 = (v2.S1_TMPL
              .replace("{memory_granularity}", v2._granularity_text())
              .replace("{date_anchor}", v2._date_anchor(None)))
        assert "ANTI-ROUTINE EXCLUSION" not in s1
        assert "NOOP" not in s1
        assert "CLAUSE-LEVEL STRIP" not in s1
        assert "OPERATIONAL-VALUE" in s1

    def test_short_session_fact_rule_reaches_every_stage(self):
        """#1507: the SHORT-SESSION fact-retention clause — the granularity
        bar is a predicate over CONTENT, never over session LENGTH.

        The v2 pipeline's ONE clear regression in the #1350 measurement was
        Information Extraction (76.5% vs the 84.7% deterministic baseline,
        -8.2pp): the bar was calibrated on LONG design sessions, where the
        narrative-first rule pays off, and read a short fact-dense session as
        "too small to be worth a point" — so the facts the session existed to
        record were never emitted (0-2 points against a 3-5 target).

        The clause must reach BOTH registers, for the same reason the value
        carve-out does (#2453): S1 (the story summarizer) decides what the
        narrative carries and S2/S4 (the mapper) decides what becomes a
        point. If only one carries it, the story keeps a fact the mapper then
        discards and the regression survives.
        """
        rule = v2.SHORT_SESSION_FACT_RULE
        assert "SHORT-SESSION FACT RETENTION" in rule
        # The predicate framing IS the fix — lock it, not merely presence.
        assert "NEVER over session length" in rule
        # QUALIFICATION is load-bearing (review P1): an unqualified "every
        # stated quantity is durable" re-admits what VALUE_FIDELITY_RULE and
        # S2_TMPL's VALUE FILTER exclude (test counts, routine readouts), and
        # S1 carries NO anti-routine gate to catch it. The enumeration must
        # stay tied to the SAME test the carve-out uses.
        assert "subject of a decision" in rule
        assert "never WHETHER it qualifies" in rule
        # Anti-hoarding edge must survive: padding to a count is the failure
        # mode a density instruction invites.
        assert "mint kinds" in rule
        assert "no-op" in rule
        # No numeric density target. Pins the removed RANGE in every spelling
        # (a range gets anchored on as a goal), not merely one punctuation of
        # it. The only number left in the clause is the descriptive
        # "one or two facts".
        for variant in ("3 to 5", "3-5", "3–5", "0 to 2", "0-2", "0–2"):
            assert variant not in rule
        assert "quota" not in rule

        # S1 (narrative register) gets it via the granularity slot.
        s1 = (v2.S1_TMPL
              .replace("{memory_granularity}", v2._granularity_text())
              .replace("{date_anchor}", v2._date_anchor(None)))
        assert "SHORT-SESSION FACT RETENTION" in s1
        assert "OPERATIONAL-VALUE" in s1   # still shares the slot (#2453)

        # The S2/S4 {anti_routine} slot is its OWN seam and must be pinned
        # directly (review P1): the pre-review draft also carried the clause via
        # {master_list}, so a prompt-level assertion alone let this wiring be
        # deleted while the suite stayed green. The master-render appends were
        # removed in cycle 1; the slot is now the clause's only S2/S4 seam.
        assert "SHORT-SESSION FACT RETENTION" in v2._s2s4_rules()

        for prompt in (v2.render_s2_prompt(),
                       v2.render_s2_prompt(core_only=True),
                       v2.render_s4_prompt("S", {"results": []}, {})):
            assert "SHORT-SESSION FACT RETENTION" in prompt
            assert "VALUE FIDELITY" in prompt   # #2453 rides the same slot
            # Emitted EXACTLY ONCE (review P2): the master render must NOT
            # carry it too. The figure is deliberately NOT quoted here — a byte
            # count in a comment re-stales the moment the clause is edited (it
            # did, twice); `count == 1` is the claim that cannot go stale.
            # S4 is in this loop because the duplication defect was per S2/S4,
            # so a lock covering only S2 would cover half the surface.
            assert prompt.count("SHORT-SESSION FACT RETENTION") == 1

        # EVERY master render mode must NOT carry it — the single-seam rule
        # above is only real if this stays true. All three modes are named:
        # omitting _render_master_compact would leave the absence unguarded
        # precisely in the mode the others were already verified against.
        for render in (v2._render_master_core_only(v2.build_master_list()),
                       v2._render_master_verbose(v2.build_master_list()),
                       v2._render_master_compact(v2.build_master_list(),
                                                 "a short story")):
            assert "SHORT-SESSION FACT RETENTION" not in render

        # The S1 asymmetry lock MUST survive: naming the anti-routine gate in
        # S1 would import that register into the narrative stage.
        assert "ANTI-ROUTINE EXCLUSION" not in s1
        assert "NOOP" not in s1
        # CLAUSE-LEVEL STRIP is part of the anti-routine block, so it must be
        # absent from S1 too. Asserted HERE as well as in the sibling test, so
        # the whole asymmetry lock lives with the clause that could break it.
        assert "CLAUSE-LEVEL STRIP" not in s1

    def test_s4_prompt_anti_routine_exclusion(self):
        """#2424: S4 (the GAP REVIEWER) applies the SAME anti-routine gate
        — it must not ADD true-but-routine content as gaps (its TASK's
        process-chatter exclusion extends to routine asides). The clause-
        level residual strip (#2424) rides the same shared block into S4:
        a routine aside embedded in an otherwise-durable S2 point must be
        stripped from that point's prose, not re-emitted as decoration."""
        for prompt in (v2.render_s4_prompt("STORY", {}, S2_FIXTURE),
                       v2.render_s4_prompt("STORY", {}, S2_FIXTURE,
                                           core_only=True)):
            assert "ANTI-ROUTINE EXCLUSION" in prompt
            assert "VALUE FIDELITY" in prompt  # #2453 rides the same slot
            assert "TRUE IS NOT ENOUGH" in prompt
            assert "CLAUSE-LEVEL STRIP" in prompt
            assert "emits the routing decision" in prompt
            assert "{anti_routine}" not in prompt

    def test_prompt_supersession_rules(self):
        """#1386: S2/S4 carry the supersession mapping rule + decision-event
        discipline (never fabricate) + recoup done-things as occurrences."""
        assert "SUPERSESSION (state objects/subjects" in v2.S2_TMPL
        assert '"supersedes" set to the superseded' in v2.S2_TMPL
        assert "never invent an" in v2.S2_TMPL
        assert "NEVER fabricate a decision event" in v2.S2_TMPL
        assert "RECOUP DONE-THINGS as occurrence events" in v2.S2_TMPL
        assert "SUPERSESSION (state objects/subjects" in v2.S4_TMPL
        assert "never fabricate one for" in v2.S4_TMPL

    def test_prompt_date_anchor_rules(self):
        """T3 (#1533): OUTPUT_CONTRACT gains the when/startedAt fields and
        S2/S4 render the D3 emission rules when a session date is present."""
        assert '"when"' in v2.OUTPUT_CONTRACT
        assert '"startedAt"' in v2.OUTPUT_CONTRACT
        assert "YYYY-MM-DD|null" in v2.OUTPUT_CONTRACT
        assert "{date_anchor}" in v2.S2_TMPL
        assert "{date_anchor}" in v2.S4_TMPL
        s2 = v2.render_s2_prompt(session_date="2026-08-01")
        assert "DATE ANCHOR" in s2
        assert "EVENT `startedAt`" in s2
        assert "POINT `when`" in s2
        assert "default to the session date" in s2
        s4 = v2.render_s4_prompt("STORY", {}, S2_FIXTURE,
                                 session_date="2026-08-01")
        assert "DATE ANCHOR" in s4
        assert "EVENT `startedAt`" in s4
        assert "POINT `when`" in s4

    def test_minted_kind_report(self):
        bad = json.loads(json.dumps(S2_FIXTURE))
        bad["entities"].append({"name": "worktree", "kind": "worktree",
                                "lifecycle": "created", "supersedes": None,
                                "note": None})
        minted = v2._minted_kind_report(bad)
        assert any("worktree" in m for m in minted)
        assert v2._minted_kind_report(S2_FIXTURE) == []


# ── S3 graph search ────────────────────────────────────────────────────────

class TestParseLadder:
    """#1746 (D4/D5): the parse-boundary recovery ladder — sanitize (H2
    control-char contamination) → bounded repair → schema-validated
    partial-accept (H3 truncation) → error-informed re-prompt; every
    recovery is a recorded event, failures keep their mechanism class."""

    def test_sanitize_rung_recovers_control_chars(self):
        """A raw newline INSIDE a string value (H2 output-side
        contamination) breaks json.loads; the string-aware sanitize escapes
        it → parses; the value round-trips (newline preserved); the
        recovery is recorded in stats["recovery"]["sanitize"] == 1."""
        contaminated = ('{"entities": [{"name": "gym' + chr(10) +
                        'maintenance", "kind": "core:plan", '
                        '"lifecycle": "created", "supersedes": null, '
                        '"note": null}], "events": [], "operators": [], '
                        '"points": []}')
        stats: dict = {}
        out = v2.run_s2(MockModel([contaminated]), "STORY", stats=stats)
        assert out["entities"][0]["name"] == "gym\nmaintenance"
        assert out["entities"][0]["kind"] == "core:plan"
        assert stats["recovery"]["sanitize"] == 1

    def test_sanitize_preserves_structural_whitespace(self):
        """Control chars BETWEEN tokens (pretty-printed structural
        whitespace) are untouched — rung 1 parses directly, no sanitize
        fires; recovery stays empty."""
        pretty = ('{\n  "entities": [],\n  "events": [],\n  '
                  '"operators": [],\n  "points": []\n}')
        stats: dict = {}
        out = v2.run_s2(MockModel([pretty]), "STORY", stats=stats)
        assert out == {"entities": [], "events": [], "operators": [],
                       "points": []}
        assert stats.get("recovery") in (None, {})

    def test_sanitize_insufficient_counts_contamination_gap(self):
        """Sanitize that alters but cannot fully repair (a contaminated
        string cut mid-item — no complete embed item boundary exists after
        it) records ``sanitize_insufficient`` and falls through to raise —
        never corrupting (the D5 schema gate backstops any mis-tracked
        scan). #2134 (Task 0 Step 5): escalation fires BEFORE the ladder on
        a pre-escalation ``length``, so the rung is driven with a ``stop``
        contaminated input — the #1746 error-informed re-prompt on a stop
        parse-failure re-calls once (2 calls total)."""
        # #2134 migration (Task 0 Step 5): escalation fires BEFORE the ladder
        # on a pre-escalation `length`, so sanitize never runs on a length
        # input — the rung is driven with a `stop` contaminated input (the
        # ladder path; D3 error-informed re-prompt on stop → 2 calls).
        class _Bad:
            last_finish_reason = "stop"

            def __init__(self):
                self.calls = 0

            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                self.last_finish_reason = "stop"
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "x' + chr(10) + 'y", '
                        '"pointKind": "statement"')

        stats: dict = {}
        with pytest.raises(ValueError):
            v2.run_s2(_Bad(), "STORY", stats=stats)
        assert stats["recovery"]["sanitize_insufficient"] >= 1

    def test_repair_rung_missing_comma(self):
        """A missing comma at a boundary join (`}"{`) is repaired by the
        bounded rule list → the FULL output is recovered (schema-validated),
        recovery["repair"] == 1."""
        missing = ('{"entities": [], "events": [], "operators": [], '
                   '"points": [{"content": "a", "pointKind": "statement"}'
                   '{"content": "b", "pointKind": "statement"}]}')
        stats: dict = {}
        out = v2.run_s2(MockModel([missing]), "STORY", stats=stats)
        assert [p["content"] for p in out["points"]] == ["a", "b"]
        assert stats["recovery"]["repair"] == 1

    def test_repair_rung_trailing_brace(self):
        """An unterminated object (missing top-level closers — H3
        truncation) is recovered by the bounded closer append →
        recovery["repair"] == 1; the output is schema-valid."""
        unterminated = ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "a", '
                        '"pointKind": "statement"}]')
        stats: dict = {}
        out = v2.run_s2(MockModel([unterminated]), "STORY", stats=stats)
        assert [p["content"] for p in out["points"]] == ["a"]
        assert stats["recovery"]["repair"] == 1

    def test_repair_rule_string_aware_repairs_boundary_only(self):
        """#1780 (F5): a missing comma at a REAL boundary is repaired while
        an in-string occurrence of a rule pattern (`}{` inside a content
        value) is NEVER mutated — the string value round-trips unchanged
        (the old whole-text ``replace`` corrupted it to ``a},{b``)."""
        missing = ('{"entities": [], "events": [], "operators": [], '
                   '"points": [{"content": "a}{b", "pointKind": "statement"}'
                   '{"content": "c", "pointKind": "statement"}]}')
        stats: dict = {}
        out = v2.run_s2(MockModel([missing]), "STORY", stats=stats)
        assert [p["content"] for p in out["points"]] == ["a}{b", "c"]
        assert stats["recovery"]["repair"] == 1

    def test_schema_validator_accepts_contract_shape(self):
        """A valid embed-list shape passes; unknown keys, empty arrays and
        extra fields ride through (permissive-on-extras structural gate)."""
        ok, issues = v2._validate_output_shape({
            "entities": [{"name": "x", "kind": "y",
                           "lifecycle": "created"}],
            "events": [],
            "points": [{"content": "p", "pointKind": "statement"}],
            "operators": [{"src": "a", "dst": "b", "op_type": "IMPL"}],
            "chain_notes": [{"chain": "c", "finding": "f",
                              "action": "warned", "note": "n"}],
            "link_before_create": [{"searched_for": "s", "found": True}],
            "retractions": [{"id": "r1"}],  # content | id
            "unknown_section": [1, 2],
        })
        assert ok is True and issues == []

    def test_schema_validator_rejects_shape_mismatch(self):
        """A section as a dict (not a list), a missing required key, and a
        non-primitive value all fail the structural gate."""
        ok, issues = v2._validate_output_shape(
            {"points": {"content": "dict-not-list"}})
        assert ok is False
        assert any("points" in i for i in issues)

        ok2, issues2 = v2._validate_output_shape(
            {"entities": [{"name": "x"}]})  # missing kind
        assert ok2 is False
        assert any("kind" in i for i in issues2)

        ok3, _ = v2._validate_output_shape(
            {"points": [{"content": ["non-primitive"]}]})
        assert ok3 is False

        ok4, _ = v2._validate_output_shape("not-an-object")
        assert ok4 is False

        ok5, issues5 = v2._validate_output_shape(
            {"retractions": [{"note": "neither content nor id"}]})
        assert ok5 is False
        assert any("content or id" in i for i in issues5)

        ok6, issues6 = v2._validate_output_shape(
            {"link_before_create": [{"searched_for": "s", "found": "yes"}]})
        assert ok6 is False  # found is declared bool (per-key type gate)
        assert any("found" in i for i in issues6)

    def test_partial_accept_recovers_truncated_list(self):
        """D4 rung 4: an S4 output cut mid-points-item is recovered as the
        longest schema-valid prefix → ``partial_parse`` in census + error
        string; the partial list IS used (merged over the S2 base)."""
        from tests.test_extractor_reliability import _conv

        class _Model:
            last_finish_reason = None

            def __init__(self):
                self.calls = 0

            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                if "STORY SUMMARIZER" in system:
                    self.last_finish_reason = "stop"
                    return "A narrative."
                if "GAP REVIEWER" in system:
                    # #2134: the BASE call truncates at 16K (length); the
                    # ESCALATED call (max_tokens > 16000) returns the SAME
                    # mid-`points`-item-2 cut but with finish=stop — the
                    # terminal ladder parse (escalated_partial) recovers
                    # item 1 as the longest valid prefix. No re-prompt fires
                    # post-escalation (R3-1).
                    self.last_finish_reason = ("length"
                                               if (max_tokens or 0) <= 16000
                                               else "stop")
                    return ('{"entities": [], "events": [], "operators": [], '
                            '"points": [{"content": "s4 point 1", '
                            '"pointKind": "statement", '
                            '"quote": "the plan is durable"}, '
                            '{"content": "s4 point 2"')
                # S2 (GRAPH MAPPER): the S2 base with one point.
                self.last_finish_reason = "stop"
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "s2 base", '
                        '"pointKind": "statement"}]}')

        out = v2.extract_session_v2(_Model(), _conv())
        # the honest classed partial path: escalation fired (length), the
        # escalated stop+cut response partial-accepted via the terminal
        # ladder → escalated_partial + partial_parse at the caller
        assert out["error_census"]["partial_parse"] == 1  # S4 partial
        assert any("partial" in e for e in out["errors"])
        # the partial list IS used — merged over the S2 base (never replaced)
        contents = [p["content"] for p in out["embed_list"]["points"]]
        assert "s2 base" in contents and "s4 point 1" in contents
        assert "s4 point 2" not in contents  # the truncated tail was dropped
        assert out["stats"]["llm"]["truncated"] == 1  # S4 truncated
        rec = out["stats"]["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_partial"] == 1
        assert rec["escalated"] == (rec.get("escalated_recovered", 0)
                                    + rec.get("escalated_residual", 0)
                                    + rec.get("escalated_abort", 0)
                                    + rec["escalated_partial"])
        # the partial-accept never credits the repair rung (review-fix pin:
        # a data-dropping accept is partial_parse, never recovery["repair"]).
        assert rec.get("repair", 0) == 0

    def test_partial_accept_rejects_empty_prefix(self):
        """Truncation before any item (no complete embed item exists) →
        failure, never a partial — a truncated-to-empty prefix never counts.
        Uses a length-finish model so the deterministic retry-skip applies
        (one call only)."""
        class _Trunc:
            last_finish_reason = "length"

            def __init__(self):
                self.calls = 0

            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [')

        model = _Trunc()
        with pytest.raises(ValueError):
            v2.run_s2(model, "STORY")
        # #2134: the length now escalates ONCE (32K), still length -> residual
        # fail-loud at exactly 2 calls (the empty-prefix head is still never
        # a partial)
        assert model.calls == 2
        assert model.last_finish_reason == "length"

    def test_truncated_skips_same_prompt_retry(self):
        """D3 (#1746): a first parse-failing attempt with finish_reason ==
        "length" SKIPS the same-prompt retry (deterministic failure) →
        exactly ONE call, census ``truncated_parse_error``."""
        class _Trunc:
            last_finish_reason = "length"

            def __init__(self):
                self.calls = 0

            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                return "this is not JSON at all"

        model = _Trunc()
        stats: dict = {}
        with pytest.raises(ValueError):
            v2.run_s2(model, "STORY", stats=stats)
        # #2134: the one-shot escalation fires at attempt-1 (length -> esc
        # 32K), the escalated call is ALSO length -> residual fail-loud at
        # exactly 2 calls; the 4-bucket invariant holds (escalated==1,
        # escalated_residual==1)
        assert model.calls == 2
        assert stats["truncated"] is True
        rec = stats["recovery"]
        assert rec["escalated"] == 1
        assert rec["escalated_residual"] == 1
        assert rec["escalated"] == (rec.get("escalated_recovered", 0)
                                    + rec["escalated_residual"]
                                    + rec.get("escalated_abort", 0)
                                    + rec.get("escalated_partial", 0))

    def test_complete_records_prompt_and_completion_tokens_in_stats(self):
        """#2134 Task 0: ``_complete`` writes the per-call token counts into
        ``stats`` next to ``finish_reason`` (captured in the calling thread
        by ``_call_once`` — never the shared adapter attrs read post-hoc).
        A model that DOES NOT set the token attrs (all mocks lacking them)
        normalizes to 0 via the None-guard — never a TypeError."""
        class _WithTokens:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                self.last_prompt_tokens = 1234
                self.last_completion_tokens = 567
                return '{"ok": true}'

        stats: dict = {}
        out = v2._complete(_WithTokens(), "s", "u", max_tokens=16000,
                           stats=stats)
        assert out == '{"ok": true}'
        assert stats["prompt_tokens"] == 1234
        assert stats["completion_tokens"] == 567
        assert stats["finish_reason"] == "stop"
        assert stats["attempts"] == 1

        # None-attr arm (P2-36): a mock without the token attrs (the norm —
        # _Bad/_Trunc/CapAware backstops) contributes 0, never a TypeError.
        class _NoTokens:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                return '{"ok": true}'

        stats2: dict = {}
        v2._complete(_NoTokens(), "s", "u", max_tokens=16000, stats=stats2)
        assert stats2["prompt_tokens"] == 0
        assert stats2["completion_tokens"] == 0

    def test_complete_truncation_accumulates_recovery_tokens(self):
        """#2134 Task 0 (P1-22): a ``length``-truncated call accumulates its
        emitted token counts into the recovery-carried combined keys
        (``truncation_prompt_tokens``/``truncation_completion_tokens``) so
        the per-call overage rides the roll-up to the outcome — the
        lower-bound read surface Task 1 consumes."""
        class _TruncWithTokens:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                self.last_prompt_tokens = 200
                self.last_completion_tokens = 16000  # filled the 16K budget
                return '{"entities": []'

        stats: dict = {}
        v2._complete(_TruncWithTokens(), "s", "u", max_tokens=16000,
                     stats=stats)
        assert stats["truncated"] is True
        assert stats["recovery"]["truncation_prompt_tokens"] == 200
        assert stats["recovery"]["truncation_completion_tokens"] == 16000
        # a non-truncated call never accumulates truncation tokens
        class _StopNoTokens:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                return '{"ok": true}'

        stats2: dict = {}
        v2._complete(_StopNoTokens(), "s", "u", max_tokens=16000,
                     stats=stats2)
        assert "recovery" not in stats2  # no recovery dict is ever created
        # on a non-truncated call

    def test_complete_parsed_seam_accumulates_per_seam_tokens(self):
        """#2134 Task 0 (R3-6): ``_complete_parsed`` with ``seam="s2"``
        (run_s2's wiring) accumulates the truncating call's tokens into the
        PER-SEAM recovery keys in addition to the combined keys — keeping
        the S2 overage separable from S4 for the Task-1 calibration read.
        The kind_classifier path (seam=None) stays combined-only."""
        class _S2Trunc:
            last_finish_reason = "length"
            def __init__(self):
                self.calls = 0
            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                self.last_prompt_tokens = 400
                self.last_completion_tokens = (16000
                                               if max_tokens == 16000
                                               else 32000)
                # no recoverable prefix (mirrors the reject-empty-prefix
                # fixture) → _parse_json_robust raises; the seam accumulation
                # fired BEFORE the parse (right after finish is read).
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [')

        model = _S2Trunc()
        stats: dict = {}
        with pytest.raises(ValueError):
            v2.run_s2(model, "STORY", stats=stats)  # seam="s2" wired in run_s2
        # #2134 post-Task-3: the length escalates ONCE (32K), still length →
        # residual fail-loud at exactly 2 calls; both truncating calls
        # (base 16K + escalated 32K — the mock emits 16000 tokens each) land
        # in the combined + per-seam s2 keys; s4 never fires.
        assert model.calls == 2
        rec = stats["recovery"]
        assert rec["truncation_completion_tokens"] == 48000
        assert rec["truncation_completion_tokens_s2"] == 32000
        assert "truncation_completion_tokens_s4" not in rec
        assert rec["escalated"] == 1 and rec["escalated_residual"] == 1
        assert rec["escalation_base_output_tokens"] == 16000

    def test_extractor_escalation_tokens_env_semantics(self, monkeypatch):
        """#2134 Task 2 (D2): the escalation knob mirrors ask_env_int —
        default 32000; a valid [16000..64000] value used AS-IS (never
        saturated); below/above/garbage falls back to the default."""
        monkeypatch.delenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS",
                           raising=False)
        assert v2._extractor_escalation_tokens(16000) == 32000
        for raw, expect in (("16000", 16000), ("64000", 64000),
                            ("32000", 32000)):
            monkeypatch.setenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS", raw)
            assert v2._extractor_escalation_tokens(16000) == expect
        # out-of-range / garbage → default (never clamped to a bound)
        for raw in ("15999", "64001", "0", "999999", "abc", "32.5", ""):
            monkeypatch.setenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS", raw)
            assert v2._extractor_escalation_tokens(16000) == 32000

    def test_extractor_escalation_tokens_warns_when_esc_le_base(self,
                                                                monkeypatch):
        """#2134 P2-6: a resolved escalation value <= the base cap warns —
        an un-escalatable truncation is RESIDUAL fail-loud, never a silent
        partial (P2-15)."""
        monkeypatch.setenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS", "16000")
        with pytest.warns(UserWarning):
            assert v2._extractor_escalation_tokens(16000) == 16000
        monkeypatch.setenv("TORTOISE_EXTRACTOR_ESCALATION_TOKENS", "32000")
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert v2._extractor_escalation_tokens(16000) == 32000

    def test_parse_canonical_strict_balanced(self):
        """#2134 Task 2 (D3): full balanced JSON returns the dict
        (fence-stripped); balanced complete-but-shorter JSON is ALSO
        returned — the CALLER classifies a length-truncated shorter dict,
        never this parser."""
        ok = v2._parse_canonical_strict(
            '{"entities": [{"name": "a"}]}')
        assert ok == {"entities": [{"name": "a"}]}
        fenced = v2._parse_canonical_strict(
            '```json\n{"points": [{"content": "x"}]}\n```')
        assert fenced == {"points": [{"content": "x"}]}
        # balanced complete-but-shorter (a section-boundary-shaped cut that
        # happens to be complete JSON) → the dict IS returned
        shorter = v2._parse_canonical_strict(
            '{"entities": [], "events": [], "operators": [], "points": []}')
        assert shorter == {"entities": [], "events": [], "operators": [],
                           "points": []}
        assert v2._parse_canonical_strict(None) is None

    def test_parse_canonical_strict_no_tail_cut_no_repair(self):
        """#2134 Task 2 (D3/P2-9): a truncated-mid-list response that rung-1
        (progressive tail-cut) WOULD reconstruct into a valid shorter dict
        returns None here — this parser never tail-cuts, never repairs, and
        an unterminated input is never accepted."""
        # mid-list cut (unterminated points array) — _parse_json recovers it
        # via tail-cut; _parse_canonical_strict must reject it
        resp = ('{"entities": [], "events": [], "operators": [], '
                '"points": [{"content": "p1", "pointKind": "statement"}, ')
        assert v2._parse_canonical_strict(resp) is None
        # garbage / no JSON block / unbalanced
        assert v2._parse_canonical_strict("not json at all") is None
        assert v2._parse_canonical_strict('{"entities": [') is None
        assert v2._parse_canonical_strict('{"entities": ]}') is None
        assert v2._parse_canonical_strict('') is None

    def test_parse_error_with_stop_still_retries(self):
        """D3 (#1746): a stop-class parse failure STILL gets the single
        error-informed re-prompt — only the truncation class skips."""
        model = MockModel(["no json here", "no json here"])
        with pytest.raises(ValueError):
            v2.run_s2(model, "STORY")
        assert len(model.calls) == 2


class TestS3:
    def test_backend_mode_embedded_when_unset(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)
        assert v2.resolve_backend_mode() == "embedded"

    def test_backend_mode_real_on_uri(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")
        assert v2.resolve_backend_mode() == "real"

    def test_hosted_posture_searches_the_graph(self, monkeypatch):
        """#3679: a client WITHOUT a projection falls back to the env label.

        This pins the documented **mock** path (the client exposes no
        ``_get_proj``), where searchability is decided by the env label: with
        ``TORTOISE_API_URL`` set and no DB URI, S3 must NOT be skipped. The
        pre-fix gate (``if mode != "real":``) returned the degraded
        "S3 skipped ... 'hosted'" shape and NEVER called the client.

        ⚠️ SCOPE — this does NOT mean the hosted posture searches in
        production. A real ``TortoiseSDK`` with no DB URI holds the EMBEDDED
        store and must still skip, pinned by
        ``test_hosted_label_does_not_override_an_embedded_store`` and
        ``test_unresolvable_projection_fails_closed``. The genuine production
        change is the REVERSE divergence: a DB URI in the env plus an embedded
        client, which the old gate searched and this one correctly skips
        (#3679 review P3).

        Asserting ``degraded is False`` alone is NOT enough: a change that
        returns an empty non-degraded shape would satisfy it, so this asserts
        the query path was actually invoked."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")

        class RecordingSDK:
            def __init__(self):
                self.calls = []

            def _tortoise_fts_query(self, query, *, entity_type, limit=3, include_terminal=False, **_ignored):
                self.calls.append((query, entity_type))
                if entity_type == "object":
                    return [{"id": "obj-1", "content": "single-flash pipeline",
                             "point_kind": "core:plan"}]
                return []

        sdk = RecordingSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "The story. First para.")
        assert res["mode"] == "hosted"
        assert res["degraded"] is False
        assert res["reason"] is None
        # the query path ACTUALLY ran — not just a non-degraded empty result
        assert sdk.calls, "the hosted posture must reach tortoise_fts_query"
        assert "object" in {t for _, t in sdk.calls}

    def test_hosted_label_does_not_override_an_embedded_store(self, monkeypatch):
        """#3679 owner ruling: the env label must not re-admit FalkorDBLite.

        ``TORTOISE_API_URL`` set while the client's projection is the embedded
        test/eval store: S3 must STILL skip and must never query it. A naive
        ``mode in ("real", "hosted")`` flip would search the embedded store —
        exactly what the gate exists to exclude."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")

        class EmbeddedProjection:
            _is_embedded = True

        class EmbeddedSDK:
            def __init__(self):
                self.calls = 0

            def _get_proj(self):
                return EmbeddedProjection()

            def _tortoise_fts_query(self, *args, **kwargs):
                self.calls += 1
                return []

        sdk = EmbeddedSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert "FalkorDBLite" in (res["reason"] or "")
        assert sdk.calls == 0, "the embedded store must never be queried"

    def test_unresolvable_projection_fails_closed(self, monkeypatch):
        """#3679 review P1: a projection that cannot be RESOLVED is embedded.

        ``_get_proj`` is not guaranteed to raise deterministically — the SDK
        caches ``_proj`` on success only, so a transient open failure retries
        and succeeds. If a raise fell back to the env label, the gate would
        re-open and the query path's second ``_get_proj()`` call would read
        the embedded store this gate exists to exclude. The label here says
        "hosted" precisely so a fallback would show up as a search."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")

        class FlakySDK:
            def __init__(self):
                self.calls = 0

            def _get_proj(self):
                raise RuntimeError("transient open failure")

            def _tortoise_fts_query(self, *args, **kwargs):
                self.calls += 1
                return []

        sdk = FlakySDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert sdk.calls == 0, (
            "an unresolvable projection must fail CLOSED — the env label "
            "('hosted') must not re-open the gate")

    def test_projection_without_the_flag_fails_closed(self, monkeypatch):
        """#3679 review P3: the ``_is_embedded`` read defaults to embedded.

        ``True`` is the fail-closed default (a projection lacking the flag is
        not proven searchable), which is also what the product package's
        readers of a foreign projection use — ``sdk.py:11205``,
        ``sdk.py:15011``, ``pack_state.py:175``. It is not a universal:
        ``projection/__init__.py:5795`` reads its own flag with a ``False``
        default. A ``False`` default here would make a projection lacking the
        flag read as a searchable real graph."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.example.test")

        class FlaglessProjection:
            pass  # deliberately carries no _is_embedded

        class FlaglessSDK:
            def __init__(self):
                self.calls = 0

            def _get_proj(self):
                return FlaglessProjection()

            def _tortoise_fts_query(self, *args, **kwargs):
                self.calls += 1
                return []

        sdk = FlaglessSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert sdk.calls == 0

    def test_degrades_when_embedded(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)
        res = v2.search_graph(None, S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert "FalkorDBLite" in (res["reason"] or "")

    def test_degrades_without_client(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")
        res = v2.search_graph(None, S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert "no graph client" in (res["reason"] or "")

    def test_queries_derived_and_results_formatted(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class MockSDK:
            def __init__(self):
                self.calls = []

            def _tortoise_fts_query(self, query, *, entity_type, limit=3, include_terminal=False, **_ignored):
                self.calls.append((query, entity_type))
                # the REAL callee row shape: ``SearchResult.to_dict()`` keys
                # the kind as ``point_kind`` (#4511) — never ``kind``.
                if entity_type == "object":
                    return [{"id": "obj-1", "content": "single-flash pipeline",
                             "point_kind": "core:plan"}]
                if entity_type == "event":
                    return [{"id": "ev-1", "content": "owner paused solar tier",
                             "point_kind": "core:decision"}]
                return [{"id": "pt-1", "content": "flash is the path",
                         "point_kind": "statement"}]

        sdk = MockSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "The story. First para.")
        assert res["degraded"] is False
        assert res["entities"] == [{"id": "obj-1", "name": "single-flash pipeline",
                                    "kind": "core:plan"}]
        assert res["events"][0]["id"] == "ev-1"
        assert res["points"][0]["id"] == "pt-1"
        # both object and event queries were run
        types = {t for _, t in sdk.calls}
        assert "object" in types and "event" in types

    def test_fts_rows_reads_the_callee_point_kind_not_the_fictional_kind(self):
        """#4511: the callee returns ``SearchResult.to_dict()`` rows, keyed
        ``point_kind`` — so ``_fts_rows`` must source its OUTPUT ``kind`` from
        ``point_kind``, on every leg.

        On the real backend every S3 prior used to carry ``kind: ""`` (the read
        was ``r.get("kind")``, a key the callee never emits), blanking the S4
        prompt's kind column and hiding the ``pointKind == "event"`` turn
        marker from any consumer. The mock models the REAL row shape; a revert
        to ``r.get("kind")`` empties every assertion below, and a reader that
        keyed on the fictional ``kind`` would never see these values at all.
        """

        class MockSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3, include_terminal=False, **_ignored):
                return {
                    "point": [{"id": "pt-1", "content": "flash is the path",
                               "point_kind": "statement"}],
                    "object": [{"id": "obj-1", "content": "single-flash pipeline",
                                "point_kind": "core:plan"}],
                    "subject": [{"id": "sub-1", "content": "the team",
                                 "point_kind": "core:team"}],
                    "event": [{"id": "ev-1", "content": "owner paused solar tier",
                               "point_kind": "core:decision"}],
                }[entity_type]

        sdk = MockSDK()
        # the point leg keeps the OUTPUT key ``kind``, now sourced from the
        # callee's ``point_kind``
        assert v2._fts_rows(sdk, "point", "q") == [
            {"id": "pt-1", "content": "flash is the path", "kind": "statement"}]
        # the object/subject legs (named ``name``, kinded the same way)
        assert v2._fts_rows(sdk, "object", "q") == [
            {"id": "obj-1", "name": "single-flash pipeline",
             "kind": "core:plan"}]
        assert v2._fts_rows(sdk, "subject", "q") == [
            {"id": "sub-1", "name": "the team", "kind": "core:team"}]
        assert v2._fts_rows(sdk, "event", "q") == [
            {"id": "ev-1", "content": "owner paused solar tier",
             "kind": "core:decision"}]

    def test_s3_render_carries_a_populated_kind_column(self, monkeypatch):
        """#4511 end-to-end: the S4 prompt's kind column carries the real kind.

        ``_render_search_results`` reads the ``kind`` OUTPUT key (populated from
        the callee's ``point_kind``), so a prior-kind regression is visible in
        the text the model actually receives — not merely in the row dicts."""
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class MockSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3, include_terminal=False, **_ignored):
                if entity_type == "object":
                    return [{"id": "obj-1", "content": "single-flash pipeline",
                             "point_kind": "core:plan"}]
                return []

        rendered = v2._render_search_results(
            v2.search_graph(MockSDK(), S2_FIXTURE, "STORY"))
        assert "EXISTING ENTITIES" in rendered
        assert "- obj-1 | single-flash pipeline | core:plan" in rendered

    def test_turn_echo_is_never_an_s3_prior(self, monkeypatch):
        """#2552/#4509: a capture's own turn echoes are transcript, not memory.

        On a fresh capture the session's turn Points (``{sid}_t{i}``) are the
        only content in the graph, so S3 used to return them as the
        link-before-create prior set: the extracted claim NOOP-folded onto its
        own transcript echo and never became a memory Point.

        FALSIFIER — value: the transfer argument passed to the callee. The
        prior set loses ``pt_real`` (and the caller-minted ``s1_t9`` survives
        only by accident) unless ``_fts_rows`` passes
        ``exclude_turn_echo_session="s1"`` on the point leg; the mock applies
        the REAL callee exclusion contract, so a dropped kwarg re-admits
        ``s1_t3``/``s1_t4``/``s1_t5`` and the assertion goes red. Reachable:
        the fixture carries three echo rows whose ids/markers the real
        predicate matches, plus two rows it must NOT match."""
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        from tortoise.retrieval import is_turn_echo_row

        class MockSDK:
            """Models the REAL ``tortoise_fts_query`` opt-in contract: the
            candidate window is filtered by ``exclude_turn_echo_session``
            before it is returned."""

            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                if entity_type != "point":
                    return []
                rows = [
                    {"id": "s1_t3", "content": "[user] the lease makes that "
                     "impossible no matter how we roll out",
                     "point_kind": "event"},
                    {"id": "s1_t4", "content": "[assistant] then we re-plan",
                     "point_kind": "event"},
                    # a role OUTSIDE the prefix allowlist — the production turn
                    # marker still identifies it as an echo
                    {"id": "s1_t5", "content": "[developer] custom role turn",
                     "point_kind": "event"},
                    # a caller-minted Point in the session's turn namespace, but
                    # NOT a turn — must survive the prior set
                    {"id": "s1_t9", "content": "the lease forbids it",
                     "point_kind": "statement"},
                    {"id": "pt_real", "content": "a real claim",
                     "point_kind": "statement"},
                ]
                if exclude_turn_echo_session:
                    rows = [r for r in rows if not is_turn_echo_row(
                        exclude_turn_echo_session, r)]
                return rows[:limit]

        res = v2.search_graph(MockSDK(), S2_FIXTURE, "STORY", session_id="s1")
        assert [p["id"] for p in res["points"]] == ["s1_t9", "pt_real"]

    def test_turn_echo_filter_is_anchored_not_shape_based(self):
        """The id leg is exactly ``^{session_id}_t\\d+$``, never a shape guess.

        #4509 moved the predicate to its canonical home
        (``retrieval.is_turn_echo_id``); the semantics are unchanged and the
        retrieval-layer exclusion the point leg now relies on is pinned here.
        ``create_point`` accepts explicit caller ids and ``retrieval.py``
        records the D3 decision that "the shape of an id is not evidence that a
        capture happened", so an unanchored ``_t\\d+$`` would silently drop a
        real, caller-minted memory Point from every prior set.

        FALSIFIER — value: the boolean identity. An anchored-``fullmatch``
        regression (``.match``/search, or ``isdigit``) flips at least one of
        the negative cases below; every one of those ids exists in the fixture."""
        from tortoise.retrieval import is_turn_echo_id
        # this capture's own echoes
        assert is_turn_echo_id("s1", "s1_t0")
        assert is_turn_echo_id("wp06_quarry_rollout",
                                "wp06_quarry_rollout_t8")
        # another session's turn is not ours to drop
        assert not is_turn_echo_id("s1", "s2_t8")
        # a session id that PREFIXES another's must not over-match
        assert not is_turn_echo_id("s1", "s10_t3")
        # caller-minted ids that merely LOOK like the shape — the class
        # tests/test_d3_session_identity.py documents as reachable
        assert not is_turn_echo_id("s1", "acme_t5")
        assert not is_turn_echo_id("s1", "note_t12")
        assert not is_turn_echo_id("s1", "pt_foo_t3")
        # exactly ``\d`` — NOT ``str.isdigit()``, which also accepts category-No
        # numerics (superscript 2, circled 1) for which ``\d`` is False
        assert not is_turn_echo_id("s1", "s1_t\u00b2")
        assert not is_turn_echo_id("s1", "s1_t\u2460")
        assert not is_turn_echo_id("s1", "s1_t")        # no digits
        assert not is_turn_echo_id("s1", "s1_t3\n")    # no trailing NL
        # content-addressed memory ids
        assert not is_turn_echo_id(
            "s1",
            "pt_e3f831d86cf073e2af58d9b542c5ca7be19ec7c114d307f675fce08b1672a8")
        # regex metacharacters in the session id are escaped, not interpreted
        assert is_turn_echo_id("s.1", "s.1_t2")
        assert not is_turn_echo_id("s.1", "sx1_t2")
        # no session named -> never drop (an unanchored match would be a guess)
        assert not is_turn_echo_id(None, "s1_t8")
        assert not is_turn_echo_id("", "s1_t8")
        assert not is_turn_echo_id("s1", None)

    def test_turn_echo_filter_requires_a_turn_marker(self):
        """Both legs must hold: a caller-minted Point carrying the session's
        turn-namespace id but no turn marker is NOT a turn echo (#4509 moved
        the predicate to ``retrieval.is_turn_echo_row``)."""
        from tortoise.retrieval import is_turn_echo_row
        assert is_turn_echo_row("s1", {"id": "s1_t3",
                                        "content": "[user] hello there"})
        # the production turn marker — covers a role outside the allowlist
        assert is_turn_echo_row(
            "s1", {"id": "s1_t5", "content": "[developer] custom role",
                   "point_kind": "event"})
        # same id, claim content and kind -> preserved
        assert not is_turn_echo_row(
            "s1", {"id": "s1_t3", "content": "the lease forbids it",
                   "point_kind": "statement"})
        # transcript content but another session's id -> preserved
        assert not is_turn_echo_row(
            "s1", {"id": "s2_t3", "content": "[user] hello"})
        assert not is_turn_echo_row(
            None, {"id": "s1_t3", "content": "[user] hello"})

    def test_turn_echo_id_agrees_with_the_graded_layer_pattern(self):
        """The id leg is the graded layer's ``_turn_id_pattern`` identity on every
        id WITHOUT a trailing newline — and deliberately STRICTER on the one that
        has one (``fullmatch`` is ``\\A…\\Z``; the runner's ``.match`` + ``$``
        accepts a single trailing newline). Both sides of that divergence are
        asserted so the difference is pinned and visible rather than latent."""
        from tests.eval.write_path.runner import _turn_id_pattern
        from tortoise.retrieval import is_turn_echo_id
        pat = _turn_id_pattern("s1")
        for pid in ("s1_t0", "s1_t12", "s2_t1", "s10_t1", "s1_t", "s1_tx",
                    "pt_ab_t3", "acme_t5"):
            assert is_turn_echo_id("s1", pid) == bool(pat.match(pid)), pid
        # the deliberate divergence: the runner's ``$`` accepts a trailing
        # newline, this predicate does not (stricter = a missed drop, never
        # memory loss)
        assert bool(pat.match("s1_t3\n")) is True
        assert is_turn_echo_id("s1", "s1_t3\n") is False

    def test_turn_echo_filter_is_point_only(self, monkeypatch):
        """An echo-shaped id on the event/entity legs is untouched — the
        exclusion is confined to ``entity_type == "point"`` (the legs the
        callee may be asked to filter).

        FALSIFIER — value: the ``exclude_turn_echo_session`` argument per leg.
        The mock models the callee contract and records the argument, so
        passing the session on the event/object legs (or dropping it on the
        point leg) flips the assertion. Reachable: the fixture carries
        echo-shaped rows on all three legs."""
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        from tortoise.retrieval import is_turn_echo_row

        class MockSDK:
            def __init__(self):
                self.seen = {}

            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                self.seen[entity_type] = exclude_turn_echo_session
                if entity_type == "point":
                    rows = [
                        {"id": "s1_t3", "content": "[user] owner paused",
                         "point_kind": "event"},
                        {"id": "pt_real", "content": "a real claim",
                         "point_kind": "statement"},
                    ]
                    if exclude_turn_echo_session:
                        rows = [r for r in rows if not is_turn_echo_row(
                            exclude_turn_echo_session, r)]
                    return rows[:limit]
                if entity_type == "event":
                    return [{"id": "s1_t3", "content": "[user] owner paused",
                             "point_kind": "core:decision"}]
                if entity_type in ("object", "subject"):
                    # echo-shaped id AND transcript content — still preserved on
                    # the entity leg, which carries no such exclusion
                    return [{"id": "s1_t4", "content": "[user] a named entity",
                             "point_kind": "core:plan"}]
                return []

        sdk = MockSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "The story. First para.",
                              session_id="s1")
        assert [e["id"] for e in res["events"]] == ["s1_t3"]
        assert [e["id"] for e in res["entities"]] == ["s1_t4"]
        assert [p["id"] for p in res["points"]] == ["pt_real"]
        # the session is named on the point leg ONLY
        assert sdk.seen.get("point") == "s1"
        assert all(v is None for k, v in sdk.seen.items() if k != "point"), \
            sdk.seen

    def test_point_leg_asks_for_exactly_its_declared_window(self, monkeypatch):
        """#4509: the fix REMOVED the caller-side over-fetch — no leg asks for
        more than the window it DECLARES.

        FALSIFIER — value: the ``limit`` each leg passes. A revert that
        reintroduced a hidden wider window (``limit + _PRIOR_OVERFETCH``) makes
        the per-leg assertion fail; reachable because the mock records the exact
        window on every leg.

        ⛔ #14691 made the point leg's DECLARED window its own constant
        (``_POINT_PRIOR_WINDOW``), because "is this CLAIM already here" is a
        near-duplicate SENTENCE search and a 3-row window returned the true
        prior in 3 of 30 measured cases (40 rows: 19 of 30), and gave the
        entity legs their own ``_ENTITY_PRIOR_WINDOW`` so an existing
        Subject/Object is recalled rather than re-created. That is a declared
        leg window, not the deleted over-fetch: the event leg still asks for
        the caller's ``limit``, and each claim/entity leg asks for exactly its
        constant. The NAME says "declared window" for that reason — asking for
        40 or 10 is no longer "exactly limit".

        SCOPE — what this pins and what it does NOT: the RELATION is pinned (the
        point leg's window IS ``_POINT_PRIOR_WINDOW``, the entity legs' is
        ``_ENTITY_PRIOR_WINDOW``, the event leg's is the caller's ``limit``);
        the VALUE is pinned separately by the tripwires below, so a silent
        change of the shipped numbers is a deliberate edit.
        """
        # Tripwire: the shipped numbers are product decisions, so moving them
        # must be a visible edit to these lines, not a side effect of a refactor.
        assert v2._POINT_PRIOR_WINDOW == 40
        assert v2._ENTITY_PRIOR_WINDOW == 10
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class MockSDK:
            def __init__(self):
                self.asked = []

            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                self.asked.append((entity_type, limit, exclude_turn_echo_session))
                return []

        sdk = MockSDK()
        v2.search_graph(sdk, S2_FIXTURE, "STORY", session_id="s1")
        assert sdk.asked, "no queries ran"
        by_leg: dict[str, set[int]] = {}
        for leg, win, _s in sdk.asked:
            by_leg.setdefault(leg, set()).add(win)
        assert by_leg.get("point") == {v2._POINT_PRIOR_WINDOW}, sdk.asked
        for leg in ("object", "subject"):
            assert by_leg.get(leg) in (None, {v2._ENTITY_PRIOR_WINDOW}), sdk.asked
        assert by_leg.get("event") in (None, {3}), sdk.asked
        assert sdk.asked and all(
            (s == "s1") if t == "point" else (s is None)
            for t, _win, s in sdk.asked), sdk.asked

    def test_no_session_sends_the_pre_4509_call_shape(self):
        """A caller that cannot name its capture session must keep the exact
        pre-#4509 call shape — no exclusion argument at all, so an SDK whose
        signature predates #4509 still works.

        FALSIFIER — value: presence of the keyword. The strict mock below
        raises ``TypeError`` on ANY unexpected keyword, so an unconditional
        ``exclude_turn_echo_session=None`` (sent even with no session) turns
        this test red. Reachable: both calls below omit ``session_id``.

        The mock carries the SDK's other CURRENT private kwargs
        (``_record_reads`` from #7983, ``_valid_time_rerank=False`` from
        #8487) because those are sent unconditionally by design — they are
        this repo's own SDK parameters, not a compatibility window, and the
        falsifier here is the echo kwarg alone. Leaving them out of the mock
        would turn this test into a tripwire on every future private kwarg
        instead of on the one behaviour it names."""
        class StrictMockSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False, _record_reads=True,
                                   _valid_time_rerank=True):
                return []

        sdk = StrictMockSDK()
        assert v2._fts_rows(sdk, "point", "q", limit=3) == []
        assert v2._fts_rows(sdk, "object", "q", limit=3) == []

    def test_turn_echo_drop_never_exceeds_the_limit(self, monkeypatch):
        """NO SINGLE QUERY's contribution exceeds the leg's DECLARED window — the
        callee truncates to the requested window and the extractor adds no rows.

        ⛔ The bound is PER QUERY, not on the union, and the difference is the
        whole safety case of #14691: ``search_graph`` returns
        ``list(results["points"].values())`` — the UNION of every query — and
        ``classify_consolidation`` reads exactly that. Saying "the prior set is
        never wider than the window" would be false for the union and would let a
        later lane believe the classifier is capped at 40 rows when it is not.

        ⛔ #14691: the point leg declares ``_POINT_PRIOR_WINDOW`` (#4509's own
        deferred lever). The bound this pins is unchanged in kind — the extractor
        still adds nothing of its own.

        FALSIFIER — value: the mock deliberately IGNORES ``limit`` and offers
        MORE rows than the window (``2 × _POINT_PRIOR_WINDOW``, so the fixture is
        never a CEILING on the constant), and gives each query DISTINCT ids, so
        the union cannot collapse onto one window. Each query must contribute
        exactly the window and no more; a caller-side over-fetch, or an
        implementation that kept every row the SDK returned, yields ``2 ×`` the
        window per query and fails.
        """
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class MockSDK:
            def __init__(self) -> None:
                self.point_queries = 0

            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                if entity_type != "point":
                    return []
                self.point_queries += 1
                # ⛔ NO ``rows[:limit]`` here: the callee's own truncation must
                # not mask the extractor's — and the offer scales with the
                # window, so the fixture is never a CEILING on the constant.
                # Ids are DISTINCT per query so the union is a real union.
                return [{"id": f"pt_{self.point_queries}_{i}",
                         "content": f"claim {i}", "point_kind": "statement"}
                        for i in range(v2._POINT_PRIOR_WINDOW * 2)]

        sdk = MockSDK()
        res = v2.search_graph(sdk, S2_FIXTURE, "STORY", session_id="s1")
        assert sdk.point_queries >= 1, "no point query ran"
        # Per query the cut is the declared window; the UNION is that × the
        # queries that ran — unbounded, which is what the classifier reads.
        assert len(res["points"]) == v2._POINT_PRIOR_WINDOW * sdk.point_queries

    def test_point_render_is_round_robin_across_the_queries(self, monkeypatch):
        """#14691 round 3 — the S4 prompt's points section is a SHARE of every
        point query, not the first query's fill.

        FALSIFIER — value: which row ids appear in ``_render_search_results``'s
        EXISTING POINTS block. The union is query-major and each query now offers
        a 40-row window, so a prefix slice (``points[:40]``) renders only the
        first query's rows; the round-robin renders rows from both.

        Non-vacuity for the SEARCH side too: ``point_query_groups`` is the
        metadata the render walks, and it did not exist before this fix, so a
        revert makes the key absent rather than silently wrong. The union itself
        is asserted to stay query-major — the classifier reads that list, and
        reordering it to serve the render would move fold decisions.
        """
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class MockSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                if entity_type != "point":
                    return []
                tag = "a" if "alpha" in query else "b"
                return [{"id": f"{tag}_{i}", "content": f"{tag} claim {i}",
                         "point_kind": "statement"} for i in range(limit)]

        embed = {"entities": [], "events": [], "points": [
            {"content": "alpha claim", "pointKind": "statement"},
            {"content": "beta claim", "pointKind": "statement"},
        ]}
        res = v2.search_graph(MockSDK(), embed, ".", session_id="s1")
        assert [len(g) for g in res["point_query_groups"]] == [
            v2._POINT_PRIOR_WINDOW, v2._POINT_PRIOR_WINDOW], res["point_query_groups"]
        # the union is UNCHANGED: still query-major, so no fold decision moves.
        assert [p["id"] for p in res["points"][:2]] == ["a_0", "a_1"]
        rendered = v2._render_search_results(res)
        assert "- a_0 |" in rendered and "- b_0 |" in rendered, rendered
        assert rendered.count("- a_") == 20, rendered.count("- a_")
        assert rendered.count("- b_") == 20, rendered.count("- b_")

    def test_render_shows_rows_that_are_in_no_group(self):
        """#14691 round 3 — the render never refuses to show rows it HAS.

        ``_round_robin_points`` walks ``point_query_groups``, so a row that is in
        ``points`` but in no group, or in an EMPTY group list, would be dropped by
        the walk. That is reachable: ``_render_search_results`` is reached from
        ``render_s4_prompt``, whose ``search`` is caller-supplied, not only from
        ``search_graph``'s two-together construction. The remainder sweep is what
        makes the docstring true for every shape.

        FALSIFIER — value: whether the ungrouped ids appear in the rendered text.
        Delete the sweep and both assertions fail; nothing else in the suite covers
        it, because the no-metadata fallback returns before the walk and the
        full-round-robin case has no ungrouped rows.
        """
        points = [{"id": f"p{i}", "content": f"claim {i}", "kind": "statement"}
                  for i in range(4)]
        # a PARTIAL grouping: p2/p3 are in no group at all
        rendered = v2._render_search_results(
            {"points": points, "entities": [], "events": [],
             "point_query_groups": [["p0", "p1"], []]})
        for pid in ("p0", "p1", "p2", "p3"):
            assert f"- {pid} |" in rendered, (pid, rendered)
        # an EMPTY group list is not "no metadata": the walk finds nothing and
        # the sweep must still show every row
        rendered = v2._render_search_results(
            {"points": points, "entities": [], "events": [],
             "point_query_groups": [[], []]})
        for pid in ("p0", "p1", "p2", "p3"):
            assert f"- {pid} |" in rendered, (pid, rendered)
        # and a grouped row must not be repeated by the sweep
        assert rendered.count("- p0 |") == 1, rendered

    def test_render_without_group_metadata_keeps_its_prefix(self):
        """A caller-built search dict (a tool call, a test, an older shape) has
        no ``point_query_groups``; the render must still show its rows rather
        than refusing everything it was given."""
        search = {"mode": "graph", "degraded": False, "reason": None,
                  "entities": [], "events": [],
                  "points": [{"id": f"p{i}", "content": f"claim {i}"}
                             for i in range(45)]}
        rendered = v2._render_search_results(search)
        assert "- p0 |" in rendered and "- p39 |" in rendered
        assert "- p40 |" not in rendered

    def test_echo_ranked_above_the_prior_is_dropped_before_the_window(
            self, monkeypatch):
        """The echo exclusion applies BEFORE the cut, so the real prior survives
        the point leg's window.

        FALSIFIER — value: whether ``s1_t0`` (the echo, ranked first) is still in
        the returned priors. Dropping the ``exclude_turn_echo_session`` kwarg
        leaves it in and the assertion fails.

        ⛔ #14691: ``limit=1`` no longer reaches the point leg — it reads
        ``_POINT_PRIOR_WINDOW`` (40), so this pins the exclusion ORDER, not a
        single-slot window (there is no single slot any more; the older title
        outlived the mechanism it described).
        """
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        from tortoise.retrieval import is_turn_echo_row

        class MockSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3,
                                   include_terminal=False,
                                   exclude_turn_echo_session=None, **_ignored):
                if entity_type != "point":
                    return []
                rows = [{"id": "s1_t0", "content": "[user] hi",
                         "point_kind": "event"},
                        {"id": "pt_real", "content": "a real claim",
                         "point_kind": "statement"}]
                if exclude_turn_echo_session:
                    rows = [r for r in rows if not is_turn_echo_row(
                        exclude_turn_echo_session, r)]
                return rows[:limit]

        res = v2.search_graph(MockSDK(), S2_FIXTURE, "STORY", limit=1,
                              session_id="s1")
        assert [p["id"] for p in res["points"]] == ["pt_real"]

    def test_extract_session_forwards_the_session_id_to_the_prior_search(
            self, monkeypatch):
        """The filter is inert unless ``extract_session_v2`` hands its session
        id to ``search_graph`` — the wiring that activates #2552's fix. Pinned
        because dropping that kwarg re-introduces the bug with the suite green."""
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")
        seen = {}

        class _ReachedS3(Exception):
            pass

        def _fake_search_graph(sdk, embed_list, story, **kw):
            seen.update(kw)
            raise _ReachedS3()

        monkeypatch.setattr(v2, "search_graph", _fake_search_graph)
        conv = [{"role": "user", "content": "we should ship the cache"},
                {"role": "assistant", "content": "agreed"}]
        with pytest.raises(_ReachedS3):
            v2.extract_session_v2(MockModel([]), conv, session_id="sess-42")
        assert seen.get("session_id") == "sess-42"

    def test_capture_extraction_anchor_is_the_turn_id_session(self, monkeypatch):
        """The session id the EXTRACTOR is handed is the same one the capture
        minted the turn ids from (``f"{session_id}_t{i}"``) — the identity the
        S3 filter anchors on. Pinned at the sdk seam, because the tests above can
        only see the id the extractor is given, not where it came from: rewriting
        ``sdk._extract_session_v2``'s forward to ``session_id=None`` leaves them
        all green while the filter becomes a no-op on the real capture path."""
        import tortoise.extractor_v2 as ev2
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        seen = {}

        class _ReachedExtractor(Exception):
            pass

        def _recorder(model, conversation, **kw):
            seen.update(kw)
            raise _ReachedExtractor()

        monkeypatch.setattr(ev2, "extract_session_v2", _recorder)
        from tortoise.sdk import TortoiseSDK
        sdk = object.__new__(TortoiseSDK)  # the request path needs no graph
        with pytest.raises(_ReachedExtractor):
            sdk._extract_session_v2([{"role": "user", "content": "hi"}],
                                    "sess-7", "2026-01-01T00:00:00Z")
        # the extraction anchor and the turn-id prefix are ONE identity
        from tortoise.retrieval import is_turn_echo_id
        assert seen.get("session_id") == "sess-7"
        assert is_turn_echo_id(seen["session_id"],
                               f"{seen['session_id']}_t0")

    def test_degrades_on_backend_error(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/g")

        class BoomSDK:
            def _tortoise_fts_query(self, query, *, entity_type, limit=3, include_terminal=False, **_ignored):
                raise ConnectionError("graph unreachable")

        res = v2.search_graph(BoomSDK(), S2_FIXTURE, "STORY")
        assert res["degraded"] is True
        assert "graph unreachable" in (res["reason"] or "")
        assert res["queries_run"] == 1  # first query attempted, then aborted


# ── S5 embed execution ─────────────────────────────────────────────────────

@pytest.mark.parametrize("stage", ["resolution", "emission"])
def test_event_mentions_survive_malformed_batch(stage):
    invalid = [1, {"Ada": True}, "Ada", b"Ada", None, {"Ada"}]
    events = [
        {"content": f"Invalid {i}", "about_entities": value} for i, value in enumerate(invalid)
    ]
    events.extend(
        [
            {"content": "Mixed", "about_entities": ["Ada", ["Bob"], {}, None, 2, "", "  ", "Eve"]},
            {"content": "Tuple", "about_entities": ("Ada",)},
            {"content": "Valid", "about_entities": ["Eve", "Ada"]},
        ]
    )
    batch = {"events": events, "points": []}
    if stage == "resolution":
        result = v2._apply_entity_resolution(batch, {"Ada": {"name": "Ada Lovelace"}})
        name = "Ada Lovelace"
    else:
        result = v2.execute_embed(batch, {}, session_id="synthetic")["payload"]
        name = "Ada"

    assert {e["content"]: e["about_entities"] for e in result["events"]} == {
        **{f"Invalid {i}": [] for i in range(len(invalid))},
        "Mixed": [name, "Eve"],
        "Tuple": [name],
        "Valid": ["Eve", name],
    }


class TestS5:
    def test_dependency_order_and_layer1(self):
        result = v2.execute_embed(S2_FIXTURE, {}, session_id="s1",
                                  story_arc="arc", summary="sum")
        payload = result["payload"]
        ids = {p["id"] for p in payload["points"]} | {e["id"] for e in payload["events"]}
        for op in payload["operators"]:
            assert op["src"] in ids and op["dst"] in ids, op
            if op["op_type"] == "MITIGATES":
                assert op["target"]["src"] in ids
                assert op["target"]["dst"] in ids
        assert payload["schema_version"] == "1"
        assert payload["client_commit_id"], "replay-safe id must be computed"
        assert payload["story_arc"] == "arc"
        assert payload["telemetry"]["counts"]["kept"] == len(payload["points"])

    def test_payload_passes_layer1(self):
        """The S5 payload is the POST /v1/sessions/commit body — it must pass
        the server-side Layer-1 gate (400/422 class)."""
        from tortoise.commit_schema import validate_payload_dict
        result = v2.execute_embed(S2_FIXTURE, {}, session_id="s1",
                                  story_arc="arc", summary="sum")
        l1, _model = validate_payload_dict(result["payload"])
        assert l1.ok, l1.errors

    def test_entities_dedup_and_validate(self):
        dup = json.loads(json.dumps(S2_FIXTURE))
        dup["entities"].append({"name": "single-flash pipeline",
                                "kind": "core:plan", "lifecycle": "created",
                                "supersedes": None, "note": None})
        result = v2.execute_embed(dup, {}, session_id="s1")
        names = [e["name"] for e in result["payload"]["entities"]]
        assert names.count("single-flash pipeline") == 1

    def test_link_before_create_existing_entity(self):
        search = {"entities": [{"id": "obj-9", "name": "cleaning-pass tier",
                                "kind": "core:plan"}], "points": [], "events": []}
        result = v2.execute_embed(S2_FIXTURE, search, session_id="s1")
        notes = result["link_before_create"]
        entity_note = next(n for n in notes
                           if "cleaning-pass tier" in n["searched_for"])
        assert entity_note["found"] is True
        assert "obj-9" in entity_note["note"]

    def test_payload_carries_supersessions_and_commit_id_agrees(self):
        """E5 DD-3/DD-4: execute_embed emits payload["supersessions"] with
        point-level records (pt_ refs) and includes them in client_commit_id
        — site-1 (execute_embed) == site-2 (_post_commit recompute shape).
        Today execute_embed omits supersessions from the id → the hosted
        path 422s (commit_id_mismatch) on any payload with supersessions.
        """
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_old", "content": "gym at 6pm",
                              "kind": "statement"}]}
        embed = {"points": [{"content": "gym at 5pm", "pointKind": "statement",
                             "about_entities": ["gym"]}]}
        result = v2.execute_embed(embed, search, session_id="s1")
        payload = result["payload"]
        assert payload["supersessions"] == result["supersessions"]
        from tortoise.commit_schema import compute_client_commit_id
        recomputed = compute_client_commit_id(
            payload["session_id"], payload["points"], payload["entities"],
            payload["operators"], payload["summary"], payload["story_arc"],
            payload.get("events", []), payload.get("supersessions", []))
        assert payload["client_commit_id"] == recomputed
        pts = [s for s in payload["supersessions"]
               if s["superseded"].startswith("pt_")]
        assert pts, "point-level supersession record must ride the payload"
        assert pts[0]["supersedes_by"].startswith("pt_")
        assert payload["points"][0]["reason"] == "REVISES"

    def test_client_commit_id_empty_supersessions_backward_compat(self):
        """pre-#1350 id stability: a payload with EMPTY supersessions keeps
        its pre-#1350 client_commit_id (canonical omits the empty key)."""
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_same", "content": "gym at 6pm",
                              "kind": "statement"}]}
        embed = {"points": [{"content": "gym at 6pm", "pointKind": "statement",
                             "about_entities": []}]}
        result = v2.execute_embed(embed, search, session_id="s1")
        payload = result["payload"]
        from tortoise.commit_schema import compute_client_commit_id
        no_supersessions = compute_client_commit_id(
            payload["session_id"], payload["points"], payload["entities"],
            payload["operators"], payload["summary"], payload["story_arc"],
            payload.get("events", []))
        assert payload["client_commit_id"] == no_supersessions
        assert payload.get("supersessions") == []

    def test_point_supersession_revises(self):
        """E7 (D1): a later-session VALUE change for the same entity+attribute
        (length-guarded overlap >= REVISES_MIN_OVERLAP) is UPDATE — the
        payload point rides reason REVISES + a point-level supersession
        record (the E5 machinery, unchanged). A same-VALUE re-wording is
        NOOP (E2E-11 MECE boundary), never REVISES — covered in the
        consolidation tests."""
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_old", "content": "gym at 6pm",
                              "kind": "statement"}]}
        embed = {"points": [{"content": "gym at 5pm",
                             "pointKind": "statement",
                             "about_entities": ["gym"]}]}
        result = v2.execute_embed(embed, search, session_id="s1")
        pts = result["payload"]["points"]
        assert pts[0]["reason"] == "REVISES"
        assert pts[0]["id"] != "pt_old"     # new content-addressed id
        ss = [s for s in result["supersessions"] if s["superseded"] == "pt_old"]
        assert ss, "point-level supersession record must ride the payload"
        assert result["stats"]["points"] == 1

    def test_exact_point_match_dedups(self):
        content = "single-flash with granularity is the working path"
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt-same", "content": content,
                              "kind": "statement"}]}
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = [{"content": content, "pointKind": "statement",
                            "about_entities": []}]
        result = v2.execute_embed(embed, search, session_id="s1")
        # E7 (D1/D4): identical content → NOOP(identical) — NO payload point;
        # the prior id + session ref ride the RESULT-level noops record
        # (the E2E-11 MECE boundary: identical-value re-assertion → NOOP).
        assert len(result["noops"]) == 1
        noop = result["noops"][0]
        assert noop["point_id"] == "pt-same"
        assert noop["reason"] == "identical"
        assert noop["session_ref"] == "s1"
        assert all(p["content"] != content
                   for p in result["payload"]["points"])
        assert result["stats"]["noops"] == 1

    def test_minted_kind_repair(self):
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["entities"].append({"name": "worktree", "kind": "worktree",
                                  "lifecycle": "created", "supersedes": None,
                                  "note": None})
        result = v2.execute_embed(embed, {}, session_id="s1")
        e = next(e for e in result["payload"]["entities"] if e["name"] == "worktree")
        assert e["kind"] == "core:other"
        assert any("worktree" in w for w in result["warnings"])
        assert any("worktree" in m for m in result["minted_kinds"])

    def test_events_default_to_session_date(self):
        """T5 (#1533): events in a dated session always get started_at —
        explicit startedAt preserved, else the session date; junk dropped
        with a warning; undated sessions write no started_at key."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["events"] = [
            {"content": "we decided X", "eventKind": "core:decision",
             "about_entities": []},
            {"content": "we decided Y", "eventKind": "core:decision",
             "about_entities": [], "startedAt": "2026-07-01"},
            {"content": "we decided Z", "eventKind": "core:decision",
             "about_entities": [], "startedAt": "soon"},
        ]
        dated = v2.execute_embed(embed, {}, session_id="s1",
                                 session_date="2026-08-01")
        evs = {e["content"]: e for e in dated["payload"]["events"]}
        assert evs["we decided X"]["started_at"] == "2026-08-01"
        assert evs["we decided Y"]["started_at"] == "2026-07-01"
        assert "started_at" not in evs["we decided Z"]
        assert any("not a valid ISO date" in w for w in dated["warnings"])
        # undated session: no default, explicit startedAt still honored
        undated = v2.execute_embed(embed, {}, session_id="s1")
        evs_u = {e["content"]: e for e in undated["payload"]["events"]}
        assert "started_at" not in evs_u["we decided X"]
        assert evs_u["we decided Y"]["started_at"] == "2026-07-01"
        assert "started_at" not in evs_u["we decided Z"]

    def test_points_carry_when(self):
        """T4 (#1533): points carry `when` ONLY when the model anchored a
        valid ISO date; junk dropped with a warning; timeless points get no
        key."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = [
            {"content": "we adopted the new strategy on 2026-08-01",
             "pointKind": "statement", "about_entities": [],
             "when": "2026-08-01"},
            {"content": "timeless durable belief", "pointKind": "statement",
             "about_entities": [], "when": None},
            {"content": "junk dated point", "pointKind": "statement",
             "about_entities": [], "when": "next tuesday"},
            {"content": "over-long dated point", "pointKind": "statement",
             "about_entities": [], "when": "2026-08-01T10:00:00.000000+05:30 (India Standard Time)"},
        ]
        result = v2.execute_embed(embed, {}, session_id="s1")
        pts = {p["content"]: p for p in result["payload"]["points"]}
        assert pts["we adopted the new strategy on 2026-08-01"]["when"] == "2026-08-01"
        assert "when" not in pts["timeless durable belief"]
        assert "when" not in pts["junk dated point"]
        # over-long ISO-prefixed values (> commit_schema max_length=40) are
        # dropped at the gate — they must NOT sink the whole payload at
        # Layer-1 (code-review fix)
        assert "when" not in pts["over-long dated point"]
        assert any("not a valid ISO date" in w for w in result["warnings"])
        # undated session → dated payload points still validated when anchored
        undated = v2.execute_embed(embed, {}, session_id="s1")
        pts_u = {p["content"]: p for p in undated["payload"]["points"]}
        assert pts_u["we adopted the new strategy on 2026-08-01"]["when"] == "2026-08-01"

    def test_mitigates_strength_clamped(self):
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"][1]["strength"] = 0.9
        result = v2.execute_embed(embed, {}, session_id="s1")
        op = result["payload"]["operators"][1]
        assert op["strength"] == 0.5
        assert any("0.10, 0.50" in w for w in result["warnings"])

    def test_mitigates_non_numeric_strength_defaults(self):
        """Review fix: float('high') must not crash S5 (never-block)."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"][1]["strength"] = "high"
        result = v2.execute_embed(embed, {}, session_id="s1")
        op = result["payload"]["operators"][1]
        assert op["strength"] == 0.3
        assert any("not numeric" in w for w in result["warnings"])

    def test_mitigates_before_target_impr_order_independent(self):
        """Review fix: MITIGATES may precede its target IMPL in the model
        output — two-pass processing must keep it."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        imp = embed["operators"][0]
        mit = embed["operators"][1]
        embed["operators"] = [mit, imp]  # MITIGATES first, IMPL second
        result = v2.execute_embed(embed, {}, session_id="s1")
        types = [o["op_type"] for o in result["payload"]["operators"]]
        assert "MITIGATES" in types
        assert not any("target edge not emitted" in w for w in result["warnings"])

    @staticmethod
    def _assert_target_refusal(result, causes, source_texts):
        # A target endpoint mint can also mention MITIGATES. Only the refusal
        # explains why the objection was lost, and must not repeat the input.
        refusals = [w.casefold() for w in result["warnings"] if "MITIGATES" in w
                    and any(word in w.casefold() for word in
                            ("dropped", "refused", "rejected", "unresolved", "declined"))]
        assert any(cause in w for cause in causes for w in refusals), result["warnings"]
        assert not any(text.casefold() in w for text in source_texts for w in refusals)

    def test_mitigates_cannot_replace_a_declined_nand_or_attach_to_independent_support(self):
        """#16261: the veto leaves the evidence and an independent argument intact."""
        from tortoise.commit_schema import validate_payload_dict

        minutes = "The signed minutes record a unanimous vote for renewal."
        approval = "The board approved the lease renewal."
        recording = "The recording of the vote is incomplete."
        correction = "The clerk may have issued corrected minutes."
        claims = (minutes, approval, recording, correction)
        edus = [{"index": i, "role": "user", "text": text} for i, text in enumerate(claims)]
        points = [{"content": text, "pointKind": "statement", "quote": text} for text in claims]
        nand = {"src": minutes, "dst": approval, "op_type": "NAND"}
        support = {**nand, "op_type": "IMPL"}
        refused = {"src": recording, "dst": approval, "op_type": "MITIGATES",
                   "target_edge": nand, "strength": 0.5}
        genuine = {"src": correction, "dst": approval, "op_type": "MITIGATES",
                   "target": support, "strength": 0.1}
        verdict = {"a": minutes, "b": approval, "verdict": "neutral"}
        baseline = v2.execute_embed({"points": points}, RESOLVED_SEARCH,
                                    session_id="lease", edus=edus)["payload"]
        ids = {p["content"]: p["id"] for p in baseline["points"]}

        for rows, expected in (
            ([nand, refused], []),
            ([support, nand, refused], ["IMPL"]),
            ([support, nand, refused, genuine], ["IMPL", "MITIGATES"]),
            ([genuine, refused, nand, support], ["IMPL", "MITIGATES"]),
            ([refused, nand, genuine], ["IMPL", "MITIGATES"]),  # #2552
        ):
            batch = {"points": points, "operators": rows}
            veto_warnings: list[str] = []
            v2._veto_declared_nand_rows(batch, [verdict], veto_warnings.append)
            result = v2.execute_embed(batch, RESOLVED_SEARCH, session_id="lease", edus=edus)
            payload = result["payload"]
            operators = payload["operators"]
            assert sorted(o["op_type"] for o in operators) == expected
            assert result["stats"]["operators"] == len(expected)
            assert payload["provenance_refs"] == baseline["provenance_refs"]
            assert sorted((p["source_turn_id"], p["id"], p["content"], p["quote"])
                          for p in payload["points"]) == [
                (i, ids[t], t, t) for i, t in enumerate(claims)]
            for op in operators:
                if op["op_type"] == "IMPL":
                    assert (op["src"], op["dst"]) == (ids[minutes], ids[approval])
                else:
                    assert (op["src"], op["dst"], op["strength"]) == (
                        ids[correction], ids[approval], 0.1)
                    assert op["target"] == {"src": ids[minutes], "dst": ids[approval],
                                            "op_type": "IMPL"}
            self._assert_target_refusal(result, ("nand",), claims)
            validation, _ = validate_payload_dict(payload)
            assert validation.ok, validation.errors

    def test_mitigates_respects_the_ordered_target_and_only_defaults_an_omitted_kind(self):
        """#16261: neither a different mechanism nor its reverse is the requested bridge."""
        a, b, reason = "A permit is required.", "The site can open.", "An exemption may apply."
        points = [{"content": text, "pointKind": "statement"} for text in (a, b, reason)]
        pair = {"src": a, "dst": b}
        impl = {**pair, "op_type": "IMPL"}
        coherence = {**pair, "op_type": "coherence"}
        nand = {**pair, "op_type": "NAND"}
        attack = {"src": reason, "dst": b, "op_type": "MITIGATES", "strength": 0.3}

        orphan = "Unstated condition."
        invalid = ("invalid", "unsupported", "unknown", "malformed")
        for existing, target, causes in (
            ([], nand, ("nand",)), ([], coherence, ("coherence",)),
            ([coherence], nand, ("nand",)), ([impl], coherence, ("coherence",)),
            ([coherence], impl, ("impl",)), ([nand], nand, ("nand",)),
            ([{**nand, "src": b, "dst": a}], nand, ("nand",)),
            ([{**coherence, "src": b, "dst": a}], coherence, ("coherence",)),
            ([], {**pair, "op_type": ""}, invalid), ([], {**pair, "op_type": None}, invalid),
            ([], {**pair, "op_type": "unknown"}, invalid), ([], {**nand, "src": orphan}, ("nand",)),
            ([impl], {**pair, "op_type": reason}, invalid), ([], reason, invalid),
            ([], {**impl, "src": ""}, ("not emitted", "missing", "endpoint")),
            ([], {**impl, "src": b}, ("not emitted", "self", "endpoint")),
        ):
            batch = {"points": points, "operators": [{**attack, "target": target}, *existing]}
            result = v2.execute_embed(batch, RESOLVED_SEARCH, session_id="permit")
            payload = result["payload"]
            ids = {p["content"]: p["id"] for p in payload["points"]}
            assert set(ids) == {a, b, reason}
            assert [(o["src"], o["dst"], o["op_type"]) for o in payload["operators"]] == [
                (ids[e["src"]], ids[e["dst"]], e["op_type"]) for e in existing]
            self._assert_target_refusal(result, causes, (a, b, reason, orphan))

        for existing, target, kind in (
            ([], pair, "IMPL"), ([coherence], pair, "coherence"),
            ([coherence], {**pair, "op_type": "COHERENCE"}, "coherence"),
            ([impl, coherence], {**pair, "op_type": "impl"}, "IMPL"),
        ):
            batch = {"points": points, "operators": [*existing, {**attack, "target_edge": target}]}
            payload = v2.execute_embed(batch, RESOLVED_SEARCH, session_id="permit")["payload"]
            ids = {p["content"]: p["id"] for p in payload["points"]}
            assert sorted((o["src"], o["dst"], o["op_type"]) for o in payload["operators"]
                          if o["op_type"] != "MITIGATES") == sorted(
                (ids[a], ids[b], e["op_type"]) for e in existing or [impl])
            mit, = (o for o in payload["operators"] if o["op_type"] == "MITIGATES")
            assert (mit["src"], mit["dst"]) == (ids[reason], ids[b])
            assert mit["target"] == {"src": ids[a], "dst": ids[b], "op_type": kind}

    def test_mitigates_retry_keeps_the_genuine_objection_when_both_share_a_held_source(
            self, tmp_path):
        """#16261: after identity resolves, a refused objection cannot displace the real one."""
        from tortoise.identity_hold import HoldStore

        a, b, reason = "The permit was signed.", "Opening is authorized.", "The copy may be stale."
        points = [{"content": text, "pointKind": "statement"} for text in (a, b)]
        pair = {"src": a, "dst": b}
        objection = {"src": reason, "dst": b, "op_type": "MITIGATES"}
        refused = {**objection, "target_edge": {**pair, "op_type": "NAND"}, "strength": 0.5}
        genuine = {**objection, "target": {**pair, "op_type": "impl"}, "strength": 0.1}
        implicit = {**objection, "target": pair, "strength": 0.1}
        for i, rows in enumerate(([refused, genuine], [genuine, refused],
                                  [refused, implicit], [implicit, refused])):
            store = HoldStore(tmp_path / f"hold-{i}.jsonl")
            first = v2.execute_embed({"points": points, "operators": rows}, {},
                                     session_id="held", hold_store=store)
            assert not first["payload"]["operators"] and store.pending()
            retry = v2.execute_embed({"points": points, "operators": []}, RESOLVED_SEARCH,
                                     session_id="retry", hold_store=store)
            payload = retry["payload"]
            ids = {p["content"]: p["id"] for p in payload["points"]}
            operators = payload["operators"]
            assert sorted(o["op_type"] for o in operators) == ["IMPL", "MITIGATES"]
            support = next(o for o in operators if o["op_type"] == "IMPL")
            assert (support["src"], support["dst"]) == (ids[a], ids[b])
            mit = next(o for o in operators if o["op_type"] == "MITIGATES")
            assert (mit["src"], mit["dst"], mit["strength"]) == (ids[reason], ids[b], 0.1)
            assert mit["target"] == {"src": ids[a], "dst": ids[b], "op_type": "IMPL"}
            self._assert_target_refusal(retry, ("nand",), (a, b, reason))
            assert not store.pending()

    def test_merge_embed_lists_preserves_distinct_mitigates_target_kinds_and_aliases(self):
        """#16261: merge_embed_lists handles target/target_edge and keeps omitted,
        invalid, NAND, IMPL, and coherence targets distinct regardless of order."""
        a, b, reason = "Claim A supports the proposal.", "The proposal proceeds.", "A caveat applies."
        base = {"entities": [], "events": [], "points": [], "chain_notes": [], "link_before_create": []}
        base_mit = {"src": reason, "dst": b, "op_type": "MITIGATES"}
        pair = {"src": a, "dst": b}

        for left_target, right_target, left_key, right_key in (
            ({**pair, "op_type": "impl"}, {**pair, "op_type": "NAND"}, "target", "target_edge"),
            (pair, {**pair, "op_type": ""}, "target", "target"),
            ({**pair, "op_type": "IMPL"}, {**pair, "op_type": "coherence"}, "target", "target"),
            ({**pair, "op_type": "IMPL"}, "malformed-string-target", "target", "target"),
        ):
            op_l = {**base_mit, left_key: left_target, "strength": 0.1}
            op_r = {**base_mit, right_key: right_target, "strength": 0.5}
            for s2_op, s4_op in ((op_l, op_r), (op_r, op_l)):
                merged = v2.merge_embed_lists(
                    {**base, "operators": [s2_op]},
                    {**base, "operators": [s4_op]},
                )
                assert len(merged["operators"]) == 2, (s2_op, s4_op, merged["operators"])

        # Equivalent valid target spellings fold, with S4 taking precedence.
        merged_eq = v2.merge_embed_lists(
            {**base, "operators": [{**base_mit, "target": {**pair, "op_type": "IMPL"}, "strength": 0.1}]},
            {**base, "operators": [{**base_mit, "target_edge": {**pair, "op_type": "impl"}, "strength": 0.3}]},
        )
        assert len(merged_eq["operators"]) == 1, merged_eq["operators"]
        assert merged_eq["operators"][0]["strength"] == 0.3

    def test_mitigates_held_nested_target_endpoint_never_revives_standalone_on_retry(
            self, tmp_path):
        """#16261: a held target endpoint preserves the full MITIGATES operator on
        drain and a held NAND target endpoint never revives as a standalone IMPL/NAND."""
        from tortoise.identity_hold import HoldStore

        a = "The site safety checklist is signed."
        b = "The warehouse may reopen."
        reason = "The checklist date is illegible."
        points = [{"content": a, "pointKind": "statement"},
                  {"content": reason, "pointKind": "statement"}]
        impl_mit = {"src": reason, "dst": a, "op_type": "MITIGATES",
                    "target": {"src": a, "dst": b, "op_type": "IMPL"}, "strength": 0.1}
        nand_mit = {"src": reason, "dst": a, "op_type": "MITIGATES",
                    "target_edge": {"src": a, "dst": b, "op_type": "NAND"}, "strength": 0.5}

        # Valid held nested endpoint drains as IMPL + MITIGATES (not lost/dropped).
        store_ok = HoldStore(tmp_path / "hold-valid-target.jsonl")
        first_ok = v2.execute_embed({"points": points, "operators": [impl_mit]}, {},
                                    session_id="held-t1", hold_store=store_ok)
        assert not first_ok["payload"]["operators"] and store_ok.pending()
        retry_ok = v2.execute_embed(
            {"points": [{"content": t, "pointKind": "statement"} for t in (a, b, reason)],
             "operators": []},
            RESOLVED_SEARCH, session_id="retry-t1", hold_store=store_ok,
        )
        assert sorted(o["op_type"] for o in retry_ok["payload"]["operators"]) == ["IMPL", "MITIGATES"]
        assert not store_ok.pending()

        # Held NAND target endpoint (via unresolved objection source) stays refused
        # on retry and emits zero standalone IMPL/NAND.
        store_nand = HoldStore(tmp_path / "hold-nand-target.jsonl")
        first_nand = v2.execute_embed(
            {"points": [{"content": a, "pointKind": "statement"}], "operators": [nand_mit]},
            {}, session_id="held-t2", hold_store=store_nand,
        )
        assert not first_nand["payload"]["operators"] and store_nand.pending()
        retry_nand = v2.execute_embed(
            {"points": [{"content": t, "pointKind": "statement"} for t in (a, b, reason)],
             "operators": []},
            RESOLVED_SEARCH, session_id="retry-t2", hold_store=store_nand,
        )
        assert retry_nand["payload"]["operators"] == []
        self._assert_target_refusal(retry_nand, ("nand",), (a, b, reason))
        assert not store_nand.pending()

    def test_non_dict_entries_skipped(self):
        """Review fix: non-dict array entries must not crash S3/S5."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["entities"].append("not a dict")
        embed["points"].append(42)
        embed["events"].append(None)
        embed["operators"].append("bogus")
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert any("non-dict" in w for w in result["warnings"])
        # _derive_queries (S3) also survives
        queries = v2._derive_queries(embed, "story")
        assert sum(len(q) for q in queries.values()) >= 2

    def test_empty_candidate_kind_is_not_a_name_only_exact_match(self):
        """#4511 boundary: the candidate rows now carry a REAL kind, so an
        empty NEW-entity kind no longer "exact"-matches by NAME ALONE.

        Before #4511 every S3 entity row's ``kind`` was ``""``; a new entity
        with no kind then compared ``"" == ""`` and matched ANY same-named row
        regardless of namespace. With the kind populated, ``""`` matches only a
        genuinely kindless row and the bare-form fallback finds nothing here —
        the correct reading of "exact kind match first" (phase-2 resolution
        recovers such a name; this predicate must not guess)."""
        existing = [{"id": "obj-9", "name": "cleaning-pass tier",
                     "kind": "core:plan"}]
        # a populated candidate kind matches exactly, as before
        assert v2._find_existing_entity(existing, "cleaning-pass tier",
                                        "core:plan")[1] == "exact"
        # an empty candidate kind is NOT a name-only match against a kinded row
        assert v2._find_existing_entity(existing, "cleaning-pass tier",
                                        "") == (None, "none")

    def test_bare_kind_link_before_create_matches(self):
        """Review fix: model emits bare 'plan'; backend stores 'core:plan' —
        kind-form normalization must make link-before-create match."""
        search = {"entities": [{"id": "obj-9", "name": "cleaning-pass tier",
                                "kind": "core:plan"}], "points": [], "events": []}
        embed = json.loads(json.dumps(S2_FIXTURE))
        for e in embed["entities"]:
            if e["name"] == "cleaning-pass tier":
                e["kind"] = "plan"  # bare form
        result = v2.execute_embed(embed, search, session_id="s1")
        note = next(n for n in result["link_before_create"]
                    if "cleaning-pass tier" in n["searched_for"])
        assert note["found"] is True

    def test_ambiguous_bare_kind_warns_never_guesses(self):
        """Review fix: two namespaces share a bare kind ('workflow') — the
        bare-form fallback must NOT guess; it warns and creates with the
        explicit kind instead."""
        search = {"entities": [
            {"id": "obj-dev", "name": "code review", "kind": "dev:workflow"},
            {"id": "obj-ps", "name": "code review", "kind": "product-strategy:workflow"},
        ], "points": [], "events": []}
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["entities"] = [{"name": "code review", "kind": "workflow",
                               "lifecycle": "created", "supersedes": None,
                               "note": None}]
        result = v2.execute_embed(embed, search, session_id="s1")
        note = next(n for n in result["link_before_create"]
                    if "code review" in n["searched_for"])
        assert note["found"] is False
        assert any("ambiguous" in w for w in result["warnings"])

    def test_entity_lifecycle_changed_warns(self):
        """Review fix: changed/superseded lifecycle is not expressible in the
        Layer-1 payload (Entity = name/kind only) — warn, don't silently drop."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["entities"][0]["lifecycle"] = "superseded"
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert any("lifecycle=superseded" in w for w in result["warnings"])

    def test_supersession_recorded_from_s3(self):
        """#1386: a NEW entity carrying supersedes=<existing S3 id> is recorded
        deterministically in supersessions + link_before_create."""
        search = {"entities": [{"id": "obj-old", "name": "strategy-A",
                                "kind": "core:strategy"}], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "obj-old", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["supersessions"] == [{
            "superseded": "obj-old", "supersedes_by": "strategy-B",
            "evidence": "entity lifecycle supersedes (conversation-driven)"}]
        assert result["stats"]["supersessions"] == 1
        note = next(n for n in result["link_before_create"]
                    if "strategy-B" in n["searched_for"])
        assert note["found"] is False  # new entity created

    def test_supersession_name_ref_resolves(self):
        """#1386: supersedes may reference the existing entity by NAME
        (anaphora resolution) — resolves to the S3 id."""
        search = {"entities": [{"id": "obj-old", "name": "strategy-A",
                                "kind": "core:strategy"}], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "strategy-A", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["supersessions"][0]["superseded"] == "obj-old"

    def test_superseded_lifecycle_with_ref_warns_never_guesses(self):
        """Final-review P2 (#2164): an OLD entity emitted lifecycle='superseded'
        with supersedes=<its replacement> is direction-ambiguous — recording
        it would INVERT (superseded=<the LIVE replacement>, supersedes_by=<the
        old name>) and capture would fold the live successor to superseded,
        hiding it from recall_state. Never-guess: warn and record nothing;
        the canonical shape is the NEW entity with lifecycle='created' +
        supersedes=<old>."""
        search = {"entities": [
            {"id": "obj-old", "name": "strategy-A",
             "kind": "core:strategy"},
            {"id": "obj-new", "name": "strategy-B",
             "kind": "core:strategy"},
        ], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-A", "kind": "core:strategy",
             "lifecycle": "superseded", "supersedes": "strategy-B",
             "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["supersessions"] == [], (
            "superseded-with-ref must never form a record — the ref target "
            "is the LIVE successor; the record would invert the fold")
        assert any("lifecycle='superseded' with supersedes" in w
                   and "never-guess" in w for w in result["warnings"])
        # canonical shape (NEW entity lifecycle='created' + ref) still records
        embed["entities"] = [
            {"name": "strategy-B", "kind": "core:strategy",
             "lifecycle": "created", "supersedes": "strategy-A",
             "note": None}]
        result2 = v2.execute_embed(embed, search, session_id="s1")
        assert result2["supersessions"] == [{
            "superseded": "obj-old", "supersedes_by": "strategy-B",
            "evidence": "entity lifecycle supersedes (conversation-driven)"}]

    def test_unresolvable_supersedes_warns_no_record(self):
        """#1386: a supersedes ref that matches nothing in S3 warns and is
        NOT recorded (never guess a graph id)."""
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "obj-hallucinated", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert result["supersessions"] == []
        assert any("does not resolve" in w for w in result["warnings"])

    def test_derive_supersessions_projection_mapping(self):
        """#1386: the status-derivation mapping — event-structure →
        'A superseded by B' — works standalone (the read-side projection
        input)."""
        search = {"entities": [{"id": "obj-old", "name": "strategy-A",
                                "kind": "core:strategy"}], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "strategy-A", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        out = v2.derive_supersessions(embed, search)
        assert out == [{"superseded": "obj-old", "supersedes_by": "strategy-B",
                        "evidence": "entity lifecycle supersedes (conversation-driven)"}]
        # never-guess parity with execute_embed's collection: a 'superseded'
        # entity carrying a ref (the OLD side) must NOT derive an inverted
        # record. The search fixture must include BOTH sides so the guard
        # regression is RED-capable (a ref to an unresolvable name returns []
        # even with the guard removed).
        both = {"entities": [
            {"id": "obj-old", "name": "strategy-A", "kind": "core:strategy"},
            {"id": "obj-new", "name": "strategy-B", "kind": "core:strategy"}],
            "points": [], "events": []}
        old_side = {"entities": [
            {"name": "strategy-A", "kind": "core:strategy",
             "lifecycle": "superseded", "supersedes": "strategy-B",
             "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        assert v2.derive_supersessions(old_side, both) == []

    def test_supersession_kind_collision_warns_no_wrong_record(self):
        """Review fix (P1): a name colliding across kinds resolves to the
        RIGHT kind (kind-filtered); an ambiguous SAME-kind duplicate warns
        and records nothing (mirror _find_existing_entity's discipline)."""
        # cross-kind collision → kind-filtered resolution picks the strategy
        search = {"entities": [
            {"id": "obj-feature", "name": "strategy-A", "kind": "core:feature"},
            {"id": "obj-strategy", "name": "strategy-A", "kind": "core:strategy"},
        ], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "strategy-A", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["supersessions"][0]["superseded"] == "obj-strategy"
        # SAME-kind duplicate (ambiguous) → warn, no record, never guess
        search2 = {"entities": [
            {"id": "obj-a1", "name": "strategy-A", "kind": "core:strategy"},
            {"id": "obj-a2", "name": "strategy-A", "kind": "core:strategy"},
        ], "points": [], "events": []}
        result2 = v2.execute_embed(embed, search2, session_id="s1")
        assert result2["supersessions"] == []
        assert any("does not resolve" in w for w in result2["warnings"])

    def test_self_supersession_skipped(self):
        """Review fix (P2): supersedes resolving to the entity ITSELF is
        skipped with a warning (no self-referential cycle)."""
        search = {"entities": [{"id": "obj-b", "name": "strategy-B",
                                "kind": "core:strategy"}], "points": [], "events": []}
        embed = {"entities": [
            {"name": "strategy-B", "kind": "core:strategy", "lifecycle": "created",
             "supersedes": "strategy-B", "note": None}],
            "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        result = v2.execute_embed(embed, search, session_id="s1")
        assert result["supersessions"] == []
        assert any("supersedes itself" in w for w in result["warnings"])

    def test_failure_paths_carry_supersessions_key(self, monkeypatch):
        """Review fix (P2): the empty-conversation and S5-failed paths return
        the same contract (supersessions present) as the happy path."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setattr(v2.time, "sleep", lambda _: None)
        out = v2.extract_session_v2(MockModel([]), [])
        assert "supersessions" in out and out["supersessions"] == []

        class BoomModel(MockModel):
            def complete(self, *, system, user, max_tokens=None):
                raise RuntimeError("boom")

        out2 = v2.extract_session_v2(BoomModel([]), [{"role": "user",
                                                      "content": "x"}])
        assert "supersessions" in out2

    def test_unresolved_operator_endpoint_is_minted(self):
        """#2552 mint-before-wire: the S2/S4 OPERATOR REFERENCING hard rule
        tells the model that "If an endpoint of an IMPL/NAND/MITIGATES
        relation has no point yet, CREATE the point first and reference it".
        The seam enforced only the REFERENCE half — an endpoint naming a claim
        the model did not also emit was dropped, so a non-compliant emission
        lost the EDGE silently. Measured on the #2514 corpus: 2 of 4 planted
        edges failed at the endpoint stage before any kind question arose.

        Now the endpoint is materialized as a statement Point carrying the
        model's OWN reference text (nothing invented) and the operator wires.
        """
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"].append({"src": "not a real content",
                                   "dst": "also not", "op_type": "IMPL"})
        result = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        # Pass 1 emits IMPL/NAND in input order; pass 2 appends MITIGATES —
        # so the appended IMPL is index 1 and the fixture's MITIGATES is last.
        assert [o["op_type"] for o in result["payload"]["operators"]] == \
            ["IMPL", "IMPL", "MITIGATES"]
        minted = {p["content"]: p for p in result["payload"]["points"]}
        assert minted["not a real content"]["pointKind"] == "statement"
        assert minted["also not"]["pointKind"] == "statement"
        op = result["payload"]["operators"][1]
        assert op["src"] == minted["not a real content"]["id"]
        assert op["dst"] == minted["also not"]["id"]
        assert not any("did not resolve" in w for w in result["warnings"])
        assert any("endpoint minted" in w for w in result["warnings"])
        assert result["stats"]["operator_endpoints_minted"] == 2

    def test_mitigates_unminted_target_endpoints_minted_and_impl_materialized(self):
        """#2552, the measured `wp07_op_03 MITIGATES -> edge_missing` case.

        The OUTPUT_CONTRACT declares a MITIGATES as ONE operator entry
        carrying its ``target_edge`` — it never asks the model to ALSO repeat
        that IMPL as its own operator entry, and `commit_ops`
        (`apply_payload_operators`) resolves the mitigation against the
        payload's IMPL set. A contract-compliant MITIGATES was therefore
        ALWAYS dropped. Now the declared target IMPL is materialized (the
        model asserted the edge by naming it) and the dampener has a target.
        """
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"] = [
            {"src": "single-flash with granularity is the working path",
             "dst": "The owner paused the solar cleaning tier", "op_type": "MITIGATES",
             "target_edge": {"src": "ghost", "dst": "ghost2", "op_type": "IMPL"},
             "strength": 0.3}]
        result = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        types = [o["op_type"] for o in result["payload"]["operators"]]
        assert types == ["IMPL", "MITIGATES"]
        ids = {p["content"]: p["id"] for p in result["payload"]["points"]}
        assert "ghost" in ids and "ghost2" in ids
        assert result["payload"]["operators"][0] == {
            "src": ids["ghost"], "dst": ids["ghost2"], "op_type": "IMPL",
            "direction": "unidirectional"}
        assert not any("target edge not emitted" in w for w in result["warnings"])
        assert result["stats"]["operator_endpoints_minted"] == 2

    def test_minted_endpoint_is_deduped_and_invents_nothing(self):
        """#2552: two operators naming the SAME unminted endpoint mint ONE
        Point (content-addressed dedup, same id space as the write path), and
        the minted Point fabricates no provenance — no quote, no source turn,
        no entities. Content is exactly the model's own reference text.
        """
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = []
        embed["events"] = []
        embed["operators"] = [
            {"src": "the missing claim", "dst": "the other missing claim",
             "op_type": "IMPL"},
            {"src": "the missing claim", "dst": "a third missing claim",
             "op_type": "NAND"},
        ]
        r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        pts = r["payload"]["points"]
        contents = [p["content"] for p in pts]
        assert contents.count("the missing claim") == 1
        assert sorted(contents) == ["a third missing claim",
                                    "the missing claim",
                                    "the other missing claim"]
        for p in pts:
            assert p["pointKind"] == "statement"
            assert p["quote"] == ""
            assert "source_turn_id" not in p
            assert p["about_entities"] == []
            assert p["id"] == v2._content_id("pt", p["content"])
        assert r["stats"]["operator_endpoints_minted"] == 3  # not 4 — deduped
        # Two operators, three distinct endpoints, all wired.
        assert [o["op_type"] for o in r["payload"]["operators"]] == ["IMPL", "NAND"]

    def test_entity_named_operator_endpoint_is_never_minted(self):
        """#2552 code-review (P2): the OPERATOR REFERENCING hard rule is
        explicit — "NEVER use an entity name as an operator endpoint —
        entities are wired through about_entities". Minting an entity-named
        ref would fabricate a degenerate claim Point out of a participant
        name, so the ref is NOT minted and the operator drops with its
        ordinary warning (the pre-#2552 behaviour, correct HERE).
        """
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"] = [
            {"src": "cleaning-pass tier",          # an EMITTED entity name
             "dst": "The owner paused the solar cleaning tier",
             "op_type": "IMPL"}]
        r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["stats"]["operator_endpoints_minted"] == 0
        assert not any(p["content"] == "cleaning-pass tier"
                       for p in r["payload"]["points"])
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])
        assert any("did not resolve" in w for w in r["warnings"])

    def test_over_long_operator_endpoint_ref_still_resolves(self):
        """#2552 code-review (P2): `_mint_endpoint` truncates content at 1000
        chars while `_resolve` probes the UNTRUNCATED ref. Without also
        registering the full-ref key the mint is invisible to the operator
        pass — the edge still drops AND the minted Point is orphaned, which is
        exactly the outcome the pre-pass exists to prevent.

        ⚠️ The LENGTH is pinned against the ref's OWN IDENTITY WINDOW, not a
        literal (#10513 review cycles 15 and 18): this pin used to read
        `len(content) == 1000`, a literal that also happened to be the hard
        clamp; cycle 15 moved the mint onto `_write_span` and the pin moved with
        it, and cycle 18 narrowed that helper so a span moves only for a
        truncated NUMERAL. Here the 1000th character lands inside the `x` run,
        which carries no digit, so the minted content is exactly
        `ref[:_MAX_CONTENT]` — the window `_endpoint_keys` keys the entity guard
        on, and the spelling every point already in the graph carries. (A ref
        whose cut splits a NUMERAL still stores the token-boundary span, which
        is the one place the module prefers value fidelity to byte identity; the
        row states it as residual (n).) The #2552 property this test exists for —
        the minted Point is REACHABLE from the operator — is what the assertions
        above verify.
        """
        long_ref = "long endpoint claim " + ("x" * 1500)
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["operators"] = [
            {"src": long_ref,
             "dst": "The owner paused the solar cleaning tier",
             "op_type": "IMPL"}]
        r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        ops = [o for o in r["payload"]["operators"] if o["op_type"] == "IMPL"]
        assert len(ops) == 1
        assert not any("did not resolve" in w for w in r["warnings"])
        assert r["stats"]["operator_endpoints_minted"] == 1
        minted = [p for p in r["payload"]["points"] if p["id"] == ops[0]["src"]]
        assert len(minted) == 1
        span = v2._write_span(long_ref.strip(), v2._MAX_CONTENT)
        # the mint stores the ref's OWN identity window (cycle 18), which is the
        # key `_endpoint_keys` computes and the shape a real graph point carries:
        assert span == long_ref.strip()[:v2._MAX_CONTENT]
        assert minted[0]["content"] == span, (
            minted[0]["content"][-12:], span[-12:])

    def test_over_long_entity_name_is_never_minted_as_a_claim_point(self):
        """#5069: the entity guard keyed ``emitted_entity_names`` on the FULL
        name while ``_mint_endpoint`` keyed the ref on its 1000-char prefix,
        so a >1000-char entity name was NOT recognised as an entity and the
        mint fabricated a claim Point out of the truncated participant name —
        exactly what the OPERATOR REFERENCING hard rule forbids. The bound
        observable is the PAYLOAD: no fabricated Point, no operator, and the
        guard's own refusal warning.
        """
        long_name = "A" * 1100
        embed = {"entities": [{"name": long_name, "kind": "core:tool"}],
                 "events": [], "points": [],
                 "operators": [{"src": long_name, "dst": "K",
                                "op_type": "IMPL"}]}
        r = v2.execute_embed(embed, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == [], (
            "no Point may be fabricated from the truncated participant name")
        assert r["stats"]["operator_endpoints_minted"] == 0
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])

    def test_entity_name_in_collapsed_spelling_is_never_minted(self):
        """#5069 code-review (P1): an entity name longer than ``_MAX_CONTENT``
        whose first 1000 chars contain a whitespace run normalises SHORTER
        than the raw name, so the ref the model writes may be the COLLAPSED
        spelling. The full-name key caught that (main does); the
        truncated-prefix key alone does not, because the collapsed ref's key
        is the collapsed name, not the truncated prefix — and the mint then
        fabricates a Point out of the participant name. The guard must key
        BOTH forms.

        This is a PARTIAL-FIX guard, not a base-vs-head discriminator: `main`'s
        full-name key already refuses this spelling (as the sentence above
        says). It pins that the canonicalisation does not LOSE the collapsed
        arm while gaining the truncated one.
        """
        name = "a" * 900 + " " * 200 + "b" * 50
        ref = v2._norm(name)
        assert ref != name and len(ref) <= v2._MAX_CONTENT < len(name)
        embed = {"entities": [{"name": name, "kind": "core:tool"}],
                 "events": [], "points": [],
                 "operators": [{"src": ref, "dst": "K",
                                "op_type": "IMPL"}]}
        r = v2.execute_embed(embed, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == [], (
            "a participant name was minted from its collapsed spelling")
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])

    def test_respelled_long_entity_name_is_never_minted_via_the_other_key_arm(self):
        """#5069 code-review (P2): the guard is a set INTERSECTION, not a
        membership test on the mint's own resolution key — and the difference
        is load-bearing exactly when the ref is a whitespace RE-SPELLING of a
        >1000-char name whose raw cap-truncation cuts inside a whitespace run.
        There the ref's collapsed arm matches the entity's key set while its
        resolution key does not, so the pre-#5069 membership form fabricates a
        degenerate ``"a"*500`` Point and only the intersection refuses. Every
        other fixture uses the literal raw or literal collapsed name, where
        both arms coincide — this is the case that pins the intersection.
        """
        name = "a" * 500 + " " * 100 + "a" * 500 + " " * 100 + "b"
        ref = "a" * 500 + " " * 5000 + "a" * 500 + " " * 100 + "b"
        # the two spellings name the same entity ...
        assert v2._norm(name) == v2._norm(ref)
        # ... the resolution key does NOT match ...
        assert v2._norm(ref[:v2._MAX_CONTENT]) not in v2._endpoint_keys(name)
        # ... but the key sets still intersect, which is what refuses it.
        assert v2._endpoint_keys(ref) & v2._endpoint_keys(name)
        embed = {"entities": [{"name": name, "kind": "core:tool"}],
                 "events": [], "points": [],
                 "operators": [{"src": ref, "dst": "K",
                                 "op_type": "IMPL"}]}
        r = v2.execute_embed(embed, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == [], (
            "a participant name was minted from a re-spelling of itself")
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])

    def test_point_quote_cap_matches_its_mirrors(self):
        """#2684: `_MAX_QUOTE` is one cap enforced at three layers, and only the
        extraction layer derives it from this constant.

        `extractor_v2` truncates with it (the point's own `quote` at `:7383`,
        the probe/anchor forms at `:7727`/`:7736`/`:7741`); `commit_schema`
        DECLARES the same bound as `Point.quote`'s `max_length` (it must not
        import this module — the dependency runs the other way); and `sdk.py`'s
        ingest validator refuses a longer quote with the literal `200`
        ("provenance quote cap, v3.6 #11").

        The `commit_schema` side is pinned here because raising this constant
        ALONE stamps quotes the commit boundary then REJECTS — the whole-session
        payload-loss class #5060 exists to prevent — and `_stamp_inputs` in the
        #2684 census imports the constant, so a raise moves the census's pinned
        `(0, 200)` in the SAME direction as the cap (it would not catch this).
        Same shape as the `_MAX_CONTENT`/`vet_gate` mirror pin beside this one.
        """
        from tortoise import commit_schema
        quote_field = commit_schema.Point.model_fields["quote"]
        limits = [m.max_length for m in quote_field.metadata
                  if getattr(m, "max_length", None) is not None]
        assert limits == [v2._MAX_QUOTE], (
            f"commit_schema.Point.quote accepts {limits}, extractor_v2 stamps "
            f"{v2._MAX_QUOTE} — a quote longer than the field's max_length is "
            "REJECTED at the commit boundary, losing the whole session payload; "
            "raise both or neither")

    def test_endpoint_content_cap_matches_vet_gate(self):
        """#5069: the mint's key, the emit-path content keys and
        ``vet_gate._MAX_CONTENT`` all truncate at the same boundary. The two
        modules deliberately duplicate the value (vet_gate must not import
        extractor_v2), so the mirror is pinned here or it rots silently.
        """
        from tortoise import vet_gate
        assert v2._MAX_CONTENT == vet_gate._MAX_CONTENT

    def test_entity_name_at_and_over_the_truncation_boundary_is_never_minted(self):
        """#5069 boundary: the guard's key and the mint's key are the same
        transform, so the boundary is exact — a name of exactly the key
        length (1000) and one character past it both refuse. Both are asserted
        because 1000 was already refused by the pre-#5069 code (no truncation
        to hide behind) while 1001 is the case the mismatch opened.
        """
        for length in (1000, 1001):
            name = "B" * length
            embed = {"entities": [{"name": name, "kind": "core:tool"}],
                     "events": [], "points": [],
                     "operators": [{"src": name, "dst": "K",
                                    "op_type": "IMPL"}]}
            r = v2.execute_embed(embed, {}, session_id="s1")
            assert r["payload"]["operators"] == [], length
            assert r["payload"]["points"] == [], length

    def test_over_long_duplicate_name_entity_is_never_minted(self):
        """#5069 same-name duplicate: two entities that BOTH survive the
        extractor's pre-existing ``(name, kind)`` dedup — the same >1000-char
        name under DIFFERENT kinds — must still shield that name. The guard
        keys the NAME, so a second emitted spelling cannot re-open the mint.

        The kinds must differ: with an identical kind the extractor's own
        ``(name, kind)`` dedup drops the second entity before the guard is
        built, and the fixture then exercises only the single-entity path —
        the inert-fixture defect the #5069 review caught. The assertions below
        pin that BOTH entities were emitted.
        """
        long_name = "C" * 1100
        embed = {"entities": [{"name": long_name, "kind": "core:tool"},
                              {"name": long_name, "kind": "core:concept"}],
                 "events": [], "points": [],
                 "operators": [{"src": long_name, "dst": "K",
                                "op_type": "IMPL"}]}
        r = v2.execute_embed(embed, {}, session_id="s1")
        assert len(r["payload"]["entities"]) == 2, (
            "the fixture must emit BOTH entities or it cannot exercise the "
            "duplicate-key guard")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == []

    def test_raw_prefix_of_a_whitespace_straddling_name_is_never_minted(self):
        """#5069 review (P1): the RAW ``_MAX_CONTENT`` prefix of a
        whitespace-straddling name (``name[:1000]``) is the ONE input the raw
        arm of ``emitted_entity_names`` is load-bearing for — the mint keys a
        ref as ``_norm(ref[:1000])``, so this ref's key IS the name's raw arm.
        Every other long-name fixture uses the full raw name or the collapsed
        spelling, where the two arms coincide; a regression that built the
        entity sets from the closure arm alone would leave those green. Driven
        on BOTH the emitted and the #4716 graph-index legs.
        """
        name = "a" * 900 + " " * 200 + "b" * 50   # raw 1150, collapsed 951
        ref = name[:v2._MAX_CONTENT]
        # the fixture straddles: the RAW arm carries the ref, the closure arm
        # does not — so this test discriminates the raw arm specifically.
        assert v2._norm(ref) == v2._norm(name[:v2._MAX_CONTENT])
        assert v2._norm(ref) != v2._norm(v2._norm(name)[:v2._MAX_CONTENT])
        emitted = {"entities": [{"name": name, "kind": "core:tool"}],
                   "events": [], "points": [],
                   "operators": [{"src": ref, "dst": "K",
                                  "op_type": "IMPL"}]}
        r = v2.execute_embed(emitted, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == [], (
            "a participant name was minted from the raw cap prefix")
        indexed = {"entities": [], "events": [], "points": [],
                   "operators": [{"src": ref, "dst": "K",
                                  "op_type": "IMPL"}]}
        search = {"entities": [{"id": "obj_r", "name": name,
                                "kind": "core:plan"}],
                  "events": [], "points": []}
        r2 = v2.execute_embed(indexed, search, session_id="s1")
        assert r2["payload"]["operators"] == []
        assert r2["payload"]["points"] == [], (
            "the graph-index leg re-opened with the raw cap prefix")

    def test_over_long_graph_index_entity_name_is_never_minted(self):
        """#5069: the #4716 graph-index leg of the guard carried the SAME
        mismatch — an Object already in the graph but not re-emitted this
        session, whose name exceeds 1000 chars, was minted as a claim Point.
        A fix that canonicalised only ``emitted_entity_names`` would leave
        this leg fabricating.
        """
        long_name = "D" * 1100
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": long_name, "dst": "K",
                                "op_type": "IMPL"}]}
        search = {"entities": [{"id": "obj_long", "name": long_name,
                                "kind": "core:plan"}],
                  "events": [], "points": []}
        r = v2.execute_embed(embed, search, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == []
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])

    def test_entity_name_whose_collapsed_form_exceeds_the_cap_is_never_minted(self):
        """#5069 code-review (P2): the guard's key set must be CLOSED under the
        mint's identity ``_norm(x[:_MAX_CONTENT])``. When the name's
        whitespace-collapsed form is itself longer than the cap, the ref a
        model writes can be that collapsed form truncated at the cap — a key in
        NEITHER the raw-prefix form nor the full name, so the pre-closure key
        set missed it and the mint fabricated a Point on BOTH the emitted and
        the #4716 graph-index leg.
        """
        name = "a" * 500 + " " * 900 + "b" * 600     # raw 2000, collapsed 1101
        ref = v2._norm(name)[:v2._MAX_CONTENT]
        assert len(v2._norm(name)) > v2._MAX_CONTENT
        emitted = {"entities": [{"name": name, "kind": "core:tool"}],
                   "events": [], "points": [],
                   "operators": [{"src": ref, "dst": "K",
                                  "op_type": "IMPL"}]}
        r = v2.execute_embed(emitted, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == [], (
            "a participant name was minted from its truncated collapsed form")
        indexed = {"entities": [], "events": [], "points": [],
                   "operators": [{"src": ref, "dst": "K",
                                  "op_type": "IMPL"}]}
        search = {"entities": [{"id": "obj_c", "name": name,
                                "kind": "core:plan"}],
                  "events": [], "points": []}
        r2 = v2.execute_embed(indexed, search, session_id="s1")
        assert r2["payload"]["points"] == [], (
            "the graph-index leg re-opened with the same ref")

    def test_minted_endpoint_is_pruned_when_its_operator_drops(self):
        """#2552 code-review (P2): the mint runs BEFORE the operator is known
        to survive. A MITIGATES that declares no target edge is still dropped
        loudly — its minted endpoints must go with it, or the payload commits
        claim Points no operator references (an unsupported assertion in the
        memory layer, worse than the edge loss the mint exists to fix).
        """
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = []
        embed["events"] = []
        embed["operators"] = [
            {"src": "orphan claim alpha", "dst": "orphan claim beta",
             "op_type": "MITIGATES", "strength": 0.3}]
        r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        assert r["payload"]["operators"] == []
        assert r["payload"]["points"] == []
        assert r["stats"]["operator_endpoints_minted"] == 0
        assert any("pruned" in w for w in r["warnings"])
        assert any("target edge not emitted" in w for w in r["warnings"])

    def test_planted_supports_lane_no_longer_reports_to_content_missing(self):
        """#2552 measured case (wp06 op_01 SUPPORTS -> `to_content_missing`).

        The model names the planted claim as an operator endpoint but does not
        also emit it as a point. Through ``execute_embed`` ALONE — the real
        fold the product lane runs, with no gold-derived monkeypatch — the
        edge must survive AND the minted Point must carry the planted anchor,
        or the corpus grader can only ever report `to_content_missing`.
        """
        obs = ("two workers grabbed the same batch twice from the ingest queue "
               "and each marked its own copy complete")
        claim = "nothing prevents two workers from claiming one batch"
        embed = {
            "entities": [], "events": [],
            "points": [{"content": obs, "pointKind": "statement"}],
            "operators": [{"src": obs, "dst": claim, "op_type": "IMPL"}],
        }
        r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1")
        ids = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert claim in ids  # the endpoint the grader anchors on now exists
        assert [o["op_type"] for o in r["payload"]["operators"]] == ["IMPL"]
        assert r["payload"]["operators"][0]["src"] == ids[obs]
        assert r["payload"]["operators"][0]["dst"] == ids[claim]

    def test_planted_mitigates_lane_no_longer_reports_edge_missing(self):
        """#2552 measured case (wp07 op_03 MITIGATES -> `edge_missing`): both
        endpoints were present and NO edge was emitted. A MITIGATES naming an
        action claim + a risk claim with its declared target_edge, and no
        separately-emitted IMPL, must now reach the write path as the
        IMPL + MITIGATES pair the payload contract requires.
        """
        action = "a lagging region's renewal cannot clobber a live lease"
        risk = "clock skew between regions can make lease expiry unsafe"
        embed = {
            "entities": [], "events": [],
            "points": [{"content": action, "pointKind": "statement"},
                       {"content": risk, "pointKind": "statement"}],
            "operators": [{"src": action, "dst": risk, "op_type": "MITIGATES",
                           "strength": 0.4,
                           "target": {"src": risk, "dst": action,
                                      "op_type": "IMPL"}}],
        }
        r = v2.execute_embed(embed, {}, session_id="s1")
        ids = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert [o["op_type"] for o in r["payload"]["operators"]] == \
            ["IMPL", "MITIGATES"]
        mit = r["payload"]["operators"][1]
        assert mit["src"] == ids[action] and mit["dst"] == ids[risk]
        assert mit["target"] == {"src": ids[risk], "dst": ids[action],
                                 "op_type": "IMPL"}
        assert r["stats"]["operator_endpoints_minted"] == 0

    def test_tier_a_point_passes_through_with_quote(self):
        """E2 (D4/D6): a Tier-A embed point yields a payload point with
        tier:"A", the verbatim value in content AND quote, pointKind still
        statement — and counts in stats["tier_a_points"] (surface 17)."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = [{"content": "my personal best 5K time is 27:12",
                            "pointKind": "statement", "about_entities": [],
                            "tier": "A",
                            "quote": "my personal best 5K time is 27:12"}]
        result = v2.execute_embed(embed, {}, session_id="s1")
        pt = result["payload"]["points"][0]
        assert pt["content"] == "my personal best 5K time is 27:12"  # verbatim
        assert pt["quote"] == "my personal best 5K time is 27:12"    # verbatim
        assert pt["tier"] == "A"
        assert pt["pointKind"] == "statement"                        # still a statement
        assert result["stats"]["tier_a_points"] == 1

    def test_tier_b_absent_by_default(self):
        """E2 (D1/O3): tier is A-only emission — a Tier-B/no-tier point
        yields NO tier key (zero-diff payloads for non-Tier-A sessions)."""
        embed = json.loads(json.dumps(S2_FIXTURE))  # no tier on the point
        result = v2.execute_embed(embed, {}, session_id="s1")
        pt = result["payload"]["points"][0]
        assert "tier" not in pt
        assert result["stats"]["tier_a_points"] == 0

    def test_tier_a_without_quote_warns(self):
        """E2 (D4): a Tier-A point with an empty quote warns (fail-loud,
        never silent) but is still written (S5 never blocks)."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = [{"content": "my personal best 5K time is 27:12",
                            "pointKind": "statement", "about_entities": [],
                            "tier": "A"}]          # quote omitted
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert any("verbatim quote" in w for w in result["warnings"])  # loud, not silent
        assert result["payload"]["points"]          # still written — never blocks

    def test_tier_not_minted_kind(self):
        """E2 (D1): tier is a classification hint, NOT a kind — the
        minted-kind gate stays clean for a Tier-A point."""
        embed = json.loads(json.dumps(S2_FIXTURE))
        embed["points"] = [{"content": "gym at 6pm", "pointKind": "statement",
                            "about_entities": [], "tier": "A",
                            "quote": "gym at 6pm"}]
        assert v2._minted_kind_report(embed) == []  # tier is not a kind
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert result["minted_kinds"] == []

    def test_ingest_create_point_calls_pass_tier(self):
        """E2 (Task 4, P4 parity): BOTH create_point call sites in the
        hosted commit points-reconcile pass thread `tier` — the marker must
        behave identically on SDK commit and hosted capture (structural
        guard; live read-back is gated on a real TORTOISE_DB_URI)."""
        import tortoise.hosted_api
        src = Path(tortoise.hosted_api.__file__).read_text()
        assert src.count("tier=pr.point.tier") >= 2


class TestE5FactValueContradiction:
    """E5 (#1537) — length-guarded token overlap + fact-value contradiction
    detection. E2E-6 positives/negatives at the detection level: a 5-token
    point sharing 3 tokens with a 50-token point is NOT a REVISES (the old
    min-denominator 3/5=0.6 false-positive); a short-value change that raw
    overlap misses is caught via the entity-grounded contradiction pass.
    """

    def test_token_overlap_length_guard_short_vs_long(self):
        """E2E-6 negative: a 5-token point sharing 3 tokens with a 50-token
        point is NOT a REVISES. Old min-denominator code: 3/5 = 0.6 → false
        REVISES (the bug). New max-denominator: 3/50 = 0.06 → none."""
        short = "gym 6pm schedule changed today"        # 5 tokens
        long = "gym 6pm schedule " + " ".join(f"word{i}" for i in range(47))  # 3 + 47 = 50
        assert len(short.split()) == 5 and len(long.split()) == 50
        assert v2._token_overlap(long, short) < 0.6
        assert v2._find_point_match([{"id": "pt_long", "content": long}],
                                    short)[0] == "none"

    def test_token_overlap_short_revision_still_matches(self):
        """BVA 0.6: a short revision sharing its full frame still REVISES."""
        assert v2._token_overlap("gym at 6pm", "gym at 5pm") >= 0.6
        assert v2._find_point_match([{"id": "pt_old", "content": "gym at 6pm"}],
                                    "gym at 5pm")[0] == "revises"

    def test_token_overlap_single_shared_token_never_revises(self):
        """floor-2 guard: a single shared content token is never a revision."""
        assert v2._token_overlap("gym 6pm", "gym membership") == 0.0

    def test_fact_value_contradiction_same_entity_value_change(self):
        existing = {"id": "pt_old", "content": "gym at 6pm"}
        assert v2._fact_value_contradiction("gym at 5pm", ["gym"], existing)

    def test_fact_value_contradiction_identical_value_no_supersession(self):
        """E2E-6 negative — identical-value re-assertion must NOT supersede:
        the exact-match pass dedups it BEFORE the contradiction pass runs
        (NOOP link is E2E-11's; reworded-identical values are that lane too
        — the value-diff guard also rejects it directly)."""
        existing = {"id": "pt_old", "content": "gym at 6pm"}
        assert v2._find_point_match([existing], "gym at 6pm",
                                    about_entities=["gym"])[0] == "exact"
        assert not v2._fact_value_contradiction("gym at 6pm", ["gym"], existing)

    def test_fact_value_contradiction_different_entity_no(self):
        existing = {"id": "pt_old", "content": "gym at 6pm"}
        assert not v2._fact_value_contradiction("yoga at 5pm", ["yoga"], existing)

    def test_find_point_match_contradiction_below_overlap_threshold(self):
        """short-value change that raw overlap misses ("gym 6pm" →
        "gym 5pm": 1 shared token) is caught by the contradiction pass."""
        existing = {"id": "pt_old", "content": "gym 6pm"}
        assert v2._find_point_match([existing], "gym 5pm",
                                    about_entities=["gym"])[0] == "revises"

    def test_fact_value_contradiction_older_when_rejected(self):
        """CG-2 with-date mode: the new point's `when` must be >= the old
        point's when/createdAt — an older date never supersedes."""
        existing = {"id": "pt_old", "content": "gym at 6pm",
                    "when": "2026-06-16"}
        assert not v2._fact_value_contradiction(
            "gym at 5pm", ["gym"], existing, when="2026-06-02")
        assert v2._fact_value_contradiction(
            "gym at 5pm", ["gym"], existing, when="2026-06-16")
        assert v2._fact_value_contradiction(
            "gym at 5pm", ["gym"], existing, when="2026-06-20")

    def test_fact_value_contradiction_undated_session_order(self):
        """CG-2 without-date mode: when either side carries no date, the
        session-ingest-order invariant supplies the guard (no rejection)."""
        existing = {"id": "pt_old", "content": "gym at 6pm"}
        assert v2._fact_value_contradiction("gym at 5pm", ["gym"], existing)
        assert v2._fact_value_contradiction(
            "gym at 5pm", ["gym"], existing, when="")


# ── Participant slots (#1418: object + event-as-content) ─────────────────────

SLOTS_FIXTURE = {
    "entities": [
        {"name": "single-flash pipeline", "kind": "core:plan",
         "lifecycle": "created", "supersedes": None, "note": None},
        {"name": "cleaning-pass tier", "kind": "core:plan",
         "lifecycle": "created", "supersedes": None, "note": None},
        {"name": "the team", "kind": "core:team",
         "lifecycle": "created", "supersedes": None, "note": None},
        {"name": "the owner", "kind": "core:role",
         "lifecycle": "created", "supersedes": None, "note": None},
    ],
    "events": [
        {"content": "The owner paused the solar cleaning tier",
         "eventKind": "core:decision",
         "about_entities": ["cleaning-pass tier"],
         "slots": {"subject": [{"name": "the owner", "kind": "core:role",
                                 "confidence": 0.85}],
                    "object": [{"name": "cleaning-pass tier",
                                 "kind": "core:plan", "confidence": 0.9}]}},
    ],
    "points": [
        {"content": "single-flash with granularity is the working path",
         "pointKind": "statement",
         "about_entities": ["single-flash pipeline", "cleaning-pass tier"],
         "slots": {"subject": [{"name": "the team", "kind": "core:team",
                                 "confidence": 0.8}],
                    "object": [{"name": "single-flash pipeline",
                                 "kind": "core:plan", "confidence": 0.9}],
                    "event": [{"name": "the Aug 3 meeting",
                                "kind": "core:meeting", "confidence": 0.7}]}},
    ],
    "operators": [],
    "chain_notes": [],
    "link_before_create": [],
}


class TestParticipantSlots:
    """#1418 — the v2 extractor emits object + event slots (with per-slot
    confidence) in addition to subject, per the #1370 S1 re-validation
    contract: OUTPUT_CONTRACT → execute_embed → commit_schema."""

    def test_output_contract_carries_slot_shape(self):
        # one shared constant consumed by BOTH S2 (MAP) and S4 (REVIEW)
        assert '"slots"' in v2.OUTPUT_CONTRACT
        for role in ("subject", "object", "event"):
            assert role in v2.OUTPUT_CONTRACT
        assert "confidence" in v2.OUTPUT_CONTRACT
        guidance = " ".join(v2.OUTPUT_CONTRACT.split())
        assert "Check directed endpoint pairs" in guidance
        assert "omit workflow -> serves -> product" in guidance
        assert "managedBy requires a Subject" in guidance
        assert "Never reverse" in guidance
        assert "Always reverse" not in guidance

    def test_s2_and_s4_templates_teach_slots(self):
        for tmpl in (v2.S2_TMPL, v2.S4_TMPL):
            assert "PARTICIPANT SLOTS" in tmpl
            for role in ("subject", "object", "event"):
                assert role in tmpl
            assert "provenance" in tmpl.lower()  # event slot binds content, never provenance
            roles = " ".join(tmpl.split())
            assert "subject only for SUBJECTS" in roles or "only SUBJECTS go in subject" in roles

    def test_actor_recovery_requires_emitted_name_and_keeps_first_confidence(self):
        tool = {"name": "Review console", "kind": "core:tool"}
        alias = dict(tool, name="Review-console")
        refs = [dict(tool, name="Review_console", confidence=1.0),
                dict(tool, confidence=0.2), dict(alias, confidence=0.9)]
        point = {"content": "The console finished", "slots": {"subject": refs}}
        embed = {"entities": [tool, alias], "points": [point]}
        payload = v2.execute_embed(embed, {}, session_id="aliases")["payload"]
        assert payload["points"][0]["slots"] == {"object": [refs[1]]}

        explicit = dict(tool, kind="tool", confidence=0.2)
        point["slots"] = {"object": [explicit], "subject": [refs[2]]}
        payload = v2.execute_embed(embed, {}, session_id="explicit")["payload"]
        assert payload["points"][0]["slots"] == {"object": [explicit]}

    def test_execute_embed_carries_point_slots_with_confidence(self):
        result = v2.execute_embed(SLOTS_FIXTURE, {}, session_id="s1")
        pt = result["payload"]["points"][0]
        slots = pt["slots"]
        assert slots["subject"] == [{"name": "the team", "kind": "core:team",
                                     "confidence": 0.8}]
        assert slots["object"] == [{"name": "single-flash pipeline",
                                     "kind": "core:plan", "confidence": 0.9}]
        # event-as-content: the point claims the Aug 3 meeting concluded X
        assert slots["event"] == [{"name": "the Aug 3 meeting",
                                    "kind": "core:meeting", "confidence": 0.7}]

    def test_execute_embed_carries_event_slots(self):
        result = v2.execute_embed(SLOTS_FIXTURE, {}, session_id="s1")
        ev = result["payload"]["events"][0]
        assert ev["slots"]["subject"] == [{"name": "the owner",
                                             "kind": "core:role",
                                             "confidence": 0.85}]
        assert ev["slots"]["object"] == [{"name": "cleaning-pass tier",
                                             "kind": "core:plan",
                                             "confidence": 0.9}]

    def test_object_actor_keeps_explicit_confidence_and_other_participants(self):
        embed = json.loads(json.dumps(SLOTS_FIXTURE))
        tool = {"name": "Review console", "kind": "core:tool"}
        embed["entities"].append(tool)
        for item in (embed["points"][0], embed["events"][0]):
            slots = item["slots"]
            slots["subject"].extend([dict(slots["object"][0], confidence=1.0),
                                     dict(tool, name="Review-console", confidence=0.9),
                                     dict(tool, confidence=0.2)])
        payload = v2.execute_embed(embed, {}, session_id="mixed")["payload"]
        for bucket in ("points", "events"):
            original = SLOTS_FIXTURE[bucket][0]["slots"]
            assert payload[bucket][0]["slots"] == {
                **original, "object": [*original["object"], dict(tool, confidence=0.2)]}

    def test_slots_payload_passes_layer1(self):
        from tortoise.commit_schema import validate_payload_dict
        result = v2.execute_embed(SLOTS_FIXTURE, {}, session_id="s1")
        l1, _model = validate_payload_dict(result["payload"])
        assert l1.ok, l1.errors

    def test_slots_absent_when_embed_has_none(self):
        # S5 must not fabricate slots for embed entries that never had them
        result = v2.execute_embed(S2_FIXTURE, {}, session_id="s1")
        assert "slots" not in result["payload"]["points"][0]
        assert "slots" not in result["payload"]["events"][0]

    def test_slot_sanitization(self):
        embed = json.loads(json.dumps(SLOTS_FIXTURE))
        embed["points"][0]["slots"]["subject"] = [
            {"name": "the team", "kind": "core:team", "confidence": "high"},
            {"name": "", "kind": "core:team", "confidence": 0.9},
            "not-a-dict",
        ]
        embed["points"][0]["slots"]["agent"] = [
            {"name": "the agent", "kind": "core:role", "confidence": 0.9},
        ]
        embed["points"][0]["slots"]["object"][0]["confidence"] = 1.7
        result = v2.execute_embed(embed, {}, session_id="s1")
        slots = result["payload"]["points"][0]["slots"]
        # non-numeric confidence → 0.0 (deterministic, never a crash)
        assert slots["subject"] == [{"name": "the team", "kind": "core:team",
                                     "confidence": 0.0}]
        # unknown role key dropped
        assert "agent" not in slots
        # confidence clamped into [0, 1]
        assert slots["object"][0]["confidence"] == 1.0
        warns = " ".join(result["warnings"])
        assert "agent" in warns

    def test_slot_minted_kind_repaired(self):
        # P2-1 review fix: slot kinds gate against the same _object_kind_forms
        # vocabulary S5 applies to entities — a near-miss kind is repaired
        # (never silently divergent), and the repaired (name, kind) then
        # resolves against the emitted entity
        embed = json.loads(json.dumps(SLOTS_FIXTURE))
        embed["entities"].append({"name": "mystery thing",
                                   "kind": "core:other", "lifecycle": "created",
                                   "supersedes": None, "note": None})
        embed["points"][0]["slots"]["subject"] = [
            {"name": "mystery thing", "kind": "minted:garbage",
             "confidence": 0.8}]
        result = v2.execute_embed(embed, {}, session_id="s1")
        slots = result["payload"]["points"][0]["slots"]
        assert slots["subject"] == [{"name": "mystery thing",
                                      "kind": "core:other",
                                      "confidence": 0.8}]
        assert any("minted" in w and "minted:garbage" in w
                   for w in result["warnings"])

    def test_slot_unresolved_entity_dropped_with_warning(self):
        # P2-2 review fix: a stray subject/object slot must never sink the
        # whole commit — dropped with a warning (operator-drop pattern);
        # event slots pass through untouched (write-path resolved)
        embed = json.loads(json.dumps(SLOTS_FIXTURE))
        embed["points"][0]["slots"]["subject"] = [
            {"name": "ghost entity", "kind": "core:role", "confidence": 0.8}]
        result = v2.execute_embed(embed, {}, session_id="s1")
        slots = result["payload"]["points"][0]["slots"]
        assert "subject" not in slots          # dropped
        assert slots["event"]                 # event role untouched
        warns = " ".join(result["warnings"])
        assert "ghost entity" in warns and "dropped" in warns

    def test_non_list_role_value_warns(self):
        embed = json.loads(json.dumps(SLOTS_FIXTURE))
        embed["points"][0]["slots"]["subject"] = {
            "name": "the team", "kind": "core:team", "confidence": 0.8}
        result = v2.execute_embed(embed, {}, session_id="s1")
        assert "subject" not in result["payload"]["points"][0]["slots"]
        assert any("must be a list" in w for w in result["warnings"])


# ── E3 (issue #1535): atomic points + search_keys + speaker via source-turn ──

class TestE3Contract:
    def test_output_contract_has_e3_keys(self):
        for key in ("quote", "search_keys", "source_turn_id"):
            assert key in v2.OUTPUT_CONTRACT, f"contract missing {key}"
        # the contract's points block must carry all three STRUCTURALLY (the
        # schema tokens, not the trailing comments — comment text cannot
        # satisfy these assertions)
        pts_block = v2.OUTPUT_CONTRACT.split('"points":', 1)[1]
        pts_block = pts_block.split('\n  "operators":', 1)[0]
        assert '"quote": str|null' in pts_block
        assert '"search_keys": [str, ...]' in pts_block
        assert '"source_turn_id": int|null}' in pts_block

    def test_source_role_is_never_emitted(self):
        # review-gate fix (2026-08-20): plan docs patched to remove source_role
        for src in (v2.OUTPUT_CONTRACT, v2.S2_TMPL, v2.S4_TMPL):
            assert "source_role" not in src

    def test_atomicity_and_verbatim_value_rules_present(self):
        for tmpl in (v2.S2_TMPL, v2.S4_TMPL):
            assert "ATOMIC POINTS" in tmpl or "one claim per point" in tmpl
            assert "verbatim" in tmpl and "quote" in tmpl
            assert "USER VS ASSISTANT" in tmpl or "not a user fact" in tmpl


class TestE3SourceTranscript:
    def _edus(self):
        return [{"index": 0, "role": "user", "text": "my 5K best is 27:12"},
                {"index": 1, "role": "assistant", "text": "nice time"}]

    def test_transcript_injected_when_edus_present(self):
        p = v2.render_s2_prompt(edus=self._edus())
        assert "SOURCE TRANSCRIPT" in p
        assert "0: user: my 5K best is 27:12" in p
        assert "1: assistant: nice time" in p

    def test_s4_transcript_injected(self):
        p = v2.render_s4_prompt("story", {}, {}, edus=self._edus())
        assert "0: user:" in p

    def test_none_edus_renders_identical(self):
        base = v2.render_s2_prompt()
        # the injected BLOCK is absent (the rules text mentions the SOURCE
        # TRANSCRIPT concept — assert on the block header, not the phrase)
        assert "SOURCE TRANSCRIPT (turn-indexed" not in base

    def test_cap_omits_block(self, monkeypatch):
        monkeypatch.setattr(v2, "_SOURCE_TRANSCRIPT_CAP", 10)
        assert "SOURCE TRANSCRIPT (turn-indexed" not in v2.render_s2_prompt(edus=self._edus())

    def test_cap_boundary_at_length_included(self, monkeypatch):
        # over-cap omits; AT the cap the block is still included (> cap)
        edus = self._edus()
        text = v2._edus_to_text(edus)
        monkeypatch.setattr(v2, "_SOURCE_TRANSCRIPT_CAP", len(text))
        assert "SOURCE TRANSCRIPT (turn-indexed" in v2.render_s2_prompt(edus=edus)
        monkeypatch.setattr(v2, "_SOURCE_TRANSCRIPT_CAP", len(text) - 1)
        assert "SOURCE TRANSCRIPT (turn-indexed" not in v2.render_s2_prompt(edus=edus)

    def test_over_cap_render_identical_to_none(self, monkeypatch):
        # P2-4 fix: when the block is omitted (over cap) the render must be
        # byte-identical to the edus=None render — no stray "\n\n" tail
        monkeypatch.setattr(v2, "_SOURCE_TRANSCRIPT_CAP", 1)
        base = v2.render_s2_prompt()
        assert v2.render_s2_prompt(edus=self._edus()) == base
        s4 = v2.render_s4_prompt("story", {}, {}, edus=self._edus())
        assert s4 == v2.render_s4_prompt("story", {}, {})


class TestE3Resolution:
    # The quote anchors on a NON-first turn (index 1) so a degenerate
    # first-turn-default resolver cannot pass the resolution tests.
    EDUS = [{"index": 0, "role": "assistant", "text": "maybe try intervals for speed"},  # noqa: RUF012
            {"index": 1, "role": "user", "text": "my 5K best is 27:12"}]

    def _embed(self, **point_kwargs):
        p = {"content": "the user's 5K best is 27:12", "pointKind": "statement"}
        p.update(point_kwargs)
        return {"entities": [], "points": [p], "events": [], "operators": []}

    def test_quote_resolves_to_turn(self):
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12"),
                             {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["quote"] == "my 5K best is 27:12"
        assert pt["source_turn_id"] == 1
        assert pt["search_keys"] == []
        # atomicity negative control: a single-sentence point does NOT warn
        assert not any("ONE claim per point" in w for w in r["warnings"])

    def test_conflicting_model_index_deterministic_wins(self):
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id=0),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 1
        assert any("source_turn_id" in w for w in r["warnings"])

    def test_agreeing_model_index_no_warning(self):
        # advisory-confirm case: the model's index agrees with the verbatim
        # anchor → used, and no contradiction warning fires
        r = v2.execute_embed(self._embed(quote="maybe try intervals",
                                         source_turn_id=0),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 0
        assert not any("contradicts" in w for w in r["warnings"])

    def test_out_of_range_model_index_ignored(self):
        # branch 2's range guard: an out-of-range model index is skipped and
        # the deterministic anchor wins (silently — nothing to contradict)
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id=99),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 1

    def test_non_int_model_index_ignored(self):
        # a string model index is not an int → treated as absent; det wins
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id="1"),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 1

    def test_boolean_model_index_ignored(self):
        # isinstance(True, int) is True in Python — a JSON boolean must NOT
        # be treated as index 1 (type() is int guard; never guess)
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id=True),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 1

    def test_token_overlap_fallback_resolves(self):
        # branch 3: quote is a genuine paraphrase — NOT a verbatim substring
        # of any turn ("speed intervals" appears nowhere verbatim) — with
        # >= 0.6 token overlap against exactly one turn → that turn wins
        r = v2.execute_embed(self._embed(quote="speed intervals"),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] == 0

    def test_token_overlap_exactly_threshold_resolves(self):
        # the >= 0.6 boundary: exactly 0.6 overlap (3 of 5 tokens) resolves
        edus = [{"index": 0, "role": "user",
                 "text": "one two three six seven"},
                {"index": 1, "role": "user", "text": "a b c d e"}]
        r = v2.execute_embed(self._embed(quote="one two three four five"),
                             {}, session_id="s1", edus=edus)
        assert r["payload"]["points"][0]["source_turn_id"] == 0

    def test_token_overlap_tie_earlier_turn_wins(self):
        # equal max overlap across two turns → the EARLIER index wins (the
        # `ov > best_ov` first-match determinism contract)
        edus = [{"index": 0, "role": "user",
                 "text": "maybe try intervals for speed"},
                {"index": 1, "role": "user", "text": "intervals speed zzz"}]
        r = v2.execute_embed(self._embed(quote="speed intervals x"),
                             {}, session_id="s1", edus=edus)
        assert r["payload"]["points"][0]["source_turn_id"] == 0

    def test_below_threshold_fallback_is_none(self):
        # branch 3/4: no verbatim match and overlap < 0.6 everywhere → fail-open
        r = v2.execute_embed(self._embed(quote="totally unrelated topic"),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] is None
        assert any("no resolvable source turn" in w for w in r["warnings"])

    def test_duplicate_quote_first_turn_wins(self):
        # the same quote in two turns resolves to the EARLIER index (the
        # deterministic first-match contract)
        edus = [{"index": 0, "role": "user", "text": "my 5K best is 27:12"},
                {"index": 1, "role": "user", "text": "my 5K best is 27:12 again"}]
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12"),
                             {}, session_id="s1", edus=edus)
        assert r["payload"]["points"][0]["source_turn_id"] == 0

    def test_no_quote_no_index_is_none(self):
        r = v2.execute_embed(self._embed(), {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] is None
        assert any("no resolvable source turn" in w for w in r["warnings"])

    def test_empty_quote_in_range_model_index_used_with_warning(self):
        # D4 step 3 (plan): quote absent but the model emitted a plausible
        # in-range index → use it, with an "unverified" warning (never
        # silently trust an unanchored index; never guess beyond the turns)
        r = v2.execute_embed(self._embed(source_turn_id=1),
                             {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 1
        assert pt["quote"] == ""
        assert any("unverified" in w for w in r["warnings"])

    def test_empty_quote_out_of_range_index_is_none(self):
        # D4 step 3 boundary: an out-of-range model index with no quote is
        # NOT trusted — fail-open None (never guess)
        r = v2.execute_embed(self._embed(source_turn_id=99),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["source_turn_id"] is None

    def test_model_index_resolves_by_value_not_position(self):
        # P2-3: _edus_from_conversation drops empty-content turns while
        # preserving original indices — list position and index value can
        # diverge. The model's index must resolve to the TURN with that
        # index value, not the list slot. Here edus has indices [0, 2] and
        # len=2, so model_idx=1 is positionally in-range but names NO turn.
        # A positional lookup would read index-2's text ("my 5K best is
        # 27:12") and raise a SPURIOUS contradiction warning against the
        # correct deterministic match (det=2); the by-value fix sees an
        # empty m_turn and stays silent.
        edus = [{"index": 0, "role": "user", "text": "hello"},
                {"index": 2, "role": "user", "text": "my 5K best is 27:12"}]
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id=1),
                             {}, session_id="s1", edus=edus)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 2
        assert not any("contradicts" in w for w in r["warnings"])

    def test_agreeing_model_index_by_value_no_warning(self):
        # P2-3 positive control: the model's index names a turn BY VALUE that
        # contains the quote → deterministic match, no contradiction warning
        edus = [{"index": 0, "role": "user", "text": "hello"},
                {"index": 2, "role": "user", "text": "my 5K best is 27:12"}]
        r = v2.execute_embed(self._embed(quote="my 5K best is 27:12",
                                         source_turn_id=2),
                             {}, session_id="s1", edus=edus)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 2
        assert not any("contradicts" in w for w in r["warnings"])

    def test_search_keys_cleaned(self):
        # dedup + empty-drop are SILENT; the >60 entry exercises the warning
        # plumbing while the cleaned list stays deterministic
        r = v2.execute_embed(
            self._embed(search_keys=["personal best 5K", "27:12", "27:12", "",
                                     "x" * 61]),
            {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["search_keys"] == ["personal best 5K", "27:12"]
        assert any("search_keys" in w for w in r["warnings"])

    def test_search_keys_capped_at_four(self):
        r = v2.execute_embed(
            self._embed(search_keys=["a", "b", "c", "d", "e"]),
            {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["search_keys"] == ["a", "b", "c", "d"]
        assert any("capped at 4" in w for w in r["warnings"])

    def test_search_keys_non_list_warns(self):
        r = v2.execute_embed(self._embed(search_keys="personal best"),
                             {}, session_id="s1", edus=self.EDUS)
        assert r["payload"]["points"][0]["search_keys"] == []
        assert any("must be a list" in w for w in r["warnings"])

    def test_quote_capped_at_200(self):
        r = v2.execute_embed(self._embed(quote="q" * 250), {}, session_id="s1",
                             edus=self.EDUS)
        assert len(r["payload"]["points"][0]["quote"]) == 200

    def test_atomicity_soft_guard_warns_multi_sentence(self):
        # D1: the executable atomicity guard — a 2-sentence point warns
        # (atomicity is prompt-enforced + warn-guarded, never hard-blocked)
        r = v2.execute_embed(
            self._embed(content="the user's 5K best is 27:12. He trains daily."),
            {}, session_id="s1", edus=self.EDUS)
        assert any("ONE claim per point" in w for w in r["warnings"])
        # never hard-block: the compound point SURVIVES in the payload
        assert len(r["payload"]["points"]) == 1
        assert r["payload"]["points"][0]["content"] == \
            "the user's 5K best is 27:12. He trains daily."


# ── #2684 Slice B: verbatim value-spans on value-bearing points ───────────

class TestValueVerbSpan2684:
    """#2684: a VALUE-BEARING point carries its verbatim source span.

    The span is the ADDRESS of the point's own quote in the resolved turn —
    the thing the assembly can surface so a consumer re-reads the exact value
    instead of re-deriving it from a distillation (the aggregation-numerator
    class: "300" vs "100", "$60" vs "$12"). Only a VERBATIM anchor yields
    one; the overlap band resolves a turn about the claim, never the claim's
    words.
    """

    # The quote anchors on a NON-first turn so a degenerate "offset 0"
    # implementation cannot pass.
    EDUS = [{"index": 0, "role": "assistant", "text": "maybe try intervals for speed"},  # noqa: RUF012
            {"index": 1, "role": "user", "text": "my 5K best is 27:12"}]

    def _embed(self, content, **point_kwargs):
        p = {"content": content, "pointKind": "statement"}
        p.update(point_kwargs)
        return {"entities": [], "points": [p], "events": [], "operators": []}

    # ── the offset helper ───────────────────────────────────────────────

    def test_span_is_the_quote_offsets(self):
        assert v2._verbatim_span_in_turn(
            "my 5K best is 27:12", "my 5K best is 27:12") == (0, 19)

    def test_span_tolerates_whitespace_runs_and_returns_RAW_offsets(self):
        """The anchor test collapses whitespace; the span must map back to the
        RAW text's coordinates or it addresses the wrong words."""
        turn = "the value is\n480 ms under load"
        assert turn[13:19] == "480 ms"
        assert v2._verbatim_span_in_turn(turn, "480 ms") == (13, 19)
        assert v2._verbatim_span_in_turn(turn, "480   ms") == (13, 19)

    def test_span_is_case_insensitive_like_the_anchor(self):
        assert v2._verbatim_span_in_turn(
            "The TTL is 2 Hours", "the ttl is 2 hours") == (0, 18)

    def test_a_paraphrase_has_no_span(self):
        """The band is not proof of containment — a paraphrase must never get
        a fabricated address."""
        assert v2._verbatim_span_in_turn(
            "maybe try intervals for speed", "speed intervals") is None
        assert v2._verbatim_span_in_turn("anything", "") is None
        assert v2._verbatim_span_in_turn("", "anything") is None

    # ── the value-bearing gate + the emitted point ──────────────────────

    def test_value_bearing_detector_reuses_the_production_engine(self):
        for t in ("my 5K best is 27:12", "cost 400 dollars",
                  "twelve million events", "released 2026-09-19",
                  "the TTL is 2 hours"):
            assert v2._carries_value(t), t
        for t in ("the team prefers intervals", "no quantities here"):
            assert not v2._carries_value(t), t

    def test_value_bearing_point_carries_the_span(self):
        """ACCEPTANCE: the value-bearing point nails its value to the raw
        turn — offsets that address the quoted text verbatim."""
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12",
                        quote="my 5K best is 27:12"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        turn = self.EDUS[1]["text"]
        assert pt["source_turn_id"] == 1
        assert (pt["span_start"], pt["span_end"]) == (0, 19)
        assert turn[pt["span_start"]:pt["span_end"]] == "my 5K best is 27:12"
        assert not any("no source span" in w for w in r["warnings"])

    def test_span_addresses_the_value_inside_a_longer_turn(self):
        edus = [{"index": 0, "role": "user",
                 "text": "ok so my 5K best is 27:12, split 3:20 over 5k"}]
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12",
                        quote="my 5K best is 27:12"),
            {}, session_id="s1", edus=edus)
        pt = r["payload"]["points"][0]
        assert edus[0]["text"][pt["span_start"]:pt["span_end"]] == \
            "my 5K best is 27:12"

    def test_a_value_free_point_with_a_verbatim_quote_carries_the_span(self):
        """#5007 WIDENING: a value-free point's verbatim quote is addressable
        too. The span offsets the point's own source words; no value is
        required in the addressed text, and no false value-absence warning
        is emitted."""
        r = v2.execute_embed(
            self._embed("the team prefers intervals",
                        quote="maybe try intervals"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 0
        assert (pt["span_start"], pt["span_end"]) == (0, 19)
        assert self.EDUS[0]["text"][pt["span_start"]:pt["span_end"]] == \
            "maybe try intervals"
        assert not any("carries no value" in w for w in r["warnings"])

    def test_a_band_resolved_value_is_REPORTED_not_silently_unspanned(self):
        """The class #2817 measured: the value-bearing point resolves only by
        the >=0.6 overlap band, so it has no address. The absence must be
        LOUD — the band route is otherwise silent, and it misses by
        construction exactly when the value was rewritten."""
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12",
                        quote="speed intervals"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 0       # the band DID resolve a turn
        assert "span_start" not in pt
        assert any("token-overlap band, not a verbatim anchor" in w
                   for w in r["warnings"]), r["warnings"]

    def test_no_resolution_reuses_the_existing_anchor_warning(self):
        """A value-bearing point with NO resolvable turn is already loud (the
        E3 anchor warning) — the span branch must not double-report it."""
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12",
                        quote="totally unrelated topic"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] is None
        assert "span_start" not in pt
        assert any("no resolvable source turn" in w for w in r["warnings"])
        assert not any("token-overlap band" in w for w in r["warnings"])

    def test_empty_quote_model_index_path_carries_no_span(self):
        """The model-index route (empty quote + in-range index) has no
        verbatim text to address — no span, and not the band's warning
        either: the band was not consulted.

        The absence is still REPORTED, by the resolver that runs first —
        ``_value_verbatim_span`` cannot say it (its warning needs a non-empty
        quote), so this route's report is the D4 step-3 "unverified (empty
        quote)" message. Pinned because the census publishes "0 silent
        absences" and this is the branch that keeps the empty-quote class out
        of the silent-drop class (the corpus's own point carries no model
        index and takes the "no resolvable source turn" branch instead)."""
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12", source_turn_id=1),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 1
        assert "span_start" not in pt
        assert not any("token-overlap band" in w for w in r["warnings"])
        assert any("unverified (empty quote)" in w for w in r["warnings"]), (
            f"the empty-quote absence is no longer reported here: {r['warnings']} "
            "— the census's \"0 silent absences\" and runbook §2.2 depend on this "
            "warning; if the resolver stopped emitting it, that class IS a silent "
            "drop now")

    def test_span_is_all_or_nothing_on_the_payload(self):
        """A half span is not an address — the two offsets are written
        together or not at all (#5007's contract, enforced downstream)."""
        r = v2.execute_embed(
            self._embed("the user's 5K best is 27:12",
                        quote="my 5K best is 27:12"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert ("span_start" in pt) == ("span_end" in pt)
        assert pt["span_end"] > pt["span_start"] >= 0

    # ── a VERBATIM quote is not yet an address to the VALUE ─────────────

    def test_a_value_bearing_point_with_a_value_free_quote_gets_no_span_and_is_REPORTED(self):
        """VALUE-BEARING half unchanged by #5007: the quote can be verbatim and
        still OMIT the point's value (the model quoted the context sentence;
        the number lives elsewhere in the turn). Stamping those offsets hands
        a consumer text that holds no value, and a consumer cannot tell it
        apart from a real value span — an enumerate-then-sum numerator would
        read zero as if it had been resolved. So: no span, and a REPORTED
        class."""
        edus = [{"index": 0, "role": "user",
                 "text": "We shipped 300 units in March and it went well "
                         "overall. Next up is April."}]
        r = v2.execute_embed(
            self._embed("we shipped 300 units",
                        quote="it went well overall."),
            {}, session_id="s1", edus=edus)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 0     # anchored verbatim, not the band
        assert "span_start" not in pt and "span_end" not in pt
        assert any("the quoted text carries no value" in w
                   for w in r["warnings"]), r["warnings"]
        # the two ABSENCE classes are distinct — this is not the band route
        assert not any("token-overlap band" in w for w in r["warnings"])

    def test_every_stamped_span_addresses_its_verbatim_quote(self):
        """ACCEPTANCE (the invariant this slice exists for): whenever a span is
        stamped, re-reading the addressed text yields the point's own verbatim
        quote — and for a VALUE-BEARING point it still also yields a value.
        Pinned over the forms the value engine reads differently — the worded
        magnitude, the numeric-separator amount, the clock — because a gate
        that dropped THOSE would remove the address exactly where the span is
        the only carrier of the value (#2817)."""
        cases = [
            ("the user's 5K best is 27:12", "my 5K best is 27:12"),
            ("we ingested twelve million events",
             "we ingested twelve million events for Halcyon"),
            ("the crate weighed 1,234 kg", "the crate weighed 1,234 kg today"),
            ("the invoice was $1,200,000", "the invoice was $1,200,000 net"),
            ("the TTL is 2 hours", "the TTL is 2 hours, unchanged"),
        ]
        for content, quote in cases:
            edus = [{"index": 0, "role": "user", "text": quote}]
            r = v2.execute_embed(self._embed(content, quote=quote),
                                 {}, session_id="s1", edus=edus)
            pt = r["payload"]["points"][0]
            assert "span_start" in pt, (content, r["warnings"])
            addressed = quote[pt["span_start"]:pt["span_end"]]
            assert v2._carries_value(addressed), (content, addressed)
            assert addressed.lower() in " ".join(quote.lower().split())
            assert not any("carries no value" in w for w in r["warnings"])

    def test_a_value_free_point_with_a_band_resolved_quote_is_REPORTED(self):
        """#5007 widening keeps the absent-anchor report: a value-free point
        whose quote is not verbatim gets NO fabricated span, and the absence
        is named as the band-resolved class (same class the value-bearing
        route uses)."""
        r = v2.execute_embed(
            self._embed("the team prefers intervals",
                        quote="speed intervals"),
            {}, session_id="s1", edus=self.EDUS)
        pt = r["payload"]["points"][0]
        assert pt["source_turn_id"] == 0       # the band DID resolve a turn
        assert "span_start" not in pt and "span_end" not in pt
        assert any("token-overlap band, not a verbatim anchor" in w
                   for w in r["warnings"]), r["warnings"]

    def test_a_value_bearing_MINTED_endpoint_carries_the_span_or_says_it_cannot(
            self):
        """ACCEPTANCE, on the ONE emit site #2684 scoped but never gated: a
        minted operator endpoint is a statement **Point**, so a value-bearing
        one owes the same span-or-a-reported-absence as a model-emitted point.

        Neither half held before. The mint pre-pass spent its resolver call into
        a SCRATCH warnings list (the generic "no resolvable source turn" text
        describes an emitted point losing its E3 anchor, not a mint, so it was
        deliberately discarded) and never called ``_value_verbatim_span`` at
        all — so a value-bearing endpoint that WAS verbatim-anchored carried
        ``quote`` + ``source_turn_id`` and no address, and its band route
        carried no address AND said nothing (that function's band warning needs
        a non-empty quote, and the band route deliberately leaves the quote
        empty). Both legs measured on the shipped code: no span, no warning.

        The census cannot see this population — it reads the S2 receipts, and
        minted endpoints are created in S5 — so its "0 silent absences" was
        never a statement about them.
        """
        turn = "we cut latency by 20% last quarter and the team noticed"
        edus = [{"index": 0, "role": "user", "text": turn}]

        def mint(src):
            embed = {"entities": [], "points": [], "events": [],
                     "operators": [{"src": src, "dst": "the retro doc",
                                    "op_type": "IMPL"}]}
            r = v2.execute_embed(embed, RESOLVED_SEARCH, session_id="s1", edus=edus)
            return r, {p["content"]: p for p in r["payload"]["points"]}[src]

        # (a) verbatim-anchored and value-bearing -> a real address, re-readable
        _r, pt = mint("cut latency by 20%")
        addressed = turn[pt["span_start"]:pt["span_end"]]
        assert addressed == "cut latency by 20%", pt
        # NB: offset 0 is NOT degenerate here — `search_engine.py:1002-1003` says
        # "``span_start == 0`` is a REAL address and must survive, so the gate is
        # presence (``is not None``), never truthiness". So the invariant is a
        # RANGE, never `> 0`: this fixture prepends "we " (span 3), and a turn
        # that opens with the value legitimately stamps span (0, 18).
        assert 0 <= pt["span_start"] < pt["span_end"] <= len(turn)
        assert v2._carries_value(addressed)

        # (b) band-resolved (not verbatim) -> no address, and the absence is
        #     REPORTED rather than silent
        r, pt = mint("cut latency 20%")
        assert pt["source_turn_id"] == 0          # resolved by the band
        assert "span_start" not in pt and "span_end" not in pt
        assert any("value-bearing minted endpoint" in w and "no source span" in w
                   for w in r["warnings"]), r["warnings"]

        # (c) the value-free majority keeps its pre-change shape: a non
        #     value-bearing endpoint mints no span and gains no *span-absence*
        #     warning (its pre-change no-anchor warning stays — this endpoint
        #     resolves to no turn, so it never reaches the report at all)
        r, pt = mint("the retro cadence")
        assert "span_start" not in pt and "span_end" not in pt
        assert not any("minted endpoint" in w and "no source span" in w
                       for w in r["warnings"]), r["warnings"]

        # (d) …and so does a value-free endpoint on the BAND route, which is the
        #     leg that pins the report's VALUE guard: (c)'s endpoint resolves to
        #     NO turn, so it never reaches the mint site's report at all. Without
        #     `_carries_value(content)` this one gains a false "value-bearing
        #     minted endpoint … no source span" line — a fabricated absence in
        #     exactly the stream the #2684 census counts as "reported".
        #     Measured: patching `_carries_value` to True emits that line here.
        band_turn = [{"index": 0, "role": "user",
                      "text": "maybe try intervals for speed and cadence work"}]
        free = "the team prefers intervals for speed and cadence work"
        r = v2.execute_embed(
            {"entities": [], "points": [], "events": [],
             "operators": [{"src": free, "dst": "the retro doc",
                            "op_type": "IMPL"}]},
            RESOLVED_SEARCH, session_id="s1", edus=band_turn)
        pt = {p["content"]: p for p in r["payload"]["points"]}[free]
        assert not v2._carries_value(free)
        assert pt["source_turn_id"] == 0 and pt["quote"] == ""   # the band route
        assert "span_start" not in pt and "span_end" not in pt
        assert not any("value-bearing minted endpoint" in w
                       for w in r["warnings"]), r["warnings"]

    def test_a_verbatim_minted_anchor_with_no_value_in_its_quote_keeps_ITS_class(
            self):
        """ONE absence, reported as the class that actually happened.

        The mint site adds its absence text only when the shared gate reported
        NOTHING — otherwise a verbatim anchor whose quoted text carries no
        value (here: the value sits past the ``_MAX_QUOTE`` clamp, so the
        quote is real but value-free) would be reported TWICE and the second
        line would contradict the first: "resolved verbatim, but the quoted
        text carries no value" followed by "without a verbatim anchor". The
        two classes are deliberately distinct (#2684 Slice B) — re-anchoring
        cannot repair the first, the clamp or the endpoint's length can — so
        collapsing them sends a repairer to the wrong fix.
        """
        # A verbatim-anchored mint whose first _MAX_QUOTE chars hold no value;
        # the value is in the tail, i.e. outside the quote that gets stamped.
        content = ("we keep the retro notes short every single week "
                   * 6).strip() + " so we cut latency by 20%"
        turn = content[:v2._MAX_QUOTE] + " and the team noticed"
        assert not v2._carries_value(content[:v2._MAX_QUOTE])
        assert v2._carries_value(content)
        edus = [{"index": 0, "role": "user", "text": turn}]
        r = v2.execute_embed(
            {"entities": [], "points": [], "events": [],
             "operators": [{"src": content, "dst": "the retro doc",
                            "op_type": "IMPL"}]},
            RESOLVED_SEARCH, session_id="s1", edus=edus)
        pt = {p["content"]: p for p in r["payload"]["points"]}[content]
        assert "span_start" not in pt and "span_end" not in pt
        absences = [w for w in r["warnings"]
                    if "no source span" in w or "no verbatim anchor" in w]
        assert len(absences) == 1, absences
        assert "resolved verbatim in turn 0" in absences[0], absences[0]
        assert not any("minted endpoint" in w and "no source span" in w
                       for w in r["warnings"]), r["warnings"]


# ── The orchestrator (mock model, no LLM) ──────────────────────────────────

class TestOrchestrator:
    def test_model_exception_recorded_not_silent(self, monkeypatch):
        """Review fix (P1): a raising model must surface in errors, not be
        masked by the completion thread wrapper. M3 (#1524): an UNKNOWN-class
        exception is transient-safe → retried with backoff (sleep patched out
        here); the surfaced error is the final attempt's exception."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setattr(v2.time, "sleep", lambda _: None)

        class BoomModel(MockModel):
            def complete(self, *, system, user, max_tokens=None):
                raise RuntimeError("rate limited")

        conv = [{"role": "user", "content": "we decided X"}]
        out = v2.extract_session_v2(BoomModel([]), conv)
        assert any("rate limited" in e for e in out["errors"])
        assert out["error_census"]["transient_unknown"] >= 1

    def test_full_pipeline_mock(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X. The session revealed Y."
            if "GRAPH MAPPER" in system:
                return json.dumps(S2_FIXTURE)
            if "GAP REVIEWER" in system:
                return json.dumps(S2_FIXTURE)  # no gaps found
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        conv = [{"role": "user", "content": "we decided X"},
                {"role": "assistant", "content": "and Y follows"}]
        out = v2.extract_session_v2(MockModel(resp), conv)
        assert out["story_arc"], "S1 compiled story must exist"
        assert out["payload"] is not None
        assert out["payload"]["session_id"] == out["session_id"]
        assert out["payload"]["points"]
        assert out["search"]["degraded"] is True  # embedded backend honored
        assert out["errors"] == []
        assert out["stats"]["chunks"] == 1

    def test_empty_conversation(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        out = v2.extract_session_v2(MockModel([]), [])
        assert out["payload"] is None
        assert any("empty conversation" in w for w in out["warnings"])

    def test_session_date_anchors_s1_prompt(self, monkeypatch):
        """T1 (#1533): session_date threads into the S1 prompt — the DATE
        ANCHOR block carries the session date; S2/S4 render it too (with the
        D3 emission rules)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We shipped the migration on 2026-08-01."
            if "GRAPH MAPPER" in system:
                return json.dumps(S2_FIXTURE)
            if "GAP REVIEWER" in system:
                return json.dumps(S2_FIXTURE)
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        model = MockModel(resp)
        conv = [{"role": "user", "content": "we decided X"}]
        out = v2.extract_session_v2(model, conv, session_date="2026-08-01")
        assert out["errors"] == []
        s1 = model.calls[0][0]
        assert "DATE ANCHOR" in s1
        assert "today is `2026-08-01`" in s1
        s2 = next(s for s, _ in model.calls if "GRAPH MAPPER" in s)
        s4 = next(s for s, _ in model.calls if "GAP REVIEWER" in s)
        assert "DATE ANCHOR" in s2 and "today is `2026-08-01`" in s2
        assert "EVENT `startedAt`" in s2
        assert "DATE ANCHOR" in s4 and "today is `2026-08-01`" in s4
        assert "POINT `when`" in s4

    def test_undated_rendering_byte_identical(self, monkeypatch):
        """T2 (#1533): session_date=None/"" keeps prompts byte-identical to
        pre-E1 — no date text in S1/S2/S4; the anchor renders to "" when
        undated (the regression guard for the prompt insert)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GRAPH MAPPER" in system:
                return json.dumps(S2_FIXTURE)
            if "GAP REVIEWER" in system:
                return json.dumps(S2_FIXTURE)
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        conv = [{"role": "user", "content": "we decided X"}]
        for sd in (None, ""):
            model = MockModel(resp)
            out = v2.extract_session_v2(model, conv, session_date=sd)
            assert out["errors"] == []
            for system, _ in model.calls:
                assert "DATE ANCHOR" not in system
                assert "today is" not in system
                assert "2026-08-01" not in system
        # byte-identical rendering at the prompt level: the {date_anchor}
        # placeholder renders to ZERO bytes when undated (S1 exactly equals
        # the template with the placeholder erased)
        assert v2._date_anchor(None) == ""
        assert v2._date_anchor("") == ""
        baseline_s1 = (v2.S1_TMPL
                       .replace("{memory_granularity}", v2._granularity_text())
                       .replace("{date_anchor}", ""))
        undated_s1 = (v2.S1_TMPL
                      .replace("{memory_granularity}", v2._granularity_text())
                      .replace("{date_anchor}", v2._date_anchor(None)))
        assert undated_s1 == baseline_s1, "undated S1 must be byte-identical"
        assert v2.render_s2_prompt(session_date=None) == \
            v2.render_s2_prompt(session_date="")
        assert v2.render_s4_prompt("STORY", {}, S2_FIXTURE,
                                   session_date=None) == \
            v2.render_s4_prompt("STORY", {}, S2_FIXTURE, session_date="")

    def test_chunked_compile_pipeline(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        edus = [{"role": "user", "content": f"fact {i}"} for i in range(6)]

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X. The session revealed Y."
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(MockModel(resp), edus, chunk_size=2)
        assert out["stats"]["chunks"] == 3
        # compiled story dedups the repeated sentence
        assert out["story_arc"].count("We believed X.") == 1
        assert out["payload"] is not None

    def test_verbatim_state_value_survives_pipeline(self, monkeypatch):
        """E2 (Task 5, E2E-5 unit analog): the KU needle — "my personal
        best 5K time is 27:12" — survives extraction VERBATIM: value in
        content + quote, tier:"A", survives the S4 pass (empty gap list →
        S2 kept), the assistant-suggestion-only negative holds, and the
        owner invariant is honored (the raw conversation is NEVER mutated
        by S1–S5 — extraction never replaces verbatim evidence)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return ("The user stated a personal best: my personal best 5K "
                        "time is 27:12. The assistant suggested interval training.")
            if "GRAPH MAPPER" in system:
                return json.dumps({
                    "entities": [], "events": [],
                    "points": [{
                        "content": "my personal best 5K time is 27:12",
                        "pointKind": "statement", "about_entities": [],
                        "tier": "A",
                        "quote": "my personal best 5K time is 27:12",
                    }],
                    "operators": [], "chain_notes": [], "link_before_create": []})
            if "GAP REVIEWER" in system:
                # empty gap list → the pipeline keeps the S2 list (existing
                # deterministic backstop) — the Tier-A point survives S4
                return json.dumps({"entities": [], "events": [], "points": [],
                                   "operators": [], "chain_notes": [],
                                   "link_before_create": []})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        conv = [{"role": "user", "content": "my personal best 5K time is 27:12"},
                {"role": "assistant", "content": "consider interval training"}]
        out = v2.extract_session_v2(MockModel(resp), conv)
        assert out["errors"] == []
        pt = next(p for p in out["payload"]["points"])
        assert "27:12" in pt["content"]                       # value verbatim, not compressed
        assert "27:12" in pt["quote"]                         # verbatim source retained
        assert pt["tier"] == "A"
        # owned negative: the assistant suggestion is NOT a user fact here
        assert "interval training" not in pt["content"]
        # owner invariant: extraction NEVER replaces verbatim evidence —
        # the raw conversation is untouched by S1–S5
        assert conv == [{"role": "user", "content": "my personal best 5K time is 27:12"},
                        {"role": "assistant", "content": "consider interval training"}]


# ── A′ (#1695 Task 2): label-order randomization hook ────────────────────

# The canonical kind order (insertion order of build_master_list) — the
# golden the env-unset render must match byte-for-byte.
def _canonical_verbose_render():
    return v2._render_master_verbose(v2.build_master_list())


class TestLabelOrder:
    def test_env_unset_default_order_byte_identical(self, monkeypatch):
        """Regression pin: TORTOISE_LABEL_ORDER unset → the render is
        byte-identical to the canonical (pre-shuffle) order, through the
        _render_master dispatcher."""
        monkeypatch.delenv("TORTOISE_LABEL_ORDER", raising=False)
        monkeypatch.delenv("TORTOISE_LABEL_ORDER_SEED", raising=False)
        assert v2._label_order_rng("any story") is None
        assert v2._render_master(v2.build_master_list()) == _canonical_verbose_render()

    def test_seeded_shuffle_deterministic_per_story(self, monkeypatch):
        """Same story → same seeded shuffle; different story → different
        order (the A′ paired re-run contract)."""
        monkeypatch.setenv("TORTOISE_LABEL_ORDER", "shuffle")
        m = v2.build_master_list()
        r1 = v2._render_master_verbose(m, v2._label_order_rng("story A"))
        r2 = v2._render_master_verbose(m, v2._label_order_rng("story A"))
        assert r1 == r2, "same story must reproduce the same kind order"
        r3 = v2._render_master_verbose(m, v2._label_order_rng("story B"))
        keys = lambda r: [ln for ln in r.split("\n") if ln.startswith("- core:")]  # noqa: E731
        assert keys(r1) != keys(r3), "different stories must shuffle differently"
        assert len(keys(r1)) == len(keys(r3))

    def test_env_seed_override_deterministic_across_stories(self, monkeypatch):
        """TORTOISE_LABEL_ORDER_SEED pins the order across stories (the
        A/B's per-arm order confound control)."""
        monkeypatch.setenv("TORTOISE_LABEL_ORDER", "shuffle")
        monkeypatch.setenv("TORTOISE_LABEL_ORDER_SEED", "7")
        m = v2.build_master_list()
        r1 = v2._render_master_verbose(m, v2._label_order_rng("story A"))
        r2 = v2._render_master_verbose(m, v2._label_order_rng("story B"))
        assert r1 == r2, "the env seed overrides the story-derived seed"

    def test_shuffle_reorders_kind_groups_only(self, monkeypatch):
        """Only the KIND vocabulary randomizes — hint blocks (chains,
        user-personal-state, memory-granularity, carve-out) keep their
        canonical positions (byte-identical outside the kind groups)."""
        monkeypatch.setenv("TORTOISE_LABEL_ORDER", "shuffle")
        m = v2.build_master_list()
        plain = v2._render_master_verbose(m)
        shuffled = v2._render_master_verbose(m, v2._label_order_rng("s"))
        for marker in ("CHAINS (the business logic",
                       "USER-PERSONAL-STATE VOCABULARY",
                       "MEMORY GRANULARITY (what to keep",
                       "STATE-VALUE CARVE-OUT"):
            assert plain.index(marker) == shuffled.index(marker)

    def test_compact_render_shuffles_too(self, monkeypatch):
        """Label-order randomization ships in ALL render modes; the compact
        env-unset render stays byte-identical to its canonical form."""
        m = v2.build_master_list()
        compact_canonical = v2._render_master_compact(m, "story")
        monkeypatch.setenv("TORTOISE_LABEL_ORDER", "shuffle")
        r1 = v2._render_master_compact(m, "a", v2._label_order_rng("x"))
        r2 = v2._render_master_compact(m, "a", v2._label_order_rng("x"))
        assert r1 == r2
        assert r1 != compact_canonical

    def test_s2_prompt_uses_shuffled_master(self, monkeypatch):
        """The end-to-end hook: render_s2_prompt picks up the shuffle via
        _render_master when the env is set; byte-identical when unset."""
        m = v2.build_master_list()
        baseline = v2.render_s2_prompt(m)
        monkeypatch.setenv("TORTOISE_LABEL_ORDER", "shuffle")
        a = v2.render_s2_prompt(m)
        b = v2.render_s2_prompt(m)
        assert a == b
        assert a != baseline  # the shuffle reorders the kind vocabulary


# ── #1695 Task 5: the classify-later stage (flag-on pipeline) ─────────────

CLASSIFY_SPEC = {
    "dev:issue": {"text": "dev:issue: A tracked work item (synonyms: ticket)",
                   "section": "objects", "description": "A tracked work item",
                   "synonyms": ["ticket"], "examples": [],
                   "nearMisses": ["dev:code"]},
    "dev:code": {"text": "dev:code: Source code that implements features",
                  "section": "objects", "description": "Source code",
                  "synonyms": [], "examples": [], "nearMisses": []},
    "core:plan": {"text": "core:plan: A plan state (commitment-state family)",
                   "section": "objects", "description": "A plan state",
                   "synonyms": [], "examples": [], "nearMisses": []},
    "core:workflow": {"text": "core:workflow: A reusable procedural sequence",
                       "section": "objects", "description": "A reusable sequence",
                       "synonyms": [], "examples": [], "nearMisses": []},
    "core:occurrence": {"text": "core:occurrence: A done-state event",
                         "section": "events", "description": "An occurrence",
                         "synonyms": [], "examples": [], "nearMisses": []},
    "statement": {"text": "statement: A durable belief or claim",
                   "section": "points", "description": "A claim",
                   "synonyms": [], "examples": [], "nearMisses": []},
}

_CLASSIFY_KEYWORDS = ("ticket", "code", "plan", "workflow", "occurrence", "claim")


class _KeywordEncoder:
    """One-hot fixture encoder shared with tests/test_kind_classifier.py."""

    def encode(self, texts):
        import numpy as np
        out = np.zeros((len(texts), len(_CLASSIFY_KEYWORDS)))
        for i, t in enumerate(texts):
            low = str(t).lower()
            for j, kw in enumerate(_CLASSIFY_KEYWORDS):
                if kw in low:
                    out[i, j] = 1.0
        return out, False


class _BoomEncoder:
    """Fail-open pin: encode() raises — the pipeline must never break."""

    def encode(self, texts):
        raise RuntimeError("embedder down")


def _stub_classifier(model=None, encoder=None, llm_tail=False):
    from tortoise.kind_classifier import KindClassifier
    from tortoise.kind_index import KindIndex
    return KindClassifier(encoder=encoder or _KeywordEncoder(),
                          index=KindIndex.build(CLASSIFY_SPEC,
                                                encoder=_KeywordEncoder(),
                                                persist=False),
                          model=model, llm_tail=llm_tail)


def _hand_built_master() -> dict:
    """The core-only golden's source of truth: a HAND-BUILT master list with
    FIXED dict order — zero dependency on installed packs or on the pack-
    manifest glob order (build_master_list()'s memory_granularity order
    follows the filesystem readdir order of packs/*/manifest.yaml, which
    differs across platforms: macOS HFS/APFS vs Linux ext4). The byte-pinned
    golden fixture is generated from THIS dict and nothing else, so the
    golden test is platform-independent. pack_kinds and chains are retained
    for build_master_list() shape parity — the core-only render omits them
    (asserted in test_core_only_render_byte_pinned_golden)."""
    return {
        "objects": {
            "core:Project": "A project",
            "core:WorkItem": "A unit of work",
            "core:Problem": "A deviation between actual and desired state — "
                            "problem-family parent (2026-08-31)",
            # #16895: core:tag & core:user stay seeded/readable as deprecated
            # concepts but leave the active extraction chooser (#15783/#16895).
            "core:skill": "A skill",
            "core:tool": "A tool, CLI, or utility",
            "core:workflow": "A reusable procedural sequence",
            "core:agreement": "An agreement",
            "core:standard": "A standard, spec, or canonical reference",
            "core:other": "No fitting kind - the explicit uncertain bucket",
            "core:strategy": "A strategy state (commitment-state family)",
            "core:plan": "A plan state (commitment-state family)",
            "core:goal": "A goal state (commitment-state family)",
            "core:target": "A target state (commitment-state family)",
            "core:indicator": "An indicator definition — what is measured (unit, "
                              "source, cadence, owner); carries no pass/fail",
            # #15642 (owner ruling 2026-12-09): `outcome` is a core Object kind —
            # the REALISED end state. The hand-built master mirrors the core
            # vocabulary, so a kind added to it belongs here too, or this golden
            # stops being a rendering of what the product actually offers.
            "core:outcome": "An outcome — the REALISED end state: what actually "
                            "changed and why, as distinct from the goal it was "
                            "intended to reach and the indicator that measures "
                            "it. An outcome may match a goal or diverge widely "
                            "from it (it can be positive or negative). When a "
                            "pre-stated goal is reached, update its status "
                            "(goalState: met) AND record the outcome as the "
                            "realised result, linked to the goal or Event that "
                            "brought it about when applicable — a goal's status "
                            "alone is not a substitute for an outcome. Output "
                            "is the direct thing produced (carried by the "
                            "`produces` edge), distinct from the realised "
                            "outcome",
            # #14936 (owner ruling 2026-12-12): `rule` is a core Object kind —
            # an atomic, durable operational directive or invariant, distinct
            # from the `core:standard` it is most often confused with. Mirrored
            # here for the same reason as `outcome` above.
            "core:rule": "An atomic, durable operational directive or invariant "
                         "governing how people, teams, or systems act (distinct "
                         "from core:standard)",
            # #16871: core:risk is an additional core:objectTypes concept
            # (promoted from dev:risk, which stays a read alias), mirrored here
            # because the production brief now carries it in the core master.
            "core:risk": "An identified hazard or exposure that has not yet "
                         "become an incident (distinct from core:Problem, a "
                         "realised deviation)",
            "core:budget": "Spending envelope, cost cap, or financial "
                           "allocation for a project or organization",
        },
        "subjects": {
            "core:organization": "An organization — a company, agency, or "
                                 "other collective entity",
            "core:team": "A team — a group of people working together toward "
                         "shared goals",
            "core:role": "A role — a defined function or position held by a "
                         "person or a team",
            "core:legalPerson": "A legal person — an entity with legal "
                                "standing (company, foundation, org)",
            "core:naturalPerson": "A natural person — an individual human "
                                  "being",
            # #15707 (owner ruling 2026-12-09, 4C): `agent` is an actor
            # identity — a §5 SUBJECT kind, not an Object kind. Order matches
            # `extractor_v2.SUBJECTS` (the production master's insertion order).
            "core:agent": "An agent — a non-human actor (a software/AI agent) "
                          "whose assertions can be attributed; not a person "
                          "and not a tool: the identity that asserted, not "
                          "the mechanism that ran",
        },
        "points": {
            "statement": "A rationale — a justification, or an argument for "
                         "or against, another entity (including Points); or "
                         "bearing on the relevance between entities via the "
                         "operator (a mitigation or a relevance boost)",
        },
        "events": {
            "core:decision": "A commitment event — a choice made with "
                              "reasons that resolves confidence",
            "core:occurrence": "An occurrence — something that happened at a "
                                "point in time",
            "core:deployment": "A deployment event — a product or release "
                               "shipped to an environment",
            "core:review": "A review event — a review of work, code, plan, or "
                           "content",
            "core:meeting": "A meeting event — a gathering that changed or "
                            "confirmed state",
            "core:experiment": "An experiment event — a test or calibration "
                               "run with measured results",
            "core:friction": "A friction event — a discovered obstacle, pain "
                             "point, or workflow failure",
            "core:milestone": "A milestone event — a dated achievement or "
                              "checkpoint reached",
        },
        # #10061 / #16667 (owner-ruled SKOS `Concept.behavior.altitude`): the
        # core kinds' effective altitude tiers, mirrored from the production
        # master (`_compute_master_altitudes` resolves each kind's altitude
        # through the concept cache; the CORE kinds' altitudes are seeded in
        # `tortoise/skos_type_seeder.py` — `_root_altitudes` (core:Subject →
        # spine, core:Event → ops, inherited by their members),
        # `core_obj_altitudes` and `core_event_altitudes` — not in any pack
        # manifest).
        # The hand-built master must carry the SAME grouping (core kinds only;
        # `_render_master_core_only` filters to objects ∪ subjects ∪ events
        # anyway) or the FIX K production-render comparison reds on the shipped
        # ALTITUDE TIERS section. Order matches `_compute_master_altitudes`'
        # iteration (objects → subjects → events), and the tier order is the
        # renderer's own (`spine`, `execution`, `ops`).
        "altitude_groups": {
            "spine": ["core:skill", "core:tool", "core:workflow",
                      "core:agreement", "core:standard", "core:strategy",
                      "core:plan", "core:goal", "core:target", "core:indicator",
                      "core:outcome", "core:rule", "core:budget",
                      "core:organization",
                      "core:team", "core:role", "core:legalPerson",
                      "core:naturalPerson", "core:agent", "core:decision"],
            "execution": ["core:Project", "core:experiment", "core:milestone"],
            "ops": ["core:WorkItem", "core:Problem", "core:risk",
                    "core:occurrence", "core:deployment", "core:review",
                    "core:meeting", "core:friction"],
        },
        "pack_kinds": {
            # Representative only — the core-only render drops the whole
            # section (pack vocabulary is typed by the classify-later stage).
            "dev:issue": "A unit of tracked work",
        },
        "chains": {
            "epicToCode": {"path": ["epic", "issue", "code"],
                            "note": "Work decomposition"},
        },
        "user_personal_state": {
            "personal_best": "A personal record/achievement VALUE — times, "
                             "distances, scores, quantities ('my personal best "
                             "5K time is 27:12'). The VALUE is the fact; "
                             "retain it verbatim.",
            "schedule": "A recurring commitment VALUE — regular times, days, "
                         "frequencies ('gym at 6pm', 'standup at 9:30'). The "
                         "TIME is the fact; retain it verbatim.",
            "preference": "A stated preference/choice VALUE — likes, "
                           "dislikes, defaults, chosen options ('prefers dark "
                           "mode', 'coffee not tea'). The CHOICE is the fact; "
                           "retain it verbatim.",
        },
        # FIXED order (agent-ops, dev, marketing, pm, portfolio,
        # product-strategy, venture) — the golden pins THIS order; it is
        # independent of the packs' readdir order.
        "memory_granularity": {
            "agent-ops": "Durable: the rule text, the situation that created it, "
                          "and the reasoning that supports or undermines it. "
                          "Ephemeral: rule mechanics, approval logistics, "
                          "tool-specific workarounds.",
            "dev": "Durable: problem-family reasoning — incident root causes and "
                   "the chosen vs rejected mitigations; debt items with "
                   "cost-of-delay framing (velocity tax, incident risk, owner); "
                   "theme/epic allocation decisions; the delivery flow shape "
                   "(theme → epic → issue → PR → deployment). Ephemeral: "
                   "issue/PR numbers, CI status, test counts, commit hashes, "
                   "tool workarounds, sprint mechanics.",
            # #16871 — the finance and gtm composable packs' granularity,
            # verbatim from their manifests.
            "finance": "Durable: how revenue is generated and which goals, "
                       "indicators, and targets measure each revenue stream. "
                       "Ephemeral: individual invoices, payment dates, and "
                       "accounting line items.",
            "gtm": "Durable: commercial deal terms, the customer and offer a "
                   "deal binds, the profile of customers the offers target, "
                   "and the external System-of-Record mapping boundary — "
                   "Accounts map to product-strategy:customer, Opportunities / "
                   "Deals map to gtm:deal, segments / lists map to "
                   "product-strategy:customerSegment or gtm:icp, and material "
                   "named stakeholders map to core:naturalPerson / core:role, "
                   "all linked via externalIds. Ephemeral: meeting scheduling, "
                   "call notes, pipeline mechanics, and bulk individual "
                   "end-users / leads / contact rows — those stay in external "
                   "systems of record and are referenced only via :Source "
                   "provenance anchors and Indicator readings.",
            "marketing": "Durable: campaign strategy — which "
                          "campaigns/channels/audiences are being pursued and "
                          "why, the positioning decisions, the reasoning, the "
                          "distilled marketing:talkingPoint claims with their "
                          "EP confidence/variance and invalidation lifecycle, "
                          "the actual content pieces (they ARE the product), "
                          "the metric snapshots showing whether a strategy is "
                          "working, and the external System-of-Record mapping "
                          "boundary — audience segments map to "
                          "marketing:audience or product-strategy:customerSegment, "
                          "material commercial parties map to "
                          "product-strategy:customer, and material named "
                          "stakeholders map to core:naturalPerson / core:role, "
                          "all linked via externalIds. Ephemeral: publishing "
                          "mechanics, scheduling logistics, and bulk individual "
                          "end-users / leads / contact rows — those stay in "
                          "external systems of record and are referenced only "
                          "via :Source provenance anchors and Indicator readings. "
                          "Raw daily post bodies, reply text, and bulk "
                          "competitor scrapes stay outside Tortoise in DMeer "
                          "Tier-1 SQLite (D4); only distilled talking points, "
                          "edit-drift telemetry, and aggregate metric snapshots "
                          "enter.",
            "pm": "Durable: plan/goal/target state — what was decided, what's "
                   "committed, the reasoning, and milestone outcomes. "
                   "Ephemeral: card/board status, sprint burndown, assignment "
                   "logistics, issue triage.",
            # #9663 — the portfolio overlay's granularity, verbatim from
            # packs/investment-portfolio-manager/manifest.yaml.
            "portfolio": "Durable: the mandate a position or target is bound "
                         "to and its current status; the weight each class, "
                         "sector or geography is steered toward and the "
                         "benchmark it is measured against; when each "
                         "position was last marked, by whom and as of which "
                         "date. Ephemeral: market commentary, macro "
                         "narrative, the arithmetic of a mark, and "
                         "restatements of a target or mandate already "
                         "recorded.",
            "product-strategy": "Durable: the productDelivery chain itself — "
                                 "which JTBDs/use-cases/features are being "
                                 "pursued, the chosen vs rejected options at "
                                 "each step, and the reasoning (what supports, "
                                 "undermines, tempers each choice). A customer "
                                 "/ competitor / market fact is durable if it "
                                 "changes a decision, along with the external "
                                 "System-of-Record mapping boundary — level-1 "
                                 "market / demand groupings map to "
                                 "product-strategy:customerSegment or "
                                 "product-strategy:market, level-2 Accounts / "
                                 "Companies map to product-strategy:customer, "
                                 "Deals / Opportunities map to gtm:deal, and "
                                 "material named stakeholders map to "
                                 "core:naturalPerson / core:role, all linked "
                                 "via externalIds. Ephemeral: ticket status, "
                                 "sprint mechanics, meeting logistics, and bulk "
                                 "individual end-users / leads / contact rows "
                                 "— those stay in external systems of record "
                                 "and are referenced only via :Source "
                                 "provenance anchors and Indicator readings.",
            "venture": "Durable: the current position of each stake, "
                       "programme, asset, funding agreement, tranche, condition "
                       "and action item; the reason it is where it is; which "
                       "conditions are still open; who owns which action item "
                       "and by when. Ephemeral: meeting logistics, attendance, "
                       "scheduling, pleasantries, and superseded restatements "
                       "of a state already recorded.",
        },
    }


class TestClassifyStage:
    """The flag-on pipeline: stage order, kind-preservation re-stamp, slot
    re-key, sentinel terminal, census wiring; and the flag-off
    byte-identity regression."""

    def _run(self, monkeypatch, s2_body, s4_body=None, session_id="fixed-s1",
             kind_classifier=None, story="We shipped the ticket fix."):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return story
            if "GRAPH MAPPER" in system:
                return json.dumps(s2_body)
            if "GAP REVIEWER" in system:
                return json.dumps(s4_body if s4_body is not None else {
                    "entities": [], "events": [], "points": [],
                    "operators": [], "chain_notes": [],
                    "link_before_create": []})
            raise AssertionError(f"unexpected system prompt: {system[:50]}")

        conv = [{"role": "user", "content": story}]
        return v2.extract_session_v2(MockModel(resp), conv, session_id=session_id,
                                     kind_classifier=kind_classifier)

    def test_flag_on_happy_path_assigns_pack_kinds(self, monkeypatch):
        """S2 emits pack-domain entities as 'unclassified'; the classifier
        assigns real kinds that land in the payload (no minted kinds)."""
        s2 = {"entities": [
            {"name": "the ticket fix", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [],
            "points": [{"content": "the claim is durable",
                         "pointKind": "unclassified", "about_entities": []}]}
        out = self._run(monkeypatch, s2, kind_classifier=_stub_classifier())
        assert out["classify_later"]["enabled"] is True
        assert out["classify_later"]["s2"]["assigned_knn"] >= 1
        kinds = {e["kind"] for e in out["payload"]["entities"]}
        assert "dev:issue" in kinds  # the classifier's kind, not unclassified
        assert "unclassified" not in kinds
        assert not out["minted_kinds"]
        assert out["errors"] == []

    def test_pack_event_kind_survives_execute_embed(self):
        """FIX A candidate/write-gate alignment: a classifier-assigned pack
        event kind (pm eventKinds — declared but kindDefs-less) is writable
        at execute_embed — it survives unwritten-repaired (and is not flagged
        minted), while a genuinely minted kind still repairs + flags."""
        embed = {"entities": [], "events": [
            {"content": "a card was created",
             "eventKind": "pm:cardCreated", "about_entities": []},
            {"content": "totally minted",
             "eventKind": "totally:madeup", "about_entities": []},
        ], "points": [], "operators": [], "chain_notes": [],
            "link_before_create": []}
        res = v2.execute_embed(embed, {}, session_id="s1")
        kinds = {e["content"]: e["eventKind"] for e in res["payload"]["events"]}
        assert kinds["a card was created"] == "cardCreated", \
            "pack event kind survives execute_embed unwritten-repaired"
        assert kinds["totally minted"] == "occurrence"
        assert not any("pm:cardCreated" in m for m in res["minted_kinds"]), \
            "the writable pack event kind is not flagged minted"
        assert any("totally:madeup" in m for m in res["minted_kinds"])

    def test_pack_object_kind_survives_execute_embed(self):
        """FIX M candidate/write-gate alignment: a classifier-assigned pack
        object/document kind (dev:apiSpec, pm:kanbanBoard, marketing:keyword —
        declared but kindDefs-less, synthesized into the index's "objects"
        section) is writable at execute_embed — it survives un-repaired and
        is not flagged minted, while a genuinely minted kind still repairs
        + flags."""
        embed = {"entities": [
            {"name": "the api spec", "kind": "dev:apiSpec",
             "lifecycle": "created", "supersedes": None, "note": None},
            {"name": "the kanban board", "kind": "pm:kanbanBoard",
             "lifecycle": "created", "supersedes": None, "note": None},
            {"name": "the keyword", "kind": "marketing:keyword",
             "lifecycle": "created", "supersedes": None, "note": None},
            {"name": "totally minted", "kind": "totally:madeup",
             "lifecycle": "created", "supersedes": None, "note": None},
        ], "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        res = v2.execute_embed(embed, {}, session_id="s1")
        kinds = {e["name"]: e["kind"] for e in res["payload"]["entities"]}
        assert kinds["the api spec"] == "dev:apiSpec", \
            "synthesized object kind survives execute_embed un-repaired"
        assert kinds["the kanban board"] == "pm:kanbanBoard"
        assert kinds["the keyword"] == "marketing:keyword"
        assert kinds["totally minted"] == "core:other"
        assert not any(m for m in res["minted_kinds"]
                       if "dev:apiSpec" in m or "pm:kanbanBoard" in m
                       or "marketing:keyword" in m), \
            "the writable pack object kinds are not flagged minted"
        assert any("totally:madeup" in m for m in res["minted_kinds"])
        # the report alone agrees: only the genuine minted kind is flagged
        clean = {"entities": [
            {"name": "the api spec", "kind": "dev:apiSpec"},
            {"name": "the kanban board", "kind": "pm:kanbanBoard"},
            {"name": "the keyword", "kind": "marketing:keyword"},
        ], "events": [], "points": []}
        assert v2._minted_kind_report(clean) == []

    def test_5202_entity_kind_normalizes_to_the_declared_spelling(self):
        """#5202: a case-fold hit in the entity gate resolves to the DECLARED
        spelling instead of storing the model's own text — `core:workItem` was
        accepted un-repaired and written verbatim beside its canonical twin in
        the production census — and a kind whose namespace does not declare it
        (`dev:tool`, `acme:team`) falls back to the family fallback instead of
        being re-namespaced (promoting a foreign kind into a core Subject kind
        is the #1370 bypass)."""
        embed = {"entities": [
            {"name": "the retry fix", "kind": "core:workItem"},
            {"name": "the tool", "kind": "dev:tool"},
            {"name": "the foreign team", "kind": "acme:team"},
        ], "events": [], "points": [], "operators": [],
            "chain_notes": [], "link_before_create": []}
        embed["points"] = [{"content": "The retry fix shipped.", "pointKind": "statement",
                            "slots": {"subject": [{"name": "the retry fix", "kind": "core:workitem",
                                                   "confidence": 0.9}]}}]
        res = v2.execute_embed(embed, {}, session_id="s1")
        kinds = {e["name"]: e["kind"] for e in res["payload"]["entities"]}
        assert kinds["the retry fix"] == "core:WorkItem"
        assert kinds["the tool"] == "core:other"
        assert kinds["the foreign team"] == "core:other"
        assert not any("core:workItem" in m for m in res["minted_kinds"])
        # the slot lane agrees: a case variant in a slot resolves the same way
        slots = res["payload"]["points"][0]["slots"]
        assert slots["object"][0]["kind"] == "core:WorkItem"

    def test_5202_every_declared_entity_kind_is_admitted_by_the_door(self):
        """#5202 alignment: the extractor's declared spellings and the
        Layer-1 object-kind vocabulary are compiled from the same sources, so
        the producer can never emit a kind the door refuses (a narrower door
        would 422 our own captures) — on the ungated union, on graph-gated
        vocabularies, and with a tenant-manifest overlay."""
        from tortoise.commit_schema import compile_vocab
        from tortoise.value_extractor import compile_value_brief
        tenant_hr = (
            "namespace: tenant-hr\nname: Tenant HR\nversion: 0.1.0\n"
            "tier: free\nontology:\n  extends: core\n"
            "  objectKinds:\n  - jobOpening\n"
            "  eventKinds:\n  - onboardingDone\n")
        gates = (None, frozenset({"dev"}), frozenset({"finance"}))
        for gate in gates:
            if gate is None:
                master = v2.build_master_list()
            else:
                master = v2._build_master_from_brief(
                    compile_value_brief(installed_namespaces=gate),
                    installed_namespaces=gate)
            vocab = compile_vocab(installed_namespaces=gate)
            declared = set(
                v2._object_kind_canonical(master).exact.values())
            assert declared <= set(vocab.object_kinds), \
                sorted(declared - set(vocab.object_kinds))[:10]
        tenant_gate = frozenset({"tenant-hr"})
        tenant_manifests = {"tenant-hr": tenant_hr}
        tenant_brief = compile_value_brief(
            tenant_manifests=tenant_manifests,
            installed_namespaces=tenant_gate)
        tenant_master = v2._build_master_from_brief(
            tenant_brief, installed_namespaces=tenant_gate)
        tenant_vocab = compile_vocab(
            installed_namespaces=tenant_gate,
            tenant_manifests=tenant_manifests)
        tenant_declared = set(
            v2._object_kind_canonical(tenant_master).exact.values())
        assert "tenant-hr:jobOpening" in tenant_declared
        assert tenant_declared <= set(tenant_vocab.object_kinds), \
            sorted(tenant_declared - set(tenant_vocab.object_kinds))[:10]
        assert "onboardingDone" in tenant_vocab.event_kinds
        assert "tenant-hr:onboardingDone" in tenant_vocab.event_kinds

    def test_point_item_never_assigned_pack_point_kind(self, monkeypatch):
        """FIX A: a point item is never assigned a pack point kind — the
        index's "points" section contains ONLY "statement", so the point
        classification is trivial (design doc) and the write gate never
        sees a pack point kind on a point."""
        from tortoise.value_extractor import _clear_kind_spec_cache, compile_kind_index_spec
        _clear_kind_spec_cache()
        spec = compile_kind_index_spec()
        points = {k for k, md in spec.items()
                  if md.get("section") == "points"}
        assert points == {"statement"}
        # #15683 (owner ruling 2026-12-09): `dev:risk` moved pointKind → objectKind
        # — it is a hazard that is MANAGED, not a belief that is weighed — so it
        # is classifiable now. #16871 promoted it to core:risk (dev:risk is the
        # read alias), so the classifiable entry is core:risk on the object axis.
        # `dev:technicalDebt` stays a point kind and so stays absent from the
        # spec, which keeps the "point-only kinds are not classifiable" half of
        # the pin alive rather than vacuous.
        assert spec["core:risk"]["section"] == "objects"
        assert "dev:technicalDebt" not in spec

    def test_flag_off_byte_identical_no_telemetry_growth(self, monkeypatch):
        """kind_classifier=None + env unset → the pipeline is byte-
        identical: fixed session_id, canonical payload equality across runs,
        and the Layer-1 payload key set does NOT grow."""
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
        r1 = self._run(monkeypatch, S2_FIXTURE)
        r2 = self._run(monkeypatch, S2_FIXTURE)
        assert r1["classify_later"]["enabled"] is False
        assert r1["classify_later"]["s2"] == {} \
            and r1["classify_later"]["union"] == {}
        p1, p2 = r1["payload"], r2["payload"]
        for skip in ("captured_at",):
            p1.pop(skip), p2.pop(skip)
        assert p1 == p2, "flag-off payloads must be canonically identical"
        assert set(p1) == {
            "schema_version", "session_id", "client_commit_id", "extractor",
            "summary", "story_arc", "provenance_refs", "sources",
            "entities", "points", "events", "operators", "supersessions",
            "telemetry"}

    def test_flag_off_prompts_byte_identical(self, monkeypatch):
        """The flag-off S2/S4 prompts are byte-identical to the base
        templates (the core-only variants are separate constants). The
        exact-fragment pins catch template regressions (e.g. a joined
        newline) that self-referential compares miss.

        The rule slot is reconstructed from the SAME master the renderer uses:
        since #2818 `_s2s4_rules` is master-DEPENDENT (a declared value field
        adds its policy block), so a bare `_s2s4_rules()` would compare the
        render against a prompt that omits that block — a mismatch about the
        catalogue, not the template, which is what this test is for.
        """
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
        assert v2.render_s2_prompt() == v2.render_s2_prompt()
        master = v2.build_master_list()
        base = (v2.S2_TMPL
                .replace("{master_list}", v2._render_master(master))
                .replace("{chains_text}", v2._render_chains(master))
                .replace("{anti_routine}", v2._s2s4_rules(master))
                .replace("{date_anchor}", v2._date_anchor(None, include_emission_rules=True))
                .replace("{output_contract}", v2.OUTPUT_CONTRACT))
        assert v2.render_s2_prompt() == base
        assert v2.OUTPUT_CONTRACT_CORE_ONLY != v2.OUTPUT_CONTRACT
        # exact-fragment pins (byte-regression guard for the templates)
        s2 = v2.render_s2_prompt()
        assert "OPERATOR REFERENCING (hard rule)\nOperators wire POINTS" in s2
        assert "- CHAINS — mapping must respect the chain positions" in s2
        assert "PACK-DOMAIN CONTENT" not in s2

    def test_kind_preservation_restamp_observable(self):
        """The restamp mechanism itself (#1695): a later pass re-typing an
        S2-classifier-typed entity as 'unclassified' must be folded back onto
        the classifier's kind, and the override counted. ⛔ Retargeted from
        the pipeline: the gap review now runs BEFORE `S2.3 CLASSIFY`, so its
        items are classified in the S2 pass and the helper is pinned directly."""
        items = {"entities": [
            {"name": "the ticket fix", "kind": "unclassified"}],
            "points": [], "events": []}
        register = {"entities:the ticket fix": "dev:issue"}
        warnings: list[str] = []
        overrides = v2._restamp_s2_kinds(items, register, warnings)
        assert overrides >= 1
        assert items["entities"][0]["kind"] == "dev:issue"

    def test_section_aware_freeze(self, monkeypatch):
        """An entity named 'plan' keeps its classifier kind and the point with
        the same content is NOT re-stamped from it: the kind register is keyed
        on section, so nothing re-typed the point (``restamp_overrides == 0``)
        and its payload kind is the write path's own ``statement``.

        ⛔ The named assertion here is the RE-STAMP COUNT, not the point's kind:
        the write path repairs any point kind to ``statement`` (the only point
        kind), so ``pointKind`` reads ``statement`` even when a section-blind
        register DID stamp the point ``core:plan`` (measured under that mutant:
        ``restamp_overrides`` 1, and ``minted_kinds`` gains the entry
        "core:plan (point 'plan')", payload still ``statement``). The
        register's key format is pinned directly by
        ``test_kind_freeze_register_is_section_aware`` below.

        ⛔ The two config preconditions were tried and REMOVED
        (`classify_later["enabled"] is True`, `classify_later["s2"]["assigned_knn"]
        >= 1`): the same two are already asserted in
        `test_flag_on_happy_path_assigns_pack_kinds`, and no BEHAVIOURAL mutant
        can redden either without first reddening `ent["kind"] == "core:plan"`
        above (measured: forcing `classify_later = False` reds the entity-kind
        row with `core:other`). A report-only mutant reddens either one alone —
        `enabled` by flipping the census echo, `assigned_knn` by echoing the s2
        stats zeroed — which is evidence about the record, not about behaviour.
        The pass-disabled class is covered by
        `test_kind_preservation_restamp_observable` (`assert ... >= 1` there).
        """
        s2 = {"entities": [
            {"name": "plan", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [],
            "points": [{"content": "plan", "pointKind": "unclassified",
                         "about_entities": []}]}
        # ⛔ The story must NAME `plan`: #15710's admission test grounds every
        # entity against the raw source, so a fixture whose source never says
        # the name is demoted `ungrounded_entity` before any of this is
        # observable (that is the gate doing its job, not this test's subject).
        out = self._run(monkeypatch, s2, kind_classifier=_stub_classifier(),
                        story="We shipped the plan.")
        # The entity's kind is not LOST, so the register — which does hold
        # `entities:plan` — has nothing to re-stamp on this path: the count below
        # is 0 because no kind went missing, not because nothing could be frozen
        # (measured: making `_apply_classify_kinds` a no-op leaves `ent["kind"]`
        # passing via the register and turns the count to 1). The point's kind is
        # then the write path's repair of the sentinel, not the entity's kind.
        ent = out["payload"]["entities"][0]
        pt = out["payload"]["points"][0]
        assert ent["kind"] == "core:plan"
        assert pt["pointKind"] == "statement"
        # ⛔ the discriminating assertion: a section-blind register would stamp
        # the untyped point from the entity's kind and count 1 (measured under
        # the both-sites mutant).
        assert out["classify_later"]["restamp_overrides"] == 0

    def test_kind_freeze_register_is_section_aware(self):
        """The kind-freeze register keys on SECTION: a classifier kind on
        ``entities:plan`` never re-stamps ``points:plan``.

        ⛔ The end-to-end test above cannot see the REGISTER-KEY-ONLY mutant:
        if only the register's key is unprefixed (lookup left prefixed), the
        lookup still misses and the point is never stamped, so the integration
        test PASSES (measured: 1 passed, and this test FAILS on the key-format
        assertion). The both-sites mutant is caught by BOTH — the integration
        test on ``restamp_overrides``, this one on the key format — so the two
        are complementary, not redundant: this test is what pins the key format
        itself, where the claim in ``_s2_kind_register``'s docstring is decided
        (#15760).
        """
        s2 = {"entities": [{"name": "plan", "kind": "unclassified"}],
              "points": [{"content": "plan", "pointKind": "unclassified"}],
              "events": []}
        # the classifier typed the ENTITY only; the point stayed untyped, which
        # is exactly the state in which a section-blind key would leak the
        # entity's kind onto it
        assignments = {"entities:plan#0": {"kind": "core:plan"}}
        register = v2._s2_kind_register(s2, assignments)
        assert register == {"entities:plan": "core:plan"}
        merged = {"entities": [{"name": "plan", "kind": "core:plan"}],
                  "points": [{"content": "plan", "pointKind": ""}],
                  "events": []}
        overrides = v2._restamp_s2_kinds(merged, register, [])
        assert merged["points"][0]["pointKind"] == ""   # never core:plan
        assert overrides == 0

    def test_embedder_down_fail_open(self, monkeypatch):
        """The embedder is down → the classifier falls back to best-core
        kinds; the pipeline never raises; census counts embedding_error."""
        s2 = {"entities": [
            {"name": "the ticket fix", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [], "points": []}
        out = self._run(monkeypatch, s2,
                        kind_classifier=_stub_classifier(encoder=_BoomEncoder()))
        assert out["payload"]["entities"][0]["kind"] == "core:other"
        assert out["error_census"]["embedding_error"] >= 1
        assert out["classify_later"]["s2"]["embedding_errors"] >= 1

    def test_adjudication_fail_falls_back(self, monkeypatch):
        """The LLM adjudication tail fails → kNN top-1 fallback + census
        classify_error; kinds still land."""
        class BoomModel(MockModel):
            def complete(self, *, system, user, max_tokens=None):
                if "KIND ADJUDICATOR" in system:
                    raise RuntimeError("adjudicator down")
                return "x"

        s2 = {"entities": [
            {"name": "the plan workflow", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [], "points": []}
        clf = _stub_classifier(model=BoomModel([]), llm_tail=True)
        out = self._run(monkeypatch, s2, kind_classifier=clf)
        kinds = {e["kind"] for e in out["payload"]["entities"]}
        assert "unclassified" not in kinds
        assert out["error_census"]["classify_error"] >= 1

    def test_unclassified_terminal_resolved_at_write(self, monkeypatch):
        """A below-floor item keeps the sentinel in the list; execute_embed
        repairs it to the best core kind + warning; the census counts the
        terminal."""
        s2 = {"entities": [
            {"name": "xyzzy no keyword", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [], "points": []}
        out = self._run(monkeypatch, s2, kind_classifier=_stub_classifier())
        assert out["payload"]["entities"][0]["kind"] == "core:other"
        assert any("unclassified" in w for w in out["warnings"])
        assert out["error_census"]["unclassified_terminal"] >= 1

    def test_s4_reemit_clause_in_core_only_template(self):
        """The S4 core-only template teaches the re-emit clause; the flag-
        off template never mentions it."""
        assert "S2 ITEMS ARE TYPED" in v2.S4_TMPL_CORE_ONLY
        assert "classifier" in v2.S4_TMPL_CORE_ONLY.lower()
        assert "S2 ITEMS ARE TYPED" not in v2.S4_TMPL

    def test_core_only_render_golden_structure(self):
        """The core-only render is a pinned structural golden: kind groups
        in order, no pack kinds, no chains; hint blocks retained."""
        m = v2.build_master_list()
        r = v2._render_master_core_only(m)
        assert r.startswith("MASTER LIST — the closed vocabulary (CORE ONLY)")
        order = [r.index(s) for s in
                 ("OBJECTS (core)", "SUBJECTS (core)", "POINTS", "EVENTS",
                  "USER-PERSONAL-STATE VOCABULARY", "MEMORY GRANULARITY",
                  "STATE-VALUE CARVE-OUT")]
        assert order == sorted(order), "section order is pinned"
        assert "PACK KINDS" not in r and "CHAINS" not in r
        assert "product-strategy:product" not in r
        assert r == v2._render_master_core_only(m)  # deterministic (no shuffle)

    def test_core_only_render_byte_pinned_golden(self):
        """Task 5's byte-pinned golden fixture: the core-only master render
        equals the committed golden byte-for-byte. The golden is rendered
        from a HAND-BUILT master (fixed dict order — see _hand_built_master),
        never from the installed packs, so the test is platform-independent
        (build_master_list()'s memory-granularity order follows the pack-
        manifest glob order, which differs between macOS and Linux). Also
        pins determinism (render twice → equal) and the absence of the
        PACK KINDS / CHAINS sections (the classify-later split).

        FIX K (cycle 3): production coverage — the byte-pin never saw
        build_master_list()'s readdir-order memory_granularity. Render BOTH
        the fixture and the production master; assert byte-equality of every
        section EXCEPT MEMORY GRANULARITY, whose entries must be
        SET-EQUAL (order-independent) to the golden's."""
        m = _hand_built_master()
        r = v2._render_master_core_only(m)
        assert r == v2._render_master_core_only(m)  # deterministic (no shuffle)
        assert "PACK KINDS" not in r and "CHAINS" not in r
        golden = (Path(__file__).resolve().parent / "fixtures"
                  / "core_only_master.golden.txt")
        assert golden.read_text(encoding="utf-8") == r, \
            "core-only master render drifted from the golden fixture " \
            "(regenerate via _hand_built_master: see the golden test docstring)"

        # FIX K: production-render coverage — the granularity block is the
        # ONLY readdir-order-dependent section; everything else must be
        # byte-identical to the golden, and the granularity entries must be
        # set-equal (same entries, any order).
        marker = "MEMORY GRANULARITY (what to keep, what to strip)"
        carve = "\nSTATE-VALUE CARVE-OUT"

        def _split(render: str):
            head, sep, tail = render.partition(marker)
            assert sep, "granularity section present in the render"
            g_lines, _, rest = tail.partition(carve)
            return head, sorted(g_lines.split("\n")), carve + rest

        prod = v2._render_master_core_only(v2.build_master_list())
        p_head, p_g, p_rest = _split(prod)
        g_head, g_g, g_rest = _split(r)
        assert p_head == g_head, "production render (pre-granularity) must " \
            "match the golden byte-for-byte"
        assert p_rest == g_rest, "production render (post-granularity) must " \
            "match the golden byte-for-byte"
        assert p_g == g_g, "production granularity entries must be set-equal " \
            "to the golden (readdir order differs across platforms)"
        assert len(p_g) >= 4, "production render carries the installed packs"

    def test_core_only_ups_block_keeps_not_kinds_guard(self):
        """The core-only USER-PERSONAL-STATE block carries the E2 (#1534)
        guard — the vocabulary is a classification hint, never a kind."""
        r = v2._render_master_core_only(v2.build_master_list())
        assert "USER-PERSONAL-STATE VOCABULARY (Tier-A classification " \
               "hint — the VALUE is the fact, retain verbatim; these are " \
               "NOT kinds: do NOT emit them as entity/event/point kinds)" in r

    def test_core_only_s2_prompt_pack_namespaces_dynamic(self):
        """The core-only S2 prompt's pack-namespace list is DYNAMIC —
        derived from the INSTALLED packs (never hardcoded: epistemic-team
        is not installed, and a future pack must route to unclassified)."""
        m = v2.build_master_list()
        prompt = v2.render_s2_prompt(m, core_only=True)
        ns = sorted({k.rsplit(":", 1)[0] + ":" for k in m["pack_kinds"]})
        assert ns, "installed pack namespaces must be non-empty"
        assert "({})".format("/".join(ns)) in prompt
        assert "epistemic-team:" not in prompt
        assert "{pack_namespaces}" not in prompt, "placeholder must be filled"

    def test_core_only_contract_sentinel_only_top_level(self):
        """The sentinel lands on the TOP-LEVEL entities/events/points kind
        fields — never on the participant-slot kind fields (the slots
        schema keeps plain str; the write path would otherwise silently
        undo the contract's slots advertisement)."""
        c = v2.OUTPUT_CONTRACT_CORE_ONLY
        # top-level fields widen
        assert '"name": str, "kind": str|"unclassified", "lifecycle"' in c
        assert '"eventKind": str|"unclassified",' in c
        assert '"pointKind": "statement"|"unclassified",' in c
        # slot schemas keep plain str — never advertise the sentinel
        assert '"subject": [{"name": str, "kind": str' in c
        assert '"object": [{"name": str, "kind": str' in c
        assert '"event": [{"name": str, "kind": str' in c
        assert '"kind": str|"unclassified", "confidence"' not in c

    def test_core_only_derivations_anchors_present_in_base(self):
        """The _CORE_ONLY constants are .replace-derivations of the base
        templates/contract; a future base edit that breaks an anchor would
        silently no-op the derives (a half-applied flag-on template). These
        pins make that fail loudly in CI."""
        # S2 anchors
        assert ("- CHAINS — mapping must respect the chain positions "
                "(WARN, then TRY TO REPAIR):\n"
                "{chains_text}\n"
                "  If a mapping would connect across a chain in a way that "
                "violates it, WARN in\n"
                "  chain_notes and TRY TO REPAIR by re-mapping toward the "
                "nearest valid chain\n"
                "  position. NEVER invent entities to satisfy a chain."
                in v2.S2_TMPL)
        assert ("MASTER LIST\n{master_list}\n\nCONDENSED SEMANTIC CORE"
                in v2.S2_TMPL)
        # S4 anchors
        assert ("MASTER LIST (same closed vocabulary as S2 — no minted "
                "kinds)\n{master_list}\n\n"
                "CHAINS\n{chains_text}\n\nS1 STORY" in v2.S4_TMPL)
        assert ("- Re-emit the S2 items you keep, corrected where the "
                "search results show they\n"
                "  already exist (lifecycle changed/unchanged + supersedes "
                "= the existing id)." in v2.S4_TMPL)
        # OUTPUT_CONTRACT anchors
        assert '"name": str, "kind": str, "lifecycle"' in v2.OUTPUT_CONTRACT
        assert '"eventKind": str,' in v2.OUTPUT_CONTRACT
        assert '"pointKind": "statement",' in v2.OUTPUT_CONTRACT
        # FIX D (cycle 3): the base's advisory "TRY TO REPAIR" chain_notes
        # bullet exists EXACTLY ONCE in S4_TMPL, and the core-only
        # derivation swaps it for the deterministic-enforcement wording
        # ("CHAIN ENFORCEMENT IS DETERMINISTIC" must not be contradicted).
        assert v2.S4_TMPL.count(
            "- chain_notes: flag violations, TRY TO REPAIR toward the nearest "
            "valid chain\n  position, never invent entities.") == 1
        assert "deterministic post-extraction" in v2.S4_TMPL_CORE_ONLY
        assert "do NOT attempt repairs yourself" in v2.S4_TMPL_CORE_ONLY
        assert "TRY TO REPAIR toward the nearest valid chain" not in \
            v2.S4_TMPL_CORE_ONLY
        assert "TRY TO REPAIR toward the nearest valid chain" in v2.S4_TMPL

    def test_unclassified_constant_shared_with_classifier(self):
        """The sentinel constant must not drift between modules (a mismatch
        would silently break the classify-later sentinel round-trip)."""
        from tortoise.kind_classifier import UNCLASSIFIED as CL_UNCLASSIFIED

        assert v2.UNCLASSIFIED == CL_UNCLASSIFIED == "unclassified"

    def test_sentinel_never_flagged_minted(self):
        """Below-floor items carry kind='unclassified' through to the
        minted-kind report — the reserved sentinel is a terminal, not a
        minted kind (final-review P2 false positive)."""
        embed = {"entities": [
            {"name": "xyzzy", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [{"content": "e", "eventKind": "unclassified"}],
            "points": [{"content": "p", "pointKind": "unclassified"}],
            "operators": [], "chain_notes": [], "link_before_create": []}
        assert v2._minted_kind_report(embed) == []
        # a real minted kind is still flagged (the report is not gutted)
        bad = dict(embed)
        bad["entities"] = [{"name": "x", "kind": "worktree",
                             "lifecycle": "created", "supersedes": None,
                             "note": None}]
        assert any("worktree" in m for m in v2._minted_kind_report(bad))

    def test_point_kind_report_agrees_with_point_gate(self):
        """FIX P: the report's points lane agrees with the point write gate
        — pack point kinds WITH kindDefs (dev:technicalDebt,
        product-strategy:useCase/...) sit in the master's pack_kinds
        (the master-wide ``master_kind_forms`` bare forms would hide them)
        but the gate repairs them to statement — the report must FLAG them."""
        embed = {"entities": [], "events": [],
                 "points": [
                     {"content": "p1",
                      "pointKind": "dev:technicalDebt"},
                     {"content": "p2",
                      "pointKind": "product-strategy:useCase"},
                     {"content": "p3", "pointKind": "statement"}],
                 "operators": [], "chain_notes": [],
                 "link_before_create": []}
        minted = v2._minted_kind_report(embed)
        assert any("dev:technicalDebt" in m for m in minted), minted
        assert any("product-strategy:useCase" in m for m in minted), minted
        assert not any("statement" in m for m in minted)
        # and execute_embed's point gate agrees: those kinds repair
        res = v2.execute_embed(embed, {}, session_id="s1")
        pk = {p["content"]: p["pointKind"] for p in res["payload"]["points"]}
        assert pk["p1"] == "statement" and pk["p2"] == "statement"

    def test_slot_survives_for_pack_object_kind(self):
        """FIX M slot-lane consistency (reviewer P2): _clean_slots' subject/
        object lane gates against the SAME widened object vocabulary as
        execute_embed's entity gate — a slot referencing an emitted
        dev:apiSpec entity keeps its kind and resolves (previously it was
        repaired to core:other and dropped, silently losing the relation
        for exactly the synthesized kinds FIX M preserves)."""
        embed = {"entities": [
            {"name": "the api spec", "kind": "dev:apiSpec",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [],
            "points": [{"content": "the api spec is v2",
                         "pointKind": "statement",
                         "about_entities": ["the api spec"],
                         "slots": {"subject": [
                             {"name": "the api spec",
                              "kind": "dev:apiSpec",
                              "confidence": 0.9}]}}]}
        res = v2.execute_embed(embed, {}, session_id="s1")
        pt = res["payload"]["points"][0]
        assert pt["slots"]["object"][0]["kind"] == "dev:apiSpec", \
            "the slot kind survives _clean_slots + _resolve_slot_refs"
        assert not any("minted slot kind" in w for w in res["warnings"]), \
            res["warnings"]

    def test_event_slot_survives_for_pack_declared_event_kind(self):
        """#5806: _clean_slots' EVENT lane gates against the SAME widened
        event vocabulary as execute_embed's event gate — a slot referencing
        a pack-DECLARED event kind keeps its kind and resolves. Previously
        the lane read only master["events"] (core EVENTS), so such a slot
        was repaired to core:occurrence for exactly the kinds the S5 event
        gate admits — the same asymmetry FIX M closed on the entity side."""
        embed = {"entities": [], "events": [], "operators": [],
                 "chain_notes": [], "link_before_create": [],
                 "points": [{"content": "the pr was opened",
                             "pointKind": "statement",
                             "about_entities": [],
                             "slots": {"event": [
                                 {"name": "the pr was opened",
                                  "kind": "dev:prOpened",
                                  "confidence": 0.9}]}}]}
        res = v2.execute_embed(embed, {}, session_id="s1")
        pt = res["payload"]["points"][0]
        assert pt["slots"]["event"][0]["kind"] == "dev:prOpened", \
            "the event slot kind survives _clean_slots + _resolve_slot_refs"
        assert not any("minted slot kind" in w for w in res["warnings"]), \
            res["warnings"]

    def test_event_lane_still_repairs_a_foreign_kind(self):
        """#5806 control: widening the event lane to _event_kind_forms must
        NOT turn the gate into a no-op — a kind no vocabulary admits is
        still repaired to the event fallback with a warning, so the
        minted-kind census keeps working."""
        warnings: list[str] = []
        master = v2._build_master_from_brief(
            {"events": {}, "objectKinds": {}, "documentKinds": {}})
        slots = v2._clean_slots(
            {"event": [{"name": "something",
                         "kind": "nota:packsDoNotDeclareThis",
                         "confidence": 0.5}]},
            warnings, "t", master=master)
        assert slots["event"][0]["kind"] == v2._EVENT_FALLBACK["kind"], \
            "a kind no vocabulary admits is still repaired"
        assert any("minted slot kind" in w for w in warnings), warnings

    def test_fold_never_drops_different_non_sentinel_kind(self):
        """A same-name duplicate carrying a DIFFERENT non-sentinel kind is
        a distinct (name, kind) :Object (Layer-1) — the name-collision
        fold must NOT delete it AND the S2 re-stamp must NOT clobber it
        (only sentinel/missing/identical duplicates fold; only LOST kinds
        re-stamp; cycle-3 P2)."""
        def ent(name, kind):
            return {"name": name, "kind": kind, "lifecycle": "created",
                    "supersedes": None, "note": None}

        merged = {"entities": [ent("plan", "core:plan"),
                                ent("plan", "core:goal")],
                  "events": [], "points": [], "operators": [],
                  "chain_notes": [], "link_before_create": []}
        warnings: list[str] = []
        n = v2._restamp_s2_kinds(merged, {"entities:plan": "core:plan"},
                                 warnings)
        assert len(merged["entities"]) == 2, \
            "the different-kind duplicate must survive the fold"
        kinds = {e["kind"] for e in merged["entities"]}
        assert kinds == {"core:plan", "core:goal"}, \
            "the S2-registered copy keeps core:plan; the re-typed survivor " \
            "keeps its original kind (core:goal)"
        assert not any("folded into the S2" in w for w in warnings)
        assert any("preserved as distinct" in w for w in warnings), \
            "the preserved re-typed :Object is announced (observable census)"
        assert n == 0, "a valid non-sentinel kind is never re-stamped"

    def test_clean_slots_sentinel_no_minted_warning(self):
        """FIX G: a participant slot kind 'unclassified' (the classify-later
        sentinel) is carried WITHOUT the spurious 'minted slot kind'
        repair warning — the sentinel is a terminal, not a minted kind
        (as _rekey_slots already treats it)."""
        warnings: list[str] = []
        master = v2.build_master_list()
        slots = v2._clean_slots(
            {"subject": [{"name": "x", "kind": "unclassified",
                            "confidence": 0.9}]},
            warnings, "ctx", master)
        assert not any("minted slot kind" in w for w in warnings), warnings
        assert slots == {"subject": [
            {"name": "x", "kind": "unclassified", "confidence": 0.9}]}
        # a genuinely minted slot kind still warns + repairs (not gutted)
        warnings2: list[str] = []
        slots2 = v2._clean_slots(
            {"subject": [{"name": "x", "kind": "worktree",
                            "confidence": 0.9}]},
            warnings2, "ctx", master)
        assert any("minted slot kind" in w for w in warnings2)
        assert slots2["subject"][0]["kind"] == "core:other"

    def test_no_slot_kind_ever_carries_sentinel(self):
        """FIX O: after _clean_slots + _resolve_slot_refs, NO payload slot
        ever carries 'unclassified' — subject/object sentinel slots fail
        closed at _resolve_slot_refs (no emitted entity resolves them),
        and an EVENT-role sentinel slot (which passes through untouched)
        is repaired to core:occurrence SILENTLY (the sentinel is only
        advertised for top-level fields; 'sentinel never written' holds for
        slot kinds too)."""
        warnings: list[str] = []
        master = v2.build_master_list()
        slots = v2._clean_slots(
            {"subject": [{"name": "s", "kind": "unclassified",
                            "confidence": 0.8}],
             "object": [{"name": "o", "kind": "unclassified",
                          "confidence": 0.8}],
             "event": [{"name": "e", "kind": "unclassified",
                         "confidence": 0.8}]},
            warnings, "ctx", master)
        assert not any("minted slot kind" in w for w in warnings), warnings
        resolved = v2._resolve_slot_refs(slots, set(), warnings, "ctx")
        assert resolved is not None and "event" in resolved
        # the event slot survives but with the fallback kind — never the
        # sentinel
        assert resolved["event"][0]["kind"] == "core:occurrence"
        assert "subject" not in resolved and "object" not in resolved, \
            "sentinel subject/object slots fail closed downstream"
        # sweeping assertion: no slot kind across any role is the sentinel
        for refs in resolved.values():
            for r in refs:
                assert r["kind"] != "unclassified"

    def test_rekey_slots_skips_sentinel_entity_kind(self):
        """An entity still carrying the 'unclassified' sentinel must not
        copy it into slot kinds (_clean_slots would otherwise emit a
        spurious 'minted slot kind' warning for the sentinel)."""
        embed = {"entities": [
            {"name": "xyzzy", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [],
            "points": [{"content": "the claim", "pointKind": "statement",
                         "about_entities": ["xyzzy"],
                         "slots": {"subject": [
                             {"name": "xyzzy", "kind": "core:other",
                              "confidence": 0.9}]}}]}
        n = v2._rekey_slots(embed)
        assert n == 0, "the sentinel is never copied into a slot kind"
        slot = embed["points"][0]["slots"]["subject"][0]
        assert slot["kind"] == "core:other"

    def test_slot_rekey_follows_classified_kind(self):
        """Participant slot kinds follow the classified entity kind."""
        embed = {"entities": [
            {"name": "the ticket fix", "kind": "dev:issue",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [],
            "points": [{"content": "the claim", "pointKind": "statement",
                         "about_entities": ["the ticket fix"],
                         "slots": {"subject": [
                             {"name": "the ticket fix",
                              "kind": "core:other", "confidence": 0.9}]}}]}
        slots = embed["points"][0]["slots"]["subject"]
        slots.append(dict(slots[0], kind="pm:issue"))
        slots.append(dict(slots[0], name="another ticket"))
        embed["entities"].extend({"name": "another ticket", "kind": kind}
                                 for kind in ("dev:issue", "pm:issue"))
        assert v2._rekey_slots(embed) == 1
        assert [slot["kind"] for slot in slots] == ["dev:issue", "pm:issue", "core:other"]

    @pytest.mark.parametrize("other,expected", [
        ("workflow", "core:workflow"), ("product-strategy:workflow", "core:other"),
    ])
    def test_slot_rekey_compares_classifications_across_spellings(self, other, expected):
        slot = {"name": "Acme Corp", "kind": "core:other"}
        embed = {"entities": [{"name": "Acme Corp", "kind": "core:workflow"},
                              {"name": "Acme-Corp", "kind": other}],
                 "points": [{"slots": {"object": [slot]}}]}
        v2._rekey_slots(embed)
        assert slot["kind"] == expected

    def test_flag_on_via_env_toggle_only(self, monkeypatch):
        """The env toggle alone (no injected classifier) enables the
        classify-later pipeline — the single choke point. The default
        classifier builder is monkeypatched so the test never waits on a
        real index build (bge cold load / TF-IDF degrade)."""
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "1")
        monkeypatch.setattr(v2, "_default_kind_classifier",
                            lambda model, installed_namespaces=None:
                                _stub_classifier())
        s2 = {"entities": [
            {"name": "the ticket fix", "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [], "points": []}
        out = self._run(monkeypatch, s2)  # no injected classifier
        assert out["classify_later"]["enabled"] is True
        assert out["payload"]["entities"][0]["kind"] == "dev:issue"

    def test_env_toggle_case_insensitive(self, monkeypatch):
        """FIX B: TORTOISE_CLASSIFY_LATER matches case-insensitively —
        True/TRUE/ON/yes all enable; only unset/0/off disable."""
        for val in ("1", "true", "TRUE", "True", "yes", "on", "ON"):
            monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", val)
            assert v2._classify_later_enabled() is True, val
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "0")
        assert v2._classify_later_enabled() is False
        monkeypatch.setenv("TORTOISE_CLASSIFY_LATER", "off")
        assert v2._classify_later_enabled() is False
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER")
        assert v2._classify_later_enabled() is False

    def test_label_order_toggle_case_insensitive(self, monkeypatch):
        """FIX B: TORTOISE_LABEL_ORDER=shuffle matches case-insensitively
        (SHUFFLE/Shuffle enable the A′ label-order hook)."""
        monkeypatch.delenv("TORTOISE_LABEL_ORDER", raising=False)
        assert v2._label_order_rng("s") is None
        for val in ("shuffle", "SHUFFLE", "Shuffle"):
            monkeypatch.setenv("TORTOISE_LABEL_ORDER", val)
            assert v2._label_order_rng("s") is not None, val

    def test_numeric_name_survives_union_classify(self, monkeypatch):
        """FIX C: a numeric (non-str) entity name must not raise
        AttributeError in the union-classify block (_identity_key /
        _restamp_s2_kinds / _rekey_slots coerce via str())."""
        s2 = {"entities": [
            {"name": 42, "kind": "unclassified",
             "lifecycle": "created", "supersedes": None, "note": None}],
            "events": [], "operators": [], "chain_notes": [],
            "link_before_create": [], "points": []}
        out = self._run(monkeypatch, s2, kind_classifier=_stub_classifier())
        assert out["errors"] == [], "no AttributeError through the union pass"
        assert out["payload"]["entities"][0]["name"] == "42"

    def test_norm_coerces_non_str(self):
        """FIX C: _norm coerces non-str input instead of raising (the
        falsy-or semantics mirror _collect_classify_items' defensive str():
        a falsy value coerces to '')."""
        assert v2._norm(42) == "42"
        assert v2._norm(None) == ""
        assert v2._norm(0) == ""  # falsy-or: 0 or "" → ""
        assert v2._norm("  Mixed CASE ") == "mixed case"


# ── S3 integration with the real backend (skip-if-unavailable) ─────────────

def test_s3_real_backend_search(tmp_path):
    """Integration: S3 against the REAL graph backend. Skipped unless a live
    TORTOISE_DB_URI (docker:// / redis://) is configured (#942 convention) —
    FalkorDBLite never passes this gate (owner confirmation #3)."""
    from tests._live_utils import _skip_unless_live_uri
    _skip_unless_live_uri()

    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(namespace="test_extractor_v2_s3")
    try:
        sdk._create_point("statement", "single flash granularity working path",
                         status="live")
        embed = {"entities": [], "events": [], "points": [
            {"content": "single flash granularity working path",
             "pointKind": "statement", "about_entities": []}],
            "operators": [], "chain_notes": [], "link_before_create": []}
        res = v2.search_graph(sdk, embed, "The story.")
        assert res["degraded"] is False
        assert res["points"], "seeded point must be found by the real backend"
    finally:
        sdk.close()


# ── E4 (#1536): S4 merges-not-replaces — unit + orchestrator ───────────────

def _pt(content: str) -> dict:
    return {"content": content, "pointKind": "statement",
            "about_entities": [], "slots": None}


class TestS4Merge:
    def test_s2_item_s4_dropped_survives(self):
        """E2E-5 core regression: an early-asserted S2 point S4 fails to
        re-emit must NOT be lost (complete_list=s4 dropped it pre-E4)."""
        s2 = {"entities": [], "events": [], "points": [
            _pt("my personal best 5K time is 27:12")],
            "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [
            _pt("single-flash with granularity is the working path")],
            "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        contents = {p["content"] for p in merged["points"]}
        assert "my personal best 5K time is 27:12" in contents
        assert "single-flash with granularity is the working path" in contents

    def test_s4_correction_wins_on_conflict(self):
        """Same identity key in S2 and S4 → the reviewer's version (graph-
        informed lifecycle/supersedes) wins, and S4's name normalization
        matches S2's (case/space drift is identity, not a new item)."""
        s2 = {"entities": [{"name": "strategy  A", "kind": "core:plan",
                            "lifecycle": "created", "supersedes": None,
                            "note": None}], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [{"name": "Strategy A", "kind": "core:plan",
                            "lifecycle": "unchanged", "supersedes": None,
                            "note": "already in graph"}], "events": [],
              "points": [], "operators": [], "chain_notes": [],
              "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        assert len(merged["entities"]) == 1
        assert merged["entities"][0]["lifecycle"] == "unchanged"
        assert merged["entities"][0]["name"] == "Strategy A"

    def test_identical_s4_is_identity(self):
        assert v2.merge_embed_lists(S2_FIXTURE, S2_FIXTURE) == S2_FIXTURE

    def test_empty_s4_returns_s2(self):
        assert v2.merge_embed_lists(S2_FIXTURE, {}) == S2_FIXTURE

    def test_gap_items_appended_after_s2(self):
        def ent(name):
            return {"name": name, "kind": "core:plan", "lifecycle": "created",
                    "supersedes": None, "note": None}
        s2 = {"entities": [ent("A")], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [ent("B")], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        assert [e["name"] for e in merged["entities"]] == ["A", "B"]

    def test_operator_dedup_includes_target_edge(self):
        """Two MITIGATES with identical src/dst but different target edges are
        distinct; a re-emitted operator with the SAME edge collapses (S4's
        strength wins)."""
        op1 = {"src": "p", "dst": "e", "op_type": "MITIGATES",
               "target_edge": {"src": "p", "dst": "e", "op_type": "IMPL"},
               "strength": 0.3}
        op2 = {"src": "p", "dst": "e", "op_type": "MITIGATES",
               "target_edge": {"src": "p", "dst": "e", "op_type": "NAND"},
               "strength": 0.5}
        s2 = {"entities": [], "events": [], "points": [],
              "operators": [op1], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [],
              "operators": [op1, op2], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        assert len(merged["operators"]) == 2          # op1 collapsed, op2 added
        assert any(o["strength"] == 0.3 for o in merged["operators"])

    def test_none_sections_and_non_dict_entries_skipped(self):
        s2 = {"entities": None, "events": [{"content": "E"}], "points": [],
              "operators": None, "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [None, {"name": "X", "kind": "core:plan",
                                  "lifecycle": "created", "supersedes": None,
                                  "note": None}], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        assert [e["name"] for e in merged["entities"]] == ["X"]
        assert merged["events"][0]["content"] == "E"   # S2 event survived

    def test_stats_recorded(self):
        s2 = {"entities": [], "events": [], "points": [_pt("A"), _pt("B")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [_pt("A"), _pt("C")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats == {"s2_items": 2, "s4_items": 2, "merged_items": 3,
                         "corrected_by_s4": 1, "verbatim_reemissions": 1,
                         "kept_from_s2": 1, "added_by_s4": 1}


    def test_verbatim_reemissions_pure_reemit(self):
        """S2 items re-emitted identical → every collision is verbatim."""
        s2 = {"entities": [], "events": [], "points": [_pt("A"), _pt("B")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [_pt("A"), _pt("B")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 2
        assert stats["verbatim_reemissions"] == 2

    def test_verbatim_reemissions_correction_not_verbatim(self):
        """S2 entity re-emitted with a changed lifecycle (name/kind/content
        identical) → collision counts corrected_by_s4 but NOT verbatim."""
        def ent(**kw):
            return {"name": "auth-gate", "kind": "core:plan",
                    "lifecycle": "created", "supersedes": None,
                    "note": None, **kw}
        s2 = {"entities": [ent()], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [ent(lifecycle="superseded")], "events": [],
              "points": [], "operators": [], "chain_notes": [],
              "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1
        assert stats["verbatim_reemissions"] == 0

    def test_verbatim_reemissions_event_kind_change_is_correction(self):
        """Same event content with a changed eventKind → correction (NOT
        verbatim — eventKind is not in the events merge key, so this IS a
        collision the classifier must distinguish)."""
        def ev(kind="deployment"):
            return {"content": "v2 shipped", "eventKind": kind,
                    "date": "2026-01-01"}
        s2 = {"entities": [], "events": [ev()], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [ev(kind="rollback")], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1   # content collision
        assert stats["verbatim_reemissions"] == 0  # eventKind changed

    def test_verbatim_reemissions_optional_field_drop_stays_verbatim(self):
        """S4 re-emits a point with identical content but drops the optional
        confidence/quote fields → STILL a verbatim re-emission."""
        p_full = {"content": "the fix shipped", "pointKind": "statement",
                  "about_entities": [], "slots": None,
                  "confidence": 0.9, "quote": "original quote"}
        p_min = {"content": "the fix shipped", "pointKind": "statement",
                 "about_entities": [], "slots": None}
        s2 = {"entities": [], "events": [], "points": [p_full],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [p_min],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1
        assert stats["verbatim_reemissions"] == 1

    def test_verbatim_reemissions_gap_not_counted(self):
        """S4-only item (no S2 collision) → counts as added_by_s4, not
        verbatim, not corrected."""
        s2 = {"entities": [], "events": [], "points": [_pt("A")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [_pt("C")],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["added_by_s4"] == 1
        assert stats["verbatim_reemissions"] == 0
        assert stats["corrected_by_s4"] == 0

    def test_verbatim_reemissions_scoped_to_4_sections(self):
        """chain_notes / link_before_create / retractions collisions are NOT
        re-emission surfaces — never counted verbatim."""
        s2 = {"entities": [], "events": [], "points": [],
              "operators": [], "chain_notes": [{"chain": "c", "finding": "f"}],
              "link_before_create": [{"searched_for": "x", "found": False}],
              "retractions": []}
        s4 = {"entities": [], "events": [], "points": [],
              "operators": [], "chain_notes": [{"chain": "c", "finding": "f"}],
              "link_before_create": [{"searched_for": "x", "found": True}],
              "retractions": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["verbatim_reemissions"] == 0

    def test_verbatim_reemissions_entity_kind_lens(self):
        """Entity kind folds through the KEY's kind lens: S4 re-emits the
        same entity writing "plan" where S2 wrote "core:plan" → same merge
        key (bare kind), verbatim (not a correction)."""
        s2 = {"entities": [{"name": "gate", "kind": "core:plan",
                            "lifecycle": "created", "supersedes": None,
                            "note": None}], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [{"name": "gate", "kind": "plan",
                            "lifecycle": "created", "supersedes": None,
                            "note": None}], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1
        assert stats["verbatim_reemissions"] == 1

    def test_verbatim_reemissions_pointkind_drift_is_not_verbatim(self):
        """PR #2430 review A/B basis pin: the conservative full-equality
        basis means a drift on ANY non-optional field (here pointKind on
        same content) is NOT a verbatim re-emission — under the delta
        contract the item WOULD be re-emitted, so it is not pure savings.
        (Stricter than the #1789 field pin; documented on #1789.)"""
        p1 = {"content": "the fix shipped", "pointKind": "statement",
              "about_entities": [], "slots": None}
        p2 = {"content": "the fix shipped", "pointKind": "decision",
              "about_entities": [], "slots": None}
        s2 = {"entities": [], "events": [], "points": [p1],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [p2],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1    # same content → collision
        assert stats["verbatim_reemissions"] == 0  # pointKind drift

    def test_verbatim_reemissions_dup_key_capped_semantics(self):
        """A duplicate merge key WITHIN one S2 list counts per-S2-item
        (corrected_by_s4/verbatim can exceed s4_items) — the report clamps
        the redundant proxy factor to [0,1]; the classifier itself stays a
        per-item count (matches corrected_by_s4's basis)."""
        ent = {"name": "gate", "kind": "core:plan", "lifecycle": "created",
               "supersedes": None, "note": None}
        s2 = {"entities": [ent, dict(ent)], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [dict(ent)], "events": [], "points": [],
              "operators": [], "chain_notes": [], "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["s2_items"] == 2
        assert stats["s4_items"] == 1
        assert stats["corrected_by_s4"] == 2  # per-S2-item vs S4 key set
        assert stats["verbatim_reemissions"] == 2
        # merge dedupes the dup to ONE entity (first-wins semantics)
        assert len(merged["entities"]) == 1

    def test_verbatim_reemissions_supersedes_change_is_correction(self):
        """A supersedes change on a colliding operator → correction."""
        def op(**kw):
            return {"src": "a", "dst": "b", "op_type": "IMPL",
                    "target_edge": None, **kw}
        s2 = {"entities": [], "events": [], "points": [],
              "operators": [op()], "chain_notes": [], "link_before_create": []}
        s4 = {"entities": [], "events": [], "points": [],
              "operators": [op(supersedes="q")], "chain_notes": [],
              "link_before_create": []}
        merged = v2.merge_embed_lists(s2, s4)
        stats = v2._s4_merge_stats(s2, s4, merged)
        assert stats["corrected_by_s4"] == 1
        assert stats["verbatim_reemissions"] == 0


class TestS4DeltaContract1789:
    """#1789: the S4 delta/gaps-only contract — templates, dispatch, the
    merge-gate fix, no-changes semantics, and the compliance flag.

    The suite default is LEGACY (``tests/conftest.py`` pins
    ``TORTOISE_S4_DELTA=0``), so every delta-path test opts in with
    ``monkeypatch.setenv("TORTOISE_S4_DELTA", "1")``.
    """

    # ── templates + derivation ─────────────────────────────────────────

    def test_delta_templates_carry_the_rules(self):
        d = v2.S4_TMPL_DELTA
        assert "DELTA embed list" in d
        assert "EMIT ONLY DELTAS" in d
        assert "CORRECTIONS-IDENTITY" in d          # R3
        assert "ALREADY IN THE BASE" in d           # R4
        assert "An EMPTY delta" in d                # R5
        assert "S2 EMBED LIST" in d                 # R7a + R7b
        assert "JSON" in d                          # json_object-mode guard
        assert "JSON" in v2.S4_TMPL_CORE_ONLY_DELTA

    def test_delta_anchor_counts_are_exactly_one(self):
        """The derivation skips nothing silently: each rule fragment occurs
        exactly once in the variant it applies to (R6 core-only only)."""
        for old in (v2._S4_DELTA_R1_OLD, v2._S4_DELTA_R2_OLD,
                    v2._S4_DELTA_R4_OLD, v2._S4_DELTA_R7A_OLD,
                    v2._S4_DELTA_R7B_OLD, v2._S4_DELTA_R5_OLD):
            assert v2.S4_TMPL.count(old) == 1, old[:40]
            assert v2.S4_TMPL_CORE_ONLY.count(old) == 1, old[:40]
        assert v2.S4_TMPL_CORE_ONLY.count(v2._S4_DELTA_R6_OLD) == 1
        assert v2.S4_TMPL.count(v2._S4_DELTA_R6_OLD) == 0

    def test_delta_derivation_fails_loudly_on_anchor_drift(self):
        with pytest.raises(ValueError, match="exactly once"):
            v2._derive_s4_delta("no anchors here", core_only=False)
        # R6 is required in the core-only source — applying it to the base
        # source must fail rather than silently ship a half-delta contract.
        with pytest.raises(ValueError, match="exactly once"):
            v2._derive_s4_delta(v2.S4_TMPL, core_only=True)

    def test_legacy_constants_are_untouched(self):
        """The revert path: both legacy constants keep the complete-list
        contract verbatim (the delta derivation never mutates its source)."""
        for legacy in (v2.S4_TMPL, v2.S4_TMPL_CORE_ONLY):
            assert "EMIT ONLY DELTAS" not in legacy
            assert "DELTA embed list" not in legacy
            assert "Re-emit the S2 items you keep" in legacy
        assert "Re-emit them VERBATIM" in v2.S4_TMPL_CORE_ONLY

    def test_core_only_delta_reconciles_the_kind_clause(self):
        """R6 removes the #1695 'Re-emit them VERBATIM' clause that would
        contradict 'EMIT ONLY DELTAS' in the same prompt."""
        c = v2.S4_TMPL_CORE_ONLY_DELTA
        assert "EMIT ONLY DELTAS" in c
        assert "keeps its S2 kind VERBATIM" in c
        assert "Re-emit them VERBATIM" not in c
        assert "Re-emit the S2 items you keep" not in c

    # ── env toggle + render dispatch ────────────────────────────────────

    def test_env_toggle_is_default_on(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_S4_DELTA", raising=False)
        assert v2._s4_delta_enabled() is True
        for raw in ("1", "true", "On", "YES", "banana", "0  # comment"):
            monkeypatch.setenv("TORTOISE_S4_DELTA", raw)
            assert v2._s4_delta_enabled() is True, raw
        for raw in ("0", "false", "Off", "no", "0 "):
            monkeypatch.setenv("TORTOISE_S4_DELTA", raw)
            assert v2._s4_delta_enabled() is False, raw

    def test_render_dispatch_matrix(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
        monkeypatch.delenv("TORTOISE_S4_DELTA", raising=False)
        # unset → delta (default-on)
        assert "EMIT ONLY DELTAS" in v2.render_s4_prompt("S", {}, {})
        # explicit kwargs beat the env, both directions
        assert "COMPLETE embed list" in v2.render_s4_prompt(
            "S", {}, {}, delta=False)
        assert "EMIT ONLY DELTAS" in v2.render_s4_prompt(
            "S", {}, {}, delta=True, core_only=True)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "0")
        assert "COMPLETE embed list" in v2.render_s4_prompt("S", {}, {})
        assert "EMIT ONLY DELTAS" in v2.render_s4_prompt("S", {}, {}, delta=True)

    def test_revert_render_is_byte_identical(self, monkeypatch):
        """`TORTOISE_S4_DELTA=0` → the legacy render, byte-for-byte the
        pre-change string (the revert trigger, I-2-7)."""
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "0")
        assert v2.render_s4_prompt("S", {}, {}) == v2.render_s4_prompt(
            "S", {}, {}, delta=False)

    def test_the_retired_s4_renderer_is_still_drivable_for_the_instrument(
            self):
        """`render_s4_prompt` survives ONLY for the historical measurement
        instrument (`tools/s4_reeemit_tax.py`); the PIPELINE no longer runs it
        (pinned below). The delta kwarg still selects the delta render."""
        m = MockModel(json.dumps({"points": []}))
        v2._complete_parsed(m, v2.render_s4_prompt("STORY", {}, {}, delta=True),
                            "Complete the embed list.",
                            max_tokens=v2._stage_cap(v2._S2_S4_MAX_TOKENS),
                            stats={}, seam="s4")
        assert "EMIT ONLY DELTAS" in m.calls[0][0]

    def test_the_pipeline_no_longer_runs_the_s4_prompt(self, monkeypatch):
        """#11002: the S4 stage is REMOVED from the pipeline — the GAP REVIEWER
        prompt is S2.2b-ADD's (no search results, no delta contract) and no
        `s4_delta` key is published."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        seen = {}

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GAP REVIEWER" in system:
                seen["gap"] = system
                return json.dumps({"points": []})
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": "we decided X"}])
        assert "EMIT ONLY DELTAS" not in seen["gap"]
        assert "S3 GRAPH SEARCH RESULTS" not in seen["gap"]
        assert "s4_delta" not in out["stats"]

    # ── merge-gate fix ─────────────────────────────────────────────────

    def test_section_content_predicate(self):
        assert v2._s4_section_is_content("entities", [{"name": "x"}])
        assert not v2._s4_section_is_content("entities", [])
        assert not v2._s4_section_is_content("entities", [42])
        assert not v2._s4_section_is_content("entities", [{}])
        assert not v2._s4_section_is_content("entities", "garbage")
        # unknown (model-invented) keys: any non-empty list is content
        assert v2._s4_section_is_content("model_invented", [{"x": 1}])

    def test_malformed_sections_are_not_empty(self):
        assert v2._s4_malformed_sections({"entities": "garbage"}) == ["entities"]
        assert v2._s4_malformed_sections({"entities": [42]}) == ["entities"]
        assert v2._s4_malformed_sections({"entities": [{}]}) == ["entities"]
        assert v2._s4_malformed_sections(
            {"points": [{"content": "x"}, "garbage"]}) == ["points"]
        assert v2._s4_malformed_sections({"entities": [], "points": []}) == []
        assert v2._s4_malformed_sections({}) == []
        assert v2._s4_malformed_sections(None) == []
        assert v2._s4_malformed_sections(["x"]) == ["<top-level>"]
        # unknown keys are never shape-checked (merge-and-drop)
        assert v2._s4_malformed_sections({"model_invented": "nope"}) == []

    def test_retractions_only_delta_merges(self, monkeypatch):
        """I-1: the legacy 4-section gate DROPPED a retractions-only S4 —
        silent data loss. The fixed gate merges any content-bearing section."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "1")
        retr = [{"content": "we believed X"}]

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GAP REVIEWER" in system:
                return json.dumps({"retractions": retr})
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": "we decided X"}])
        assert out["embed_list"]["retractions"] == retr
        assert "s4_delta_empty" not in out["stats"]

    def test_all_empty_arrays_delta_is_silent(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "1")

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GAP REVIEWER" in system:
                return json.dumps({"retractions": [], "points": []})
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": "we decided X"}])
        assert out["stats"]["partial_gap_fill"]["added_items"] == 0
        assert out["error_census"] == {}
        assert not any("kept S2 output" in w for w in out["warnings"])

    def test_malformed_section_census_and_valid_sections_still_merge(
            self, monkeypatch):
        """Malformed ≠ empty: the malformed section is censused AND the
        remaining valid sections merge (no whole-reject, no silent loss)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "1")

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GAP REVIEWER" in system:
                return json.dumps({"entities": "garbage",
                                   "points": [{**_pt("a brand new gap claim"),
                                               "quote": "we decided X",
                                               "source_turn_id": 0}]})
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": "we decided X"}])
        assert out["error_census"].get("gap_fill_shape_error") == 1
        assert any("malformed section" in e for e in out["errors"])
        assert "s4_delta_empty" not in out["stats"]
        contents = {p["content"] for p in out["embed_list"]["points"]}
        assert "a brand new gap claim" in contents
        assert "single-flash with granularity is the working path" in contents

    # ── compliance flag ────────────────────────────────────────────────

    @staticmethod
    def _two_point_s2():
        return {"entities": [], "events": [],
                "points": [_pt("A"), _pt("B")],
                "operators": [], "chain_notes": [], "link_before_create": []}

    def _run(self, monkeypatch, s4_body, delta=True):
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_S4_DELTA", "1" if delta else "0")
        s2 = self._two_point_s2()

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "story"
            if "GAP REVIEWER" in system:
                return json.dumps(s4_body)
            return json.dumps(s2)

        return v2.extract_session_v2(
            MockModel(resp), [{"role": "user", "content": "x"}])

    def test_the_s4_compliance_flags_are_gone_from_the_pipeline(
            self, monkeypatch):
        """#11002 retired the S4 delta-compliance signal with the stage: no
        `s4_delta` / `s4_delta_empty` / `s4_delta_reemit_suspect` key is
        published, while the E4 union accounting still lands on `s4_merge`."""
        gap = self._two_point_s2()
        gap["points"] = [{**pt, "quote": "x", "source_turn_id": 0}
                         for pt in gap["points"]]
        out = self._run(monkeypatch, gap)
        assert "s4_delta" not in out["stats"]
        assert "s4_delta_reemit_suspect" not in out["stats"]
        assert "s4_delta_empty" not in out["stats"]
        assert out["stats"]["s4_merge"]["s2_items"] == 2
        assert out["stats"]["s4_merge"]["merged_items"] == 2


class TestE4Orchestrator:
    def test_s4_drop_does_not_lose_s2_point(self, monkeypatch):
        """The E2E-5 scenario at pipeline level: S2 extracts the early-asserted
        5K fact; S4's gap-review response omits it; the fact must still reach
        the Layer-1 payload and the s4_merge stats must show the keep."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)
        s2_body = {"entities": [], "events": [],
                   "points": [_pt("my personal best 5K time is 27:12")],
                   "operators": [], "chain_notes": [], "link_before_create": []}
        s4_body = {"entities": [], "events": [],
                   "points": [{**_pt("single-flash with granularity is the working path"),
                               "quote": "that's a great time", "source_turn_id": 1}],
                   "operators": [], "chain_notes": [], "link_before_create": []}

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "The user stated their 5K record early in the session."
            if "GAP REVIEWER" in system:
                return json.dumps(s4_body)
            return json.dumps(s2_body)

        conv = [{"role": "user", "content": "my personal best 5K time is 27:12"},
                {"role": "assistant", "content": "that's a great time"}]
        out = v2.extract_session_v2(MockModel(resp), conv)
        contents = {p["content"] for p in out["payload"]["points"]}
        assert "my personal best 5K time is 27:12" in contents
        assert out["stats"]["s4_merge"]["kept_from_s2"] == 1
        assert out["stats"]["s4_merge"]["added_by_s4"] == 1

    def test_s4_empty_is_silent_no_changes(self, monkeypatch):
        """#1789 Task 3: an empty delta IS the correct no-changes response —
        S2 stands, SILENTLY. The old "S4 returned an empty list" warning fired
        on the normal no-gaps case (and would fire on every delta session that
        correctly found nothing); the no-changes signal is now the
        ``s4_delta_empty`` stats key, never a warning."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "GAP REVIEWER" in system:
                return json.dumps({})   # empty list
            return json.dumps(S2_FIXTURE)

        conv = [{"role": "user", "content": "we decided X"}]
        out = v2.extract_session_v2(MockModel(resp), conv)
        assert not any("kept S2 output" in w for w in out["warnings"])
        assert out["stats"]["partial_gap_fill"]["added_items"] == 0
        assert out["error_census"] == {}
        assert out["payload"]["points"]   # S2 output embedded

    def test_s4_exception_keeps_s2_with_error(self, monkeypatch):
        """Existing failure path preserved: S4 raises → S2 stands + error.
        Sleep patched (M3 precedent): an unknown-class exception is
        transient-retried with backoff; real sleeps would slow the test."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setattr(v2.time, "sleep", lambda _: None)

        class BoomModel(MockModel):
            def complete(self, *, system, user, max_tokens=None):
                if "GAP REVIEWER" in system:
                    raise RuntimeError("s4 exploded")
                return "We believed X." if "STORY SUMMARIZER" in system \
                    else json.dumps(S2_FIXTURE)

        conv = [{"role": "user", "content": "we decided X"}]
        out = v2.extract_session_v2(BoomModel([]), conv)
        assert any("gap-fill failed" in e for e in out["errors"])
        assert out["payload"]["points"]   # S2 output embedded


def test_parse_json_handles_markdown_fences():
    """Pilot #1549 research: the model intermittently wraps the S2/S4 embed
    list in ```json code fences — the v2 strict regex reported 'no JSON block
    in output' for PERFECT JSON, driving the 666-parse_error census. The
    robust parser strips the fences."""

    from tortoise.extractor_v2 import _parse_json
    fenced = '```json\n{"entities": [], "points": [{"content": "x"}]}\n```'
    r = _parse_json(fenced)
    assert r["points"][0]["content"] == "x"
    prose_fenced = 'Here you go:\n```json\n{"a": 1}\n```\nDone!'
    assert _parse_json(prose_fenced) == {"a": 1}
    # pure prose still raises -> the caller's parse-retry path
    try:
        _parse_json("I cannot produce that.")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


# ── #1787 Task 2: S2/S4 cap raise 8000→16000 — dense-list completeness ──────

def test_s2_s4_cap_raised_to_16k_completes_dense_list(monkeypatch):
    """#1787 — a dense-session embed list that overflows the old 8000 cap
    must complete in full at the 16000 default: no partial_parse, no tail
    loss, and every emitted point lands in the payload. The mock is
    cap-aware: <=8000 → truncated JSON (finish=length), >8000 → full list."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    dense_points = [
        {"content": f"durable claim number {i} with a verbatim quote "
                    f"\"{'word ' * 40}\" and search_keys [\"k{i}\", \"k{i}b\"]",
         "pointKind": "statement", "about_entities": [f"entity-{i}"],
         "quote": f"quote {i}: " + ("lorem ipsum dolor " * 25),
         "search_keys": [f"k{i}", f"k{i}b"], "tier": "B",
         "slots": {"subject": [{"name": f"entity-{i}", "kind": "core:thing",
                                "confidence": 0.9}]}}
        for i in range(45)
    ]
    full = json.dumps({"entities": [{"name": f"entity-{i}", "kind": "core:thing",
                                     "lifecycle": "created", "supersedes": None}
                                    for i in range(45)],
                       "points": dense_points,
                       "events": [], "operators": [], "chain_notes": [],
                       "link_before_create": []})
    # calibration asserts — the fixture must BOTH overflow 8K under real
    # tokenization (or the test proves plumbing on a sub-8K fixture) AND FIT
    # the 16000 default. 45 points = 47,577 bytes → ≥ 11.9K tokens at the
    # pessimistic 4 chars/token bound (clears 8192) and ≤ 13.6K at 3.5
    # chars/token (fits 16K) — inside [8K, 16K], the observed reval band:
    assert len(full.encode("utf-8")) // 4 >= 8192, \
        "fixture too small: the 45-point dense list must exceed 8K tokens " \
        "(raise point count / quote length until the 4 chars/token bound clears)"
    assert len(full.encode("utf-8")) // 3.5 <= 14000, \
        "fixture too dense: the 45-point list must FIT the 16000 default " \
        "(~3.5 chars/token packing; shrink point count / quote length until " \
        "the upper bound clears — the observed reval lists are 8-16K, which " \
        "is what 16K claims to cover)"
    # the truncated form: cut GENUINELY mid-points-list, inside the points
    # array at an item boundary after point k — leaving the array + outer
    # object UNTERMINATED (rung-3 repair's `+ "}"` closers then cannot produce
    # valid JSON, so rung 4 `_longest_valid_prefix` must recover the head).
    k = 40
    points_json = json.dumps(dense_points)
    depth, closed = 0, 0
    boundary = len(points_json)
    for i, ch in enumerate(points_json):  # walk to the k-th point's close
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                closed += 1
                if closed == k:
                    boundary = i + 1
                    break
    truncated = full[:full.index('"points":') + len('"points":')] \
        + points_json[:boundary]

    class CapAwareModel:
        def __init__(self):
            self.captured = []
            self.last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            self.captured.append(max_tokens)
            self.last_finish_reason = "length" if max_tokens and max_tokens <= 8000 \
                else "stop"
            return truncated if max_tokens and max_tokens <= 8000 else full

    m = CapAwareModel()
    stats = {"llm": {}}
    out = v2.run_s2(m, story="a very dense session story " * 200, stats=stats)
    assert v2._S2_S4_MAX_TOKENS > 8000              # the raise happened
    assert m.captured[-1] == v2._S2_S4_MAX_TOKENS   # the default cap is used
    assert len(out["points"]) == 45                 # full list, no tail loss
    # clean at 16K: run_s2 returns the RAW parsed embed dict — there is NO
    # `error_census` key on it. The partial_parse census bump lives in the
    # S2/S4 stage callers, keyed on stats["partial"] — assert the same
    # signal the callers check:
    assert stats.get("partial") is not True          # clean at 16K
    # #2134 backstop re-pin (Task 0 Step 5): force the OLD cap through
    # _complete_parsed directly WITH the escalation knob monkeypatched to
    # <= base — an un-escalatable truncation is RESIDUAL fail-loud (P2-15:
    # never a silent rung-4 partial of the truncating attempt; the env range
    # [16000..64000] makes esc=8000 unreachable via env — the helper is the
    # only lever).
    monkeypatch.setattr(v2, "_extractor_escalation_tokens", lambda b: 8000)
    m2 = CapAwareModel()
    stats2 = {"llm": {}}
    with pytest.raises(ValueError) as ei:
        v2._complete_parsed(m2, "sys", "usr", max_tokens=8000,
                            stats=stats2)
    assert ei.value.truncated is True   # fail-loud, classed truncated
    assert stats2.get("partial") is not True  # never a silent partial


def test_s2_s4_census_clean_at_16k_through_session(monkeypatch):
    """#1787 P2-12 — MANDATORY mirror of the extract_session_v2-level census
    test at the NEW cap: a dense session through extract_session_v2 with a
    cap-aware mock at the 16000 default must produce NO partial_parse bump
    (error_census["partial_parse"] absent/0) — asserted where the bump
    actually lives (the S2/S4 stage callers)."""
    from tests.test_extractor_reliability import _conv
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)

    class CapAwareSessionModel:
        def __init__(self):
            self.calls = 0
            self.last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            self.last_finish_reason = ("length"
                                       if max_tokens and max_tokens <= 8000
                                       else "stop")
            if "GAP REVIEWER" in system:
                # S4: dense re-emit — full at 16000, truncated at <=8000
                pts = [{"content": f"gap point {i} " + "word " * 40,
                        "pointKind": "statement"} for i in range(40)]
                if max_tokens and max_tokens <= 8000:
                    # cut at the first point's closing brace (item boundary)
                    # so rung 4 _longest_valid_prefix partial-accepts (a cut
                    # with zero complete items falls through to _ParseError).
                    pts_json = json.dumps(pts)
                    boundary = pts_json.index('}') + 1
                    return ('{"entities": [], "events": [], "operators": [], '
                            '"points": ' + pts_json[:boundary])
                return json.dumps({"entities": [], "events": [],
                                   "operators": [], "points": pts,
                                   "link_before_create": []})
            if "STORY SUMMARIZER" in system:
                return "A narrative."
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": [{"content": "s2 base", '
                    '"pointKind": "statement"}]}')

    out = v2.extract_session_v2(CapAwareSessionModel(), _conv())
    assert out["error_census"].get("partial_parse", 0) == 0  # clean at 16K
    # the old-cap path through the SAME callers still bumps the census —
    # `_stage_cap` is read at call time by the S2/S4 callers, so
    # monkeypatching it to 8000 exercises the genuine truncation →
    # partial_parse path:
    # #2134 re-pin (Task 0 Step 5): at the old cap with the escalation knob
    # monkeypatched to <= base (the env range [16000..64000] makes esc=8000
    # unreachable — the helper is the only lever), the genuine truncation is
    # RESIDUAL fail-loud (truncated_parse_error, never a silent rung-4
    # partial of the truncating attempt — P2-15).
    monkeypatch.setattr(v2, "_stage_cap", lambda default: 8000)
    monkeypatch.setattr(v2, "_extractor_escalation_tokens", lambda b: 8000)
    out_old = v2.extract_session_v2(CapAwareSessionModel(), _conv())
    assert out_old["error_census"].get("partial_parse", 0) == 0
    assert out_old["error_census"].get("truncated_parse_error", 0) >= 1


def test_multi_session_haystack_truncation_escalates_or_fails_loud(
        monkeypatch):
    """#2134 Task 6 Step 2 — the mock-only CI guard for the multi-session
    haystack shape (extract_session_v2 runs per haystack session; a dense
    session's S4 emit overflows the 16K cap). POST-fix: every truncating
    session either ESCALATES-RECOVERS (aggregate: ZERO partial_parse /
    ZERO truncated_parse_error, recovery.escalated == sessions, the full
    list survives — never a silent shorter valid=true list) or FAILS LOUD
    when no escalation headroom exists (esc<=base → residual
    truncated_parse_error per session — the census, never a silent
    partial-accept of the truncating attempt)."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    from tests.test_extractor_reliability import _conv

    def _dense_s4(max_tokens):
        pts = [{"content": f"gap point {i} " + "word " * 40,
                "pointKind": "statement",
                "quote": "the plan is durable"} for i in range(40)]
        pts_json = json.dumps(pts)
        boundary = pts_json.index('}') + 1
        return ('{"entities": [], "events": [], "operators": [], '
                '"points": ' + pts_json[:boundary])

    class _MultiSession:
        """S4 emits a dense 40-item list: length-truncated at <=16000 (the
        16K base cap), full at the 32000 escalation. S2 + S1 stay small."""
        last_finish_reason = "stop"

        def __init__(self):
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            if "GAP REVIEWER" in system:
                if max_tokens and max_tokens <= 16000:
                    self.last_finish_reason = "length"
                    return _dense_s4(max_tokens)
                self.last_finish_reason = "stop"
                pts = [{"content": f"gap point {i} " + "word " * 40,
                        "pointKind": "statement",
                        "quote": "the plan is durable"} for i in range(40)]
                return json.dumps({"entities": [], "events": [],
                                   "operators": [], "points": pts,
                                   "link_before_create": []})
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            self.last_finish_reason = "stop"
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": [{"content": "s2 base", '
                    '"pointKind": "statement"}]}')

    # three truncating haystack sessions → three escalation-recoveries
    # (the per-session stats are already stage-rolled by extract_session_v2 —
    # accumulate them the way ingest_v2 does, directly off stats["llm"] /
    # stats["recovery"])
    llm_agg = {"calls": 0, "retries": 0, "truncated": 0, "deadline_aborts": 0}
    rec_agg: dict = {}
    census_agg: dict = {}
    for _ in range(3):
        out = v2.extract_session_v2(_MultiSession(), _conv())
        assert out["errors"] == []            # every truncation recovered
        assert out["error_census"] == {}      # no partial, no residual
        contents = [p["content"] for p in out["embed_list"]["points"]]
        assert "s2 base" in contents
        assert any(c.startswith("gap point 39") for c in contents)
        _llm = out["stats"].get("llm") or {}
        for _k in ("calls", "retries", "truncated", "deadline_aborts"):
            llm_agg[_k] += _llm.get(_k, 0)
        for _k, _v in (out["stats"].get("recovery") or {}).items():
            rec_agg[_k] = rec_agg.get(_k, 0) + _v
        for k, v in out["error_census"].items():
            census_agg[k] = census_agg.get(k, 0) + v
    assert llm_agg["truncated"] == 3          # criterion 3: recorded
    assert rec_agg["escalated"] == 3
    assert rec_agg["escalated_recovered"] == 3
    assert rec_agg["escalated"] == (rec_agg["escalated_recovered"]
                                    + rec_agg.get("escalated_residual", 0)
                                    + rec_agg.get("escalated_abort", 0)
                                    + rec_agg.get("escalated_partial", 0))
    assert census_agg.get("partial_parse", 0) == 0

    # fail-loud arm: no escalation headroom (esc == base 16000) → each
    # session's S4 length is RESIDUAL — the census catches it (never a
    # silent shorter valid=true list, never a rung-4 partial of the
    # truncating attempt)
    monkeypatch.setattr(v2, "_extractor_escalation_tokens", lambda b: 16000)
    census_loud: dict = {}
    for _ in range(3):
        out = v2.extract_session_v2(_MultiSession(), _conv())
        assert out["errors"]                   # fail-loud at the caller
        for k, v in out["error_census"].items():
            census_loud[k] = census_loud.get(k, 0) + v
    assert census_loud.get("truncated_parse_error", 0) == 3
    assert census_loud.get("partial_parse", 0) == 0


def test_over_32k_residual_census_killer_not_partial_parse(monkeypatch):
    """#2134 (plan Task 3 arm): a genuine >32K mega-session — S2 AND S4
    BOTH still length-truncated after the ONE 32000 escalation — is
    DOUBLE-RESIDUAL fail-loud: census truncated_parse_error per stage AND
    the empty_embed_list killer class (the #1987/#2335 signal grades HARD
    per report.py, never a silent partial-accept of the truncating
    attempt, never partial_parse from a truncation-attributed response —
    the conscious, reviewed migration from the #1746 recoverable-partial
    net, pinned here)."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    from tests.test_extractor_reliability import _conv

    class _MegaSession:
        """S2 + S4 truncate at EVERY budget (a >32K list never completes)."""
        last_finish_reason = "length"
        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            self.last_finish_reason = "length"
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": [{"content": "p1", '
                    '"pointKind": "statement"}')

    out = v2.extract_session_v2(_MegaSession(), _conv())
    census = out["error_census"]
    assert census.get("partial_parse", 0) == 0       # never a silent partial
    assert census.get("truncated_parse_error", 0) == 2  # S2 + S4 residuals
    assert census.get("empty_embed_list", 0) == 1    # killer class: HARD
    rec = out["stats"]["recovery"]
    assert rec["escalated"] == 2 and rec["escalated_residual"] == 2
    assert rec["escalated"] == (rec.get("escalated_recovered", 0)
                                + rec["escalated_residual"]
                                + rec.get("escalated_abort", 0)
                                + rec.get("escalated_partial", 0))
    assert out["stats"]["llm"]["truncated"] == 2  # both recorded


def test_s2_residual_then_s4_recovers(monkeypatch):
    """#2134 (plan Task 3 arm): the designed rescue net — S2's emit is a
    genuine >32K truncation (residual fail-loud, truncated_parse_error,
    NO partial_parse) but S4's gap review fits the 32000 knob and RECOVERS
    the list — the session still embeds (never an empty_embed_list on the
    S2-only case)."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    from tests.test_extractor_reliability import _conv

    class _Rescue:
        last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            if "GAP REVIEWER" in system and max_tokens and max_tokens > 16000:
                self.last_finish_reason = "stop"
                pts = [{"content": f"gp{i}",
                        "pointKind": "statement",
                        "quote": "the plan is durable"} for i in range(3)]
                return ('{"entities": [], "events": [], "operators": '
                        '[], "points": ' + json.dumps(pts) + '}')
            self.last_finish_reason = "length"
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": [{"content": "p1", '
                    '"pointKind": "statement"}')

    out = v2.extract_session_v2(_Rescue(), _conv())
    census = out["error_census"]
    assert census.get("partial_parse", 0) == 0
    assert census.get("truncated_parse_error", 0) == 1  # S2 residual only
    assert census.get("empty_embed_list", 0) == 0       # S4 rescued
    contents = [p["content"] for p in out["embed_list"]["points"]]
    assert "gp0" in contents and "gp2" in contents  # S4 recovery embedded
    rec = out["stats"]["recovery"]
    assert rec["escalated"] == 2  # S2 (residual) + S4 (recovered)
    assert rec["escalated_residual"] == 1
    assert rec["escalated_recovered"] == 1


def test_s4_dense_emit_completes_at_16k(monkeypatch):
    """#1787 P1-C (cycle 5) — the S4 re-emit surface (output ≈ 2× S2 — the
    DOMINANT truncation source) must be exercised by a genuinely dense S4
    output at the NEW cap: full list, no partial_parse — then force the OLD
    cap on the SAME fixture to prove the S4 partial-accept backstop still
    fires."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    dense_pts = [
        {"content": f"s4 re-emit point {i} " + ("lorem ipsum dolor " * 30),
         "pointKind": "statement", "about_entities": [f"entity-{i}"],
         "quote": f"quote {i}: " + ("word " * 40),
         "search_keys": [f"k{i}"], "tier": "B",
         "slots": {"subject": [{"name": f"entity-{i}", "kind": "core:thing",
                                "confidence": 0.9}]}}
        for i in range(45)
    ]
    full = json.dumps({"entities": [{"name": f"entity-{i}", "kind": "core:thing",
                                     "lifecycle": "created", "supersedes": None}
                                    for i in range(45)],
                       "points": dense_pts, "events": [], "operators": [],
                       "chain_notes": [], "link_before_create": []})
    # calibration asserts (same discipline as the S2 fixture): 45 points =
    # 48,327 bytes → ≥ 12.1K tokens at 4 chars/token (clears 8192) and
    # ≤ 13.8K at 3.5 (fits 16K):
    assert len(full.encode("utf-8")) // 4 >= 8192, \
        "S4 fixture too small: the 45-point dense re-emit list must exceed " \
        "8K tokens (the S4 re-emit tax surface; raise point count / quote " \
        "length until the 4 chars/token bound clears)"
    assert len(full.encode("utf-8")) // 3.5 <= 14000, \
        "S4 fixture too dense: must FIT the 16000 default (shrink until the " \
        "upper bound clears)"

    class S4CapAwareModel:
        def __init__(self):
            self.last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            self.last_finish_reason = ("length" if max_tokens and max_tokens <= 8000
                                       else "stop")
            if max_tokens and max_tokens <= 8000:
                # old-cap failure mode: cut mid-points-array (rung-4
                # partial-accept recovers the head) — depth-walk to the
                # 20th point's closing brace, leaving the array unterminated
                # so rung-4 recovers the head with partial=True.
                pts_json = json.dumps(dense_pts)
                depth, closed, boundary = 0, 0, len(pts_json)
                for i, ch in enumerate(pts_json):
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            closed += 1
                            if closed == 20:
                                boundary = i + 1
                                break
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": ' + pts_json[:boundary])
            return full

    m = S4CapAwareModel()
    stats = {"llm": {}}
    # _complete_parsed is the seam the S4 caller uses — drive the dense S4
    # emit at the 16000 default:
    out = v2._complete_parsed(m, "sys", "usr", max_tokens=16000, stats=stats)
    assert len(out["points"]) == 45           # full S4 list, no tail loss
    assert stats.get("partial") is not True   # clean at 16K — no partial_parse
    # #2134 backstop re-pin (Task 0 Step 5): force the old 8000 cap WITH the
    # escalation knob monkeypatched to <= base → an un-escalatable
    # truncation is RESIDUAL fail-loud (P2-15: never a silent rung-4
    # partial of the truncating attempt; env range [16000..64000] makes
    # esc=8000 unreachable via env — the helper is the only lever).
    monkeypatch.setattr(v2, "_extractor_escalation_tokens", lambda b: 8000)
    m2 = S4CapAwareModel()
    stats2 = {"llm": {}}
    with pytest.raises(ValueError) as ei:
        v2._complete_parsed(m2, "sys", "usr", max_tokens=8000, stats=stats2)
    assert ei.value.truncated is True   # fail-loud, classed truncated
    assert stats2.get("partial") is not True  # never a silent partial


class TestEscalation2134:
    """#2134 Task 3 — the one-shot S2/S4 escalation net + fail-loud residual
    (R2/R3 contract: ONE escalated `_complete`; four buckets
    recovered/residual/abort/partial; the escalated response is parsed ONCE
    terminally — the #1746 error-informed re-prompt NEVER runs
    post-escalation)."""

    # a length-truncating S2 emit (mid-points cut) with an optional token
    # attrs payload
    TRUNC = ('{"entities": [], "events": [], "operators": [], '
             '"points": [{"content": "p1", "pointKind": "statement"}, '
             '{"content": "p2", "pointKind": "statement"}')
    FULL = ('{"entities": [], "events": [], "operators": [], '
            '"points": [{"content": "p1", "pointKind": "statement"}, '
            '{"content": "p2", "pointKind": "statement"}, '
            '{"content": "p3", "pointKind": "statement"}]}')

    def _cap_aware(self, tokens=(16000, 32000)):
        """attempt-1 (base) length+TRUNC; escalated call (esc) returns full
        with stop."""
        captured = []

        class _M:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                captured.append(max_tokens)
                if max_tokens == tokens[1]:
                    self.last_finish_reason = "stop"
                    self.last_prompt_tokens = 900
                    self.last_completion_tokens = tokens[1] - 200
                    return self.__class__.FULL
                self.last_finish_reason = "length"
                self.last_prompt_tokens = 500
                self.last_completion_tokens = tokens[0]
                return self.__class__.TRUNC
        _M.FULL = self.FULL
        _M.TRUNC = self.TRUNC
        return _M(), captured

    def test_length_escalates_once_and_recovers(self):
        """attempt-1 length at the 16K base → ONE escalated call at 32K
        returns the full list: exactly 2 calls, recovered bucket, no
        partial at the caller."""
        m, captured = self._cap_aware()
        stats: dict = {}
        out = v2.run_s2(m, "STORY", stats=stats)
        assert len(captured) == 2
        assert captured[0] == 16000 and captured[1] == 32000
        assert len(out["points"]) == 3  # full list recovered
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_recovered"] == 1
        assert stats.get("partial") is not True
        assert stats["truncated"] is True  # the truncation is RECORDED

    def test_length_residual_fails_loud(self):
        """The escalated call is STILL length → fail-loud truncated raise,
        residual bucket, never a partial."""
        calls = {"n": 0}

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "length"
                self.last_completion_tokens = max_tokens or 16000
                return '{"entities": []'

        stats: dict = {}
        with pytest.raises(ValueError) as ei:
            v2.run_s2(_M(), "STORY", stats=stats)
        assert calls["n"] == 2  # base + ONE escalated call
        assert ei.value.truncated is True
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_residual"] == 1
        assert stats.get("partial") is not True

    def test_length_residual_cut_at_section_boundary_fails_loud(self):
        """A residual response cut cleanly BETWEEN sections (balanced
        complete-but-shorter JSON that rungs 1-3 WOULD clean-parse) is STILL
        fail-loud truncated — never a silent shorter valid dict (P1-7)."""
        calls = {"n": 0}
        BALANCED_SHORT = ('{"entities": [], "events": [], "operators": [], '
                          '"points": [], "chain_notes": []}')

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "length"
                return BALANCED_SHORT

        stats: dict = {}
        with pytest.raises(ValueError) as ei:
            v2.run_s2(_M(), "STORY", stats=stats)
        assert ei.value.truncated is True  # balanced-but-shorter STILL fails
        assert calls["n"] == 2
        assert stats["recovery"]["escalated_residual"] == 1

    def test_length_truncated_clean_parseable_still_escalates(self):
        """attempt-1 is section-boundary-truncated such that rungs 1-3 would
        clean-parse → escalation fires BEFORE any parse of the truncating
        attempt (exactly 2 calls, full list, never a swallowed shorter
        return — P2-10b)."""
        BALANCED_SHORT = ('{"entities": [], "events": [], "operators": [], '
                          '"points": [], "chain_notes": []}')

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                if max_tokens == 32000:
                    self.last_finish_reason = "stop"
                    return self.__class__.FULL
                self.last_finish_reason = "length"
                return BALANCED_SHORT
        _M.FULL = self.FULL

        m = _M()
        stats: dict = {}
        out = v2.run_s2(m, "STORY", stats=stats)
        assert len(out["points"]) == 3
        assert stats["recovery"]["escalated_recovered"] == 1
        assert stats.get("partial") is not True

    def test_non_length_no_escalation(self):
        """A stop-finish call makes exactly one _complete call (common path
        byte-identical)."""
        calls = {"n": 0}

        class _M:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "stop"
                return self.__class__.FULL
        _M.FULL = self.FULL

        stats: dict = {}
        out = v2.run_s2(_M(), "STORY", stats=stats)
        assert calls["n"] == 1
        assert len(out["points"]) == 3
        assert "escalated" not in (stats.get("recovery") or {})

    def test_length_on_reparse_attempt_escalates(self):
        """[base stop-unparseable → error-informed re-prompt at base cap →
        attempt-2 length] → the length escalates (3 calls total
        [base, base-reprompt, esc]) AND llm.calls == 3 (R3-3 running totals)."""
        calls = {"n": 0}

        class _M:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                if calls["n"] == 1:  # base: stop-unparseable
                    self.last_finish_reason = "stop"
                    return "not json"
                if calls["n"] == 2:  # re-prompt at base: length
                    self.last_finish_reason = "length"
                    return '{"entities": []'
                # escalated call: full
                self.last_finish_reason = "stop"
                return self.__class__.FULL
        _M.FULL = self.FULL

        stats: dict = {}
        out = v2.run_s2(_M(), "STORY", stats=stats)
        assert calls["n"] == 3
        assert len(out["points"]) == 3
        assert stats["recovery"]["escalated_recovered"] == 1
        assert stats["attempts"] == 3  # llm.calls==3 at the roll-up

    def test_escalated_stop_malformed_ladder_terminal(self):
        """R2/R3: escalated response is stop-but-malformed WITH a valid
        rung-4 prefix → the head is returned + partial_parse +
        escalated_partial (NOT recovered), exactly 2 calls, NO re-prompt."""
        calls = {"n": 0}

        class _M:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                if calls["n"] == 1:  # base length
                    self.last_finish_reason = "length"
                    return '{"entities": []'
                # escalated: stop + malformed with a valid prefix
                self.last_finish_reason = "stop"
                return ('{"entities": [{"name": "e1", "kind": "core:thing"}, '
                        '{"name": "e2"')  # rung-4 recovers e1

        stats: dict = {}
        out = v2.run_s2(_M(), "STORY", stats=stats)
        assert calls["n"] == 2  # NO base-cap third call (R3-1/R3-2 pin)
        assert stats.get("partial") is True
        assert stats["recovery"]["escalated_partial"] == 1
        assert stats["recovery"].get("escalated_recovered", 0) == 0
        names = [e["name"] for e in out["entities"]]
        assert "e1" in names and "e2" not in names

    def test_escalated_call_abort_falls_back_to_head_reparse(self):
        """The escalated call RAISES (transient-after-retries) →
        escalated_abort + canonical-then-rung-4 head-reparse of the retained
        truncating response, always classed partial_parse (never a silent
        discard)."""
        class _EscRaises:
            last_finish_reason = "length"
            def __init__(self):
                self.calls = 0
            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                if max_tokens == 32000:
                    raise TimeoutError("model call exceeded deadline")
                self.last_finish_reason = "length"
                # retained response: mid-list cut with ONE recoverable item
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "p1", '
                        '"pointKind": "statement"}, {"content": "p2"')

        stats: dict = {}
        out = v2.run_s2(_EscRaises(), "STORY", stats=stats)
        assert stats["recovery"]["escalated_abort"] == 1
        assert stats["recovery"]["escalated"] == 1
        assert stats.get("partial") is True
        contents = [p["content"] for p in out["points"]]
        assert contents == ["p1"]  # the recoverable head was used
        # R3-3/P1-39 (review round): the escalated call's except-branch
        # overwrote stats["attempts"] before raising (retries=1 → 2 esc
        # attempts) — the abort arm re-accumulates base + esc so the session
        # llm.calls roll-up counts all 3 calls (1 base + 2 esc).

    def test_escalated_abort_llm_calls_counts_all_calls(self):
        """R3-3/P1-39 (code-review round 2): the escalated-call RAISE path
        re-accumulates base + esc attempts into the running totals — the
        abort arm is not allowed to undercount `llm.calls` (base 1 + esc
        retries=1 → 2 esc attempts = 3 total at the roll-up)."""
        class _EscRaises:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                if max_tokens == 32000:
                    raise TimeoutError("model call exceeded deadline")
                self.last_finish_reason = "length"
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "p1", '
                        '"pointKind": "statement"}, {"content": "p2"')

        stats: dict = {}
        v2.run_s2(_EscRaises(), "STORY", stats=stats)
        assert stats["attempts"] == 3  # 1 base + 2 escalated (retries=1)
        assert stats["recovery"]["escalated_abort"] == 1

    def test_length_truncation_at_base_ge_esc_still_fails_loud(
            self, monkeypatch):
        """#2134: when the base cap is RAISED to >= the escalation knob
        (the #1787 cap lever not in lockstep with the escalation budget),
        an S2/S4 length is RESIDUAL fail-loud with NO escalation episode
        recorded (escalated stays 0 — the guard fires before any counter
        bump, matching the invariant)."""
        monkeypatch.setattr(v2, "_extractor_escalation_tokens",
                            lambda b: 20000)

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "length"
                return '{"entities": []'

        stats: dict = {}
        with pytest.raises(ValueError) as ei:
            v2._complete_parsed(_M(), "sys", "usr", max_tokens=20000,
                                stats=stats)
        assert ei.value.truncated is True
        rec = stats["recovery"]
        assert rec.get("escalated", 0) == 0  # no episode fired
        assert rec.get("escalated_residual", 0) == 0

    def test_residual_seam_keys_are_per_list_max_not_sum(self):
        """R3-6/plan contract (code-review round 2): on a residual episode
        the base and escalated emissions are overlapping prefixes of the
        SAME list — the per-seam key is the per-list LOWER BOUND (the
        longest truncated emission, max), never a sum that exceeds the true
        list size; the combined seam-less key keeps the total-spend SUM
        semantics (both billed calls)."""
        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "length"
                self.last_prompt_tokens = 500
                self.last_completion_tokens = (16000 if max_tokens == 16000
                                               else 32000)
                return '{"entities": []'

        stats: dict = {}
        with pytest.raises(ValueError) as ei:
            v2.run_s2(_M(), "STORY", stats=stats)
        assert ei.value.truncated is True
        rec = stats["recovery"]
        # per-seam: max(16000 base, 32000 esc) == 32000 — a true list
        # between 32K and 48K is bounded BELOW by 32K, never "48K+"
        assert rec["truncation_completion_tokens_s2"] == 32000
        assert rec["truncation_prompt_tokens_s2"] == 500
        # combined: total truncation spend — both billed calls
        assert rec["truncation_completion_tokens"] == 48000
        assert rec["escalated"] == 1 and rec["escalated_residual"] == 1

    def test_s1_esc_le_base_no_escalation_event(self, monkeypatch):
        """run_s1 with no escalation headroom records NO escalation episode
        (escalated == 0 == buckets — the 3-bucket invariant stays literal
        under the no-headroom config; the per-seam s1 truncation keys DO
        record the base truncation, matching _complete_parsed's ordering)."""
        monkeypatch.setattr(v2, "_extractor_escalation_tokens",
                            lambda b: b)  # esc == base -> no headroom
        calls = {"n": 0}

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "length"
                self.last_completion_tokens = 1500
                return "A truncated narrative."

        stats: dict = {}
        out = v2.run_s1(_M(), "CONV", stats=stats)
        assert calls["n"] == 1  # no escalated call
        assert out == "A truncated narrative."
        rec = stats["recovery"]
        assert rec.get("escalated", 0) == 0
        assert rec.get("escalated_residual", 0) == 0
        assert rec.get("escalated_recovered", 0) == 0
        # the truncation itself IS recorded per-seam (R3-6) + combined
        assert rec["truncation_completion_tokens_s1"] == 1500

    def test_s1_recovered_escalation_does_not_inflate_seam_overage(self):
        """R3-6/plan contract: the per-seam s1 keys measure TRUNCATED calls
        only — a RECOVERED escalated call's full output lands in the
        escalation_*_tokens delta, never in the truncation overage (a
        recovered call was never length-truncated)."""
        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                if max_tokens == 32000:
                    self.last_finish_reason = "stop"
                    self.last_completion_tokens = 6000
                    return "A full recovered narrative."
                self.last_finish_reason = "length"
                self.last_completion_tokens = 1500
                return "A truncated narrative."

        stats: dict = {}
        out = v2.run_s1(_M(), "CONV", stats=stats)
        assert out == "A full recovered narrative."
        rec = stats["recovery"]
        assert rec["escalated_recovered"] == 1
        # seam keys: base truncation only (1500), NEVER base + recovered
        assert rec["truncation_completion_tokens_s1"] == 1500
        # the recovered call's spend IS captured by the D6 delta
        assert rec["escalation_output_tokens"] == 6000

    def test_escalated_call_abort_on_reprompt_path_reparses_truncating_response(self):
        """Plan Task 3 arm (second-model-gate): [base stop-unparseable →
        error-informed re-prompt at base → attempt-2 LENGTH → esc RAISES]
        must reparse the attempt-2 (length) response's head — the retained
        response is the LATEST truncating emission, and the session
        llm.calls roll-up counts all 4 calls (1 base + 1 re-prompt + 2 esc
        attempts)."""
        class _M:
            last_finish_reason = "stop"
            def __init__(self):
                self.calls = 0
            def complete(self, *, system, user, max_tokens=None):
                self.calls += 1
                if self.calls == 1:  # base: stop-garbage
                    self.last_finish_reason = "stop"
                    return "not json"
                if self.calls == 2:  # re-prompt at base: length cut
                    self.last_finish_reason = "length"
                    return ('{"entities": [], "events": [], "operators": '
                            '[], "points": [{"content": "p2head", '
                            '"pointKind": "statement"}, {"content": "tail"')
                # escalated call: raises
                raise TimeoutError("model call exceeded deadline")

        m = _M()
        stats: dict = {}
        out = v2.run_s2(m, "STORY", stats=stats)
        assert m.calls == 4  # base + re-prompt + 2 escalated attempts
        contents = [p["content"] for p in out["points"]]
        assert contents == ["p2head"]  # attempt-2's head was reparsed
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_abort"] == 1
        assert stats["attempts"] == 4  # 1 base + 1 re-prompt + 2 esc
        assert stats.get("partial") is True

    def test_escalated_call_stall_detection_bounded(self):
        """Plan Task 3 arm (P1-6/P2-12b): the escalated _complete call passes
        NO read-timeout kwarg (model_adapters stays at its (10, 60) stall
        bound — only the deadline auto-scales with the esc budget)."""
        seen = {}
        import tortoise.extractor_v2 as _v2
        orig = _v2._complete

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "length"
                return '{"entities": []'

        def spy(model, system, user, *, max_tokens=None, retries=None,
                **kw):
            if max_tokens == 32000:
                seen["kw"] = kw
            return orig(model, system, user, max_tokens=max_tokens,
                        retries=retries, **kw)
        _v2._complete = spy
        try:
            stats: dict = {}
            with pytest.raises(ValueError):
                v2.run_s2(_M(), "STORY", stats=stats)
        finally:
            _v2._complete = orig
        assert seen.get("kw") is not None
        assert "read_timeout" not in seen["kw"]  # stall bound unscaled (P1-6)

    def test_escalation_token_accumulation_single_call(self):
        """D6/R3: the escalation delta == the escalated call's post-return
        in-stats tokens; the base call's wasted output is the separate
        escalation_base_* fields. (Abort-arm accumulate-NONE is exercised by
        the abort test: no escalation_* delta keys are written there.)"""
        m, _ = self._cap_aware()
        stats: dict = {}
        v2.run_s2(m, "STORY", stats=stats)
        rec = stats["recovery"]
        assert rec["escalation_output_tokens"] == 32000 - 200
        assert rec["escalation_prompt_tokens"] == 900
        assert rec["escalation_base_output_tokens"] == 16000
        assert rec["escalation_base_prompt_tokens"] == 500

    def test_escalated_call_deadline_scales(self):
        """D5: the escalated call resolves a deadline >= 0.05 x esc — the
        _complete seam computes _scaled_deadline(600, esc)."""
        seen = {}

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                return "{}"
        # patch _complete to observe the escalated call's deadline
        import tortoise.extractor_v2 as _v2
        orig = _v2._complete

        def spy(model, system, user, *, max_tokens=None, retries=None,
                **kw):
            if max_tokens == 32000:
                seen["deadline"] = _v2._scaled_deadline(600, max_tokens)
            return orig(model, system, user, max_tokens=max_tokens,
                        retries=retries, **kw)
        _v2._complete = spy
        try:
            stats: dict = {}
            with pytest.raises(ValueError):
                v2.run_s2(_M(), "STORY", stats=stats)
        finally:
            _v2._complete = orig
        assert seen["deadline"] >= 0.05 * 32000  # 1600s scaled

class TestSeamOutTokens2408:
    """#2408 Task 0 — the healthy-path per-seam output-token accumulator
    (s2_out_tokens / s4_out_tokens): recorded ONLY on clean terminal success
    (the final call whose list was embedded), never on abort/residual/
    partial arms, never on seam=None."""

    def _stop_model(self, tokens=1234, body=None):
        class _M:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "stop"
                self.last_prompt_tokens = 400
                self.last_completion_tokens = tokens
                return (body if body is not None else
                        '{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "p1", "pointKind": "statement"}]}')
        return _M()

    def test_s2_success_records_out_tokens(self):
        m = self._stop_model(tokens=1234)
        stats: dict = {}
        out = v2.run_s2(m, "STORY", stats=stats)
        assert out["points"][0]["content"] == "p1"
        rec = stats["recovery"]
        assert rec["s2_out_tokens"] == 1234
        assert "s4_out_tokens" not in rec
        assert "truncation_completion_tokens_s2" not in rec

    def test_s4_success_records_out_tokens(self):
        m = self._stop_model(tokens=777)
        stats: dict = {}
        v2._complete_parsed(
            m, v2.render_s4_prompt("STORY", {"degraded": False}, {}),
            "Complete the embed list.",
            max_tokens=v2._stage_cap(v2._S2_S4_MAX_TOKENS),
            stats=stats, seam="s4")
        rec = stats["recovery"]
        assert rec["s4_out_tokens"] == 777
        assert "s2_out_tokens" not in rec

    def test_escalation_recovered_records_out_tokens(self):
        """A length-then-escalate-and-recover S2 call records the ESCALATED
        call's tokens as s2_out_tokens (the list that got embedded); the
        base call's truncated tokens stay in truncation_completion_tokens_s2.
        No double count of a single concept."""
        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                if max_tokens == 32000:
                    self.last_finish_reason = "stop"
                    self.last_completion_tokens = 31000
                    return ('{"entities": [], "events": [], "operators": [], '
                            '"points": [{"content": "p1", "pointKind": "statement"}, '
                            '{"content": "p2", "pointKind": "statement"}]}')
                self.last_finish_reason = "length"
                self.last_completion_tokens = 16000
                return ('{"entities": [], "events": [], "operators": [], '
                        '"points": [{"content": "p1", "pointKind": "statement"}')
        stats: dict = {}
        out = v2.run_s2(_M(), "STORY", stats=stats)
        assert len(out["points"]) == 2  # recovered
        rec = stats["recovery"]
        assert rec["s2_out_tokens"] == 31000       # the escalated list
        assert rec["truncation_completion_tokens_s2"] == 16000  # the base
        assert rec["escalated_recovered"] == 1

    def test_residual_abort_partial_no_out_tokens(self):
        """Residual (fail-loud), abort (escalated raise → head-reparse),
        and rung-4 partial arms record NO sX_out_tokens — a partial-list
        size must never masquerade as a healthy total."""
        # residual: both calls length, no recoverable prefix
        class _Residual:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "length"
                self.last_completion_tokens = max_tokens or 16000
                return '{"entities": []'
        stats: dict = {}
        with pytest.raises(ValueError):
            v2.run_s2(_Residual(), "STORY", stats=stats)
        assert "s2_out_tokens" not in stats.get("recovery", {})
        # rung-4 partial: stop-reason malformed with a schema-valid prefix
        # head → _parse_json_robust partial-accepts (stats["partial"]=True)
        PARTIAL_HEAD = ('{"entities": [{"name": "X", "kind": "core:plan", '
                        '"lifecycle": "created", "supersedes": null, "note": null}], '
                        '"events": [], "operators": [], "points": [{"content": "p1", '
                        '"pointKind": "statement", "about_entities": [], "slots": null}],')
        class _Partial:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                self.last_finish_reason = "stop"
                self.last_completion_tokens = 9000
                return PARTIAL_HEAD  # truncated-malformed but valid prefix
        stats2: dict = {}
        out = v2.run_s2(_Partial(), "STORY", stats=stats2)
        assert stats2.get("partial") is True
        assert "s2_out_tokens" not in stats2.get("recovery", {})
        assert out  # partial-accepted head still returned

    def test_escalated_partial_arm_records_no_out_tokens(self):
        """The escalated call returns stop-but-malformed with a valid prefix
        head → rung-4 partial-accept on the ESCALATED response (escalated_
        partial bucket, stats[partial]=True) — the partial head must NOT be
        recorded as a healthy out-token total."""
        PARTIAL_ESC = ('{"entities": [{"name": "X", "kind": "core:plan", '
                       '"lifecycle": "created", "supersedes": null, "note": null}], '
                       '"events": [], "operators": [], "points": [{"content": "p1", '
                       '"pointKind": "statement", "about_entities": [], "slots": null}],')
        calls = {"n": 0}

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                if max_tokens == 32000:
                    self.last_finish_reason = "stop"
                    self.last_completion_tokens = 31000
                    return PARTIAL_ESC  # malformed-but-valid-prefix
                self.last_finish_reason = "length"
                self.last_completion_tokens = 16000
                return '{"entities": []'

        stats: dict = {}
        v2.run_s2(_M(), "STORY", stats=stats)
        assert calls["n"] == 2
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_partial"] == 1
        assert stats.get("partial") is True
        assert "s2_out_tokens" not in rec  # partial head never a healthy total

    def test_seam_none_no_out_tokens(self):
        """The kind_classifier adjudication shape (seam=None) contributes
        no per-seam out-token key."""
        m = self._stop_model(tokens=500)
        stats: dict = {}
        v2._complete_parsed(m, "s", "u", max_tokens=16000, stats=stats,
                            seam=None)
        assert "s2_out_tokens" not in stats.get("recovery", {})
        assert "s4_out_tokens" not in stats.get("recovery", {})


class TestS1Escalation2134:
    """#2134 Task 4 — the S1 one-shot escalation wrap (three buckets:
    recovered/residual/abort; no partial bucket — S1 has no parse ladder)."""

    def _s1_model(self, mode, calls_box):
        """mode: recover (esc returns stop+full) | residual (esc still
        length) | abort (esc raises)."""
        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls_box["n"] += 1
                if max_tokens == 32000:  # escalated call
                    if mode == "recover":
                        self.last_finish_reason = "stop"
                        return "A full recovered narrative."
                    if mode == "residual":
                        self.last_finish_reason = "length"
                        self.last_completion_tokens = 32000
                        return "A still-truncated narrative."
                    raise TimeoutError("model call exceeded deadline")
                # base call truncates
                self.last_finish_reason = "length"
                self.last_prompt_tokens = 700
                self.last_completion_tokens = 1500
                return "A truncated narrative."
        return _M()

    def test_s1_length_escalates_once_and_recovers(self):
        calls = {"n": 0}
        stats: dict = {}
        out = v2.run_s1(self._s1_model("recover", calls), "CONV",
                        stats=stats)
        assert calls["n"] == 2
        assert out == "A full recovered narrative."
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_recovered"] == 1
        assert stats["truncated"] is True   # the truncation is RECORDED (P1-2)
        # R3-3 mirror: llm.calls counts BOTH calls at the roll-up
        assert stats["attempts"] == 2
        # per-seam s1 keys (R3-6) + the escalation delta
        assert rec["truncation_completion_tokens_s1"] >= 1500

    def test_s1_non_length_single_call(self):
        calls = {"n": 0}
        class _Ok:
            last_finish_reason = "stop"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "stop"
                return "A clean narrative."
        out = v2.run_s1(_Ok(), "CONV", stats={})
        assert calls["n"] == 1
        assert out == "A clean narrative."

    def test_s1_escalated_residual_returns_truncated_summary(self):
        calls = {"n": 0}
        stats: dict = {}
        out = v2.run_s1(self._s1_model("residual", calls), "CONV",
                        stats=stats)
        assert calls["n"] == 2
        assert out == "A still-truncated narrative."  # kept, not a raise
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_residual"] == 1
        assert stats["truncated"] is True

    def test_s1_escalated_call_abort_returns_attempt_summary(self):
        calls = {"n": 0}
        stats: dict = {}
        out = v2.run_s1(self._s1_model("abort", calls), "CONV", stats=stats)
        assert calls["n"] == 2
        assert out == "A truncated narrative."  # attempt-1 kept (P1-21)
        rec = stats["recovery"]
        assert rec["escalated"] == 1 and rec["escalated_abort"] == 1

    def test_s1_bucket_equality_at_rollup(self):
        """escalated == recovered + residual + abort at the real
        _rollup_recovery boundary across all three arms."""
        llm_stats = {"calls": 0, "retries": 0, "truncated": 0,
                     "deadline_aborts": 0}
        recovery_stats: dict = {}
        for mode in ("recover", "residual", "abort"):
            stats: dict = {}
            v2.run_s1(self._s1_model(mode, {"n": 0}), "CONV", stats=stats)
            v2._rollup_llm(llm_stats, stats)
            v2._rollup_recovery(recovery_stats, stats)
        assert recovery_stats["escalated"] == 3
        assert recovery_stats["escalated"] == (
            recovery_stats.get("escalated_recovered", 0)
            + recovery_stats.get("escalated_residual", 0)
            + recovery_stats.get("escalated_abort", 0))
        assert llm_stats["calls"] == 6  # 2 per escalated chunk
        assert llm_stats["truncated"] == 3  # every escalation is recorded


class TestEdusChunksRescue2335:
    """#2335 WI-1b — the product-lane size/density fields: EDU(turn) count,
    S1-chunk count (already in stats, pinned here), and the S4-full-rescue
    episode counter (S2 produced nothing → S4 non-empty full re-emission
    ~2×; today only llm.calls doubles). The rescue counter is a NEW guarded
    increment — the S4 merge runs on EVERY non-empty S4, so counting every
    merge would corrupt the measurement (the S2-empty guard is added)."""

    def _conv(self, turns=3):
        out = []
        for i in range(turns):
            out.append({"role": "user", "content": f"turn {i} content"})
            out.append({"role": "assistant", "content": f"reply {i}"})
        return out

    def test_stats_carries_edu_count(self):
        """EDU count (len(_edus_from_conversation) — content-bearing turns
        only, 1:1 with the product EDU == turn) is surfaced in stats."""
        from tortoise import extractor_v2 as v2
        conv = self._conv(turns=3)

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "The session covered the plan."
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(MockModel(resp), conv)
        st = out["stats"]
        assert "edus" in st, "stats must carry the EDU(turn) count"
        assert st["edus"] == 6, st  # 3 user + 3 assistant content turns
        assert st["chunks"] == 1, st  # pinned: S1-chunk count already present

    def test_gap_fill_full_rescue_counts_when_s2_empty(self):
        """S2 empty (any cause) + the relocated gap review rebuilding the list
        → the rescue counter increments exactly once (the class `s4_full_rescues`
        counted before `run_s4` was removed, #11002)."""
        from tortoise import extractor_v2 as v2
        conv = [{"role": "user", "content": "we decided X"}]
        rescued = {
            "entities": [{"name": "single-flash pipeline", "kind": "core:plan",
                          "lifecycle": "created"}],
            "events": [],
            "points": [{"content": "single-flash with granularity is the "
                                  "working path", "pointKind": "statement",
                        "quote": "we decided X", "source_turn_id": 0}],
            "operators": [], "chain_notes": [], "link_before_create": []}

        calls = {"s2": 0, "gap": 0}
        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "MAPPER" in system:  # S2
                calls["s2"] += 1
                return json.dumps({"entities": [], "events": [], "points": [],
                                   "operators": []})  # S2 EMPTY
            if "GAP REVIEWER" in system:
                calls["gap"] += 1
                return json.dumps(rescued)
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(MockModel(resp), conv)
        st = out["stats"]
        assert out["payload"] is not None, "the gap review rescued the session"
        assert calls["gap"] >= 1
        assert st["partial_gap_fill"].get("full_rescue") == 1, (
            "S2-empty → gap-review-full must count exactly one rescue episode")
        assert st["s4_merge"]["added_by_s4"] > 0

    def test_no_rescue_when_s2_produced(self):
        """Normal path (S2 produced content) → NO rescue count — the merge
        runs on every review, so without the S2-empty guard this would
        over-count (the measurement-corruption hazard)."""
        from tortoise import extractor_v2 as v2
        conv = [{"role": "user", "content": "we decided X"}]

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "MAPPER" in system:
                return json.dumps(S2_FIXTURE)  # S2 produced content
            if "GAP REVIEWER" in system:
                return json.dumps(S2_FIXTURE)
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(MockModel(resp), conv)
        st = out["stats"]
        assert st["partial_gap_fill"].get("full_rescue") is None, (
            "a normal review over a non-empty S2 base is NOT a rescue")
        assert st["s4_merge"]["s2_items"] > 0  # S2 base entered the merge

    def test_full_rescue_counts_when_only_the_mention_channel_carried(self,
                                                                     monkeypatch):
        """S2-empty, but `route_mentions` wrote BOOKKEEPING keys → still a rescue.

        The guard used to be `any((embed_list or {}).values())`, i.e. mapping
        truthiness. `route_mentions` writes `mention_stats` (an 8-key dict) plus
        `mentions` onto the SAME mapping whenever `TORTOISE_REFERENTIALITY` is
        armed, so a batch with ZERO candidates in every candidate section read as
        non-empty and this counter — the ~2× cost band — silently stayed at 0 on
        every armed run (review round 7, P2). The population is reachable without
        contrivance: a model that emits the `mentions[]` channel and no candidates
        is the channel-only shape `route_mentions` documents.
        """
        from tortoise import extractor_v2 as v2
        monkeypatch.setenv("TORTOISE_REFERENTIALITY", "1")
        conv = [{"role": "user", "content": "we decided X"}]

        rescued = {
            "entities": [{"name": "single-flash pipeline", "kind": "core:plan",
                          "lifecycle": "created"}],
            "events": [],
            "points": [{"content": "single-flash with granularity is the "
                                  "working path", "pointKind": "statement",
                        "quote": "we decided X", "source_turn_id": 0}],
            "operators": [], "chain_notes": [], "link_before_create": []}

        def resp(system, user):
            if "STORY SUMMARIZER" in system:
                return "We believed X."
            if "MAPPER" in system:  # S2 — the channel ONLY, no candidates
                return json.dumps({"entities": [], "events": [], "points": [],
                                   "operators": [],
                                   "mentions": [{"surface": "it",
                                                 "rule_id":
                                                 "referentiality.pronoun"}]})
            if "GAP REVIEWER" in system:
                return json.dumps(rescued)
            return json.dumps(S2_FIXTURE)

        out = v2.extract_session_v2(MockModel(resp), conv)
        st = out["stats"]
        assert st["partial_gap_fill"].get("full_rescue") == 1, (
            "a bookkeeping key on the embed list is not an S2 candidate — the "
            "S2-empty → gap-review rescue must still count")
        assert st["s4_merge"]["added_by_s4"] > 0


class TestKindClassifierAdjudication2134:
    def test_kind_classifier_adjudication_length_no_escalation(self):
        """#2134 P1-30: the kind_classifier adjudication seam passes
        escalate=False — a length at ADJUDICATION_MAX_TOKENS makes exactly
        ONE _complete call (no 21x escalation) and today's ladder behavior
        is preserved verbatim."""
        calls = {"n": 0}

        class _M:
            last_finish_reason = "length"
            def complete(self, *, system, user, max_tokens=None):
                calls["n"] += 1
                self.last_finish_reason = "length"
                return "not json at all"

        stats: dict = {}
        with pytest.raises(ValueError) as ei:
            v2._complete_parsed(_M(), "sys", "usr", max_tokens=1500,
                                stats=stats, escalate=False)
        assert calls["n"] == 1  # escalation is scoped OUT of this seam
        assert ei.value.truncated is True
        # wiring guard: the adjudication call site passes escalate=False
        import tortoise.kind_classifier as kc
        with open(kc.__file__) as _f:
            src = _f.read()
        assert "escalate=False" in src


# ── #2552 layer-2 operator-emission semantics (remaining fix waves) ───────


class TestOperatorSemantics2552:
    """Hermetic emission-semantics pins for the #2552 remaining waves — the
    #2514 operator corpus measured 0/4 edge_correct (diagnosis in PR #2556):
    op_02 NEGATE src/dst inverted, op_03 MITIGATES emission gap (risk point
    fused into the action, no mitigation structure), op_04 SUPERSEDE partial
    (no point-level decision-reversal → CORRECTS path), plus the grader leg
    (paraphrase band — graded in test_write_path_grading.py). Prompt-render
    pins assert the emission CONTRACT reaches both mapping stages; the
    execute_embed pins assert the deterministic folds. No API — hermetic."""

    # ── prompt/output-contract pins ──────────────────────────────────────

    def test_s2s4_prompts_carry_nand_direction_rule(self):
        """op_02: both mapping stages instruct the NAND direction — src =
        the ATTACKING counter-claim (the newer claim), dst = the claim under
        attack (NAND points AT what it refutes, #909 new-claim-attacks-
        existing). The inverted emission measured on the corpus (older
        hypothesis listed as the attacker) must not survive an informed
        mapper."""
        for prompt in (v2.render_s2_prompt(), v2.render_s4_prompt("S", {}, {}),
                       v2.render_s2_prompt(core_only=True),
                       v2.render_s4_prompt("S", {}, {}, core_only=True)):
            assert "new-claim-attacks-existing" in prompt
            assert "NAND points AT what it refutes" in prompt
            assert "ATTACKING counter-claim" in prompt
        # the S2 semantic core (verbose) carries its own direction bullet
        assert "NAND DIRECTION (#909" in v2.S2_TMPL

    def test_s2s4_prompts_carry_risk_and_mitigation_structure(self):
        """op_03: a risk/concern claim is its OWN durable point (never fused
        into the action that closes it) and a mitigation is a graded
        dampener ON AN OPERATOR edge (src = action content, target_edge =
        the dampened edge, strength 0.10-0.50 graded onto the `decrease`
        ladder read as the DECREASE ladder — never a refutation) — the shared
        rule block reaches both mapping stages.

        ⛔ THE FORMULA IS THE CORRECTED ONE (#14936 review P2-B / #15666 review
        P2-3). This used to pin `w_eff = w * (1 - strength)`, the formula the
        #14936 ruling SUPERSEDES: the engine now prices `w * m` with `m` a
        ladder cell, so the prompt was teaching the model an effect the engine
        does not compute (`0.30` yields ×0.625, not ×0.70), and every extracted
        mitigation landed weaker than the prompt told it to expect. Asserting
        the stale string was itself the defect — a pin on prose that the code
        had already left behind. The pin therefore now runs the other way, and
        asserts BOTH halves of the live rule: the ladder the engine actually
        grades onto, and the `w * m` composition it prices with.
        """
        for prompt in (v2.render_s2_prompt(), v2.render_s4_prompt("S", {}, {}),
                       v2.render_s2_prompt(core_only=True),
                       v2.render_s4_prompt("S", {}, {}, core_only=True)):
            assert "RISK/RELEVANCE CLAIMS ARE DURABLE POINTS" in prompt
            assert "MITIGATES = graded relevance dampener ON AN OPERATOR edge" in prompt
            assert "w_eff = w * m" in prompt, (
                "the prompt no longer states the composition the engine prices "
                "with — `w_eff = w * m`, `m` a ladder cell")
            assert "the engine GRADES that number" in prompt
            assert "0.10 = ×0.80, 0.30 = ×0.625, 0.50 = ×0.50" in prompt
            assert "1 - strength" not in prompt, (
                "the prompt still hands the model #2315's `1 - strength` "
                "arithmetic; the engine grades the number onto the closed "
                "ladder, so a reader who copies it writes a weight that no "
                "longer exists")

    def test_s4_prompt_carries_decision_reversal_rule_and_contract_key(self):
        """op_04: the S4 rules carry the DECISION/CLAIM REVERSAL recipe
        (point supersedes only against an EARLIER-session claim surfaced by
        search; in-session reversals are state/validity semantics) and the
        OUTPUT_CONTRACT's points fragment advertises the ``supersedes`` key
        (id|content|null) so both mapping stages can emit it."""
        assert "DECISION/CLAIM REVERSAL" in v2.S4_TMPL
        assert '"supersedes": "existing-id|content|null"' in v2.OUTPUT_CONTRACT
        for prompt in (v2.render_s2_prompt(), v2.render_s4_prompt("S", {}, {})):
            assert "existing-id|content|null" in prompt

    def test_anti_routine_gate_carves_out_risk_claims(self):
        """op_03 guard: #2542 clause discipline stays inviolate — the risk/
        relevance carve-out is ADDITIVE (never suppresses a durable claim),
        and the operator rule block explicitly exempts risk claims from the
        ANTI-ROUTINE NOOP gate."""
        assert "NOT a routine aside under the ANTI-ROUTINE gate" in v2.OPERATOR_SEMANTICS_RULE
        # carve-out is a carve-out: nothing in the NOOP gate text regresses
        # the durable-substance strip guarantee (#2542)
        assert "NEVER strip" in v2.ANTI_ROUTINE_EXCLUSION
        assert "When in doubt" in v2.ANTI_ROUTINE_EXCLUSION

    # ── deterministic folds ─────────────────────────────────────────────

    NAND_EDUS = [  # noqa: RUF012
        {"index": 0, "role": "user",
         "text": "the flip must have raced the lease renewal when the region cut over"},
        {"index": 1, "role": "user",
         "text": "the flag did not cause the duplicates, it had been stable for two hours"},
    ]
    NAND_HYP = ("the flip must have raced the lease renewal when the "
                "region cut over")
    NAND_COUNTER = ("the flag did not cause the duplicates, it had been "
                    "stable for two hours")

    def _nand_embed(self, src: str, dst: str) -> dict:
        pts = [
            {"content": self.NAND_HYP, "pointKind": "statement",
             "quote": self.NAND_HYP},
            {"content": self.NAND_COUNTER, "pointKind": "statement",
             "quote": self.NAND_COUNTER},
        ]
        return {"entities": [], "events": [], "points": pts,
                "operators": [{"src": src, "dst": dst, "op_type": "NAND"}]}

    def _nand_ids(self, result) -> dict:
        return {p["content"]: p["id"] for p in result["payload"]["points"]}

    def test_nand_inverted_emission_is_canonicalized_newer_src(self):
        """op_02: a NAND whose src is the OLDER claim (asserted at an earlier
        turn than dst) contradicts the #909 extraction default — execute_embed
        swaps it so the newer counter-claim is src, with a counted warning.
        The corpus gold geometry: the t11 counter-claim must src the t5
        hypothesis it refutes."""
        embed = self._nand_embed(self.NAND_HYP, self.NAND_COUNTER)  # inverted
        r = v2.execute_embed(embed, {}, session_id="s1", edus=self.NAND_EDUS)
        ids = self._nand_ids(r)
        op = r["payload"]["operators"][0]
        assert op["op_type"] == "NAND"
        assert op["src"] == ids[self.NAND_COUNTER], "newer counter-claim must be src"
        assert op["dst"] == ids[self.NAND_HYP]
        assert op["direction"] == "unidirectional"
        assert any("NAND direction canonicalized" in w for w in r["warnings"])

    def test_nand_correct_direction_never_swapped(self):
        """op_02 control: an already-correct emission (newer counter-claim
        first) is left untouched — no warning, no swap."""
        embed = self._nand_embed(self.NAND_COUNTER, self.NAND_HYP)
        r = v2.execute_embed(embed, {}, session_id="s1", edus=self.NAND_EDUS)
        ids = self._nand_ids(r)
        op = r["payload"]["operators"][0]
        assert op["src"] == ids[self.NAND_COUNTER]
        assert op["dst"] == ids[self.NAND_HYP]
        assert not any("canonicalized" in w for w in r["warnings"])

    def test_nand_no_turn_ids_never_swapped(self):
        """op_02 never-guess: without resolved source turns (no edus — e.g.
        an endpoint is an existing-graph/event node or an unquoted point)
        the fold keeps the model's order; the prompt rule is the lever."""
        embed = self._nand_embed(self.NAND_HYP, self.NAND_COUNTER)
        r = v2.execute_embed(embed, {}, session_id="s1")  # no edus
        ids = self._nand_ids(r)
        op = r["payload"]["operators"][0]
        assert op["src"] == ids[self.NAND_HYP] and op["dst"] == ids[self.NAND_COUNTER]
        assert not any("canonicalized" in w for w in r["warnings"])

    def test_risk_point_minted_and_mitigates_folds_on_target_edge(self):
        """op_03: the recipe folds end-to-end — the risk claim stays its OWN
        payload point (never absorbed by the action point), and a MITIGATES
        with src = the action point content + a target_edge present in the
        SAME payload emits a payload operator with the resolved point ids,
        the intact IMPL target, and the graded strength."""
        obs = "the region clock drifted eleven seconds"
        risk = "clock skew between regions can make lease expiry unsafe"
        action = ("the skew-tolerant grace period is in place so a lagging "
                  "region's renewal cannot clobber a live lease")
        embed = {
            "entities": [], "events": [],
            "points": [
                {"content": obs, "pointKind": "statement"},
                {"content": risk, "pointKind": "statement"},
                {"content": action, "pointKind": "statement"},
            ],
            "operators": [
                {"src": obs, "dst": risk, "op_type": "IMPL"},
                {"src": action, "dst": risk, "op_type": "MITIGATES",
                 "target_edge": {"src": obs, "dst": risk, "op_type": "IMPL"},
                 "strength": 0.3},
            ],
        }
        r = v2.execute_embed(embed, {}, session_id="s1")
        contents = {p["content"] for p in r["payload"]["points"]}
        assert risk in contents and action in contents and obs in contents
        ids = {p["content"]: p["id"] for p in r["payload"]["points"]}
        types = [o["op_type"] for o in r["payload"]["operators"]]
        assert types == ["IMPL", "MITIGATES"]
        mit = r["payload"]["operators"][1]
        assert mit["src"] == ids[action] and mit["dst"] == ids[risk]
        assert mit["target"] == {"src": ids[obs], "dst": ids[risk],
                                 "op_type": "IMPL"}
        assert mit["strength"] == 0.3
        assert not any("MITIGATES target edge not emitted" in w for w in r["warnings"])

    def test_mitigates_without_target_edge_drops_loudly_not_fabricated(self):
        """op_03 honesty, narrowed by #2552: a MITIGATES that DECLARES no
        target edge at all is dropped with a warning — the fold never invents
        a target operator out of nothing. (A MITIGATES that declares a target
        edge whose endpoints are unminted is a different case: #2552 mints the
        endpoints and materializes the DECLARED edge — see
        test_mitigates_unminted_target_endpoints_minted_and_impl_materialized.
        The distinction is declaration: nothing declared is never invented.)
        """
        risk = "clock skew between regions can make lease expiry unsafe"
        action = ("the skew-tolerant grace period is in place so a lagging "
                  "region's renewal cannot clobber a live lease")
        embed = {
            "entities": [], "events": [],
            "points": [
                {"content": risk, "pointKind": "statement"},
                {"content": action, "pointKind": "statement"},
            ],
            "operators": [
                {"src": action, "dst": risk, "op_type": "MITIGATES",
                 "strength": 0.3},
            ],
        }
        r = v2.execute_embed(embed, {}, session_id="s1")
        assert r["payload"]["operators"] == []
        assert any("MITIGATES target edge not emitted" in w for w in r["warnings"])
        assert r["stats"]["operator_endpoints_minted"] == 0

    def test_decision_reversal_point_supersedes_folds_corrects_record(self):
        """op_04: the direct decision-reversal path — a NEW point whose
        ``supersedes`` names an EARLIER-session decision (surfaced by the S3
        search, cross-session by construction) folds a point-level pt_
        supersession record that the write path applies as a CORRECTS
        supersession (sdk.supersede). This is the channel the corpus's
        cross-session SUPERSEDE (wp07 → wp06) needs — previously only the
        content-revision UPDATE fold formed pt_ records."""
        old_content = ("ship the lease fix all-at-once behind a single "
                       "global kill flag")
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_d1", "content": old_content,
                              "kind": "statement"}]}
        embed = {
            "entities": [], "events": [],
            "points": [
                {"content": "roll out per-service flags instead of one "
                            "global kill flag",
                 "pointKind": "statement",
                 "supersedes": old_content,
                 "supersedes_kind": "explicit_reversal"},
            ],
            "operators": [],
        }
        r = v2.execute_embed(embed, search, session_id="s1")
        new_pid = r["payload"]["points"][0]["id"]
        assert new_pid.startswith("pt_")
        record = next((s for s in r["supersessions"]
                       if s["superseded"] == "pt_d1"), None)
        assert record is not None, r["supersessions"]
        assert record["supersedes_by"] == new_pid
        assert "reversal" in record["evidence"]
        # rides the payload's canonical supersessions channel (commit id)
        assert any(s == record for s in r["payload"]["supersessions"])

    def test_decision_reversal_unresolved_or_ambiguous_never_guesses(self):
        """op_04 never-guess: a ``supersedes`` ref that matches no S3 prior
        (or matches >1) is skipped with a warning — no fabricated record."""
        old_content = ("ship the lease fix all-at-once behind a single "
                       "global kill flag")
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_d1", "content": old_content,
                              "kind": "statement"}]}
        embed = {
            "entities": [], "events": [],
            "points": [
                {"content": "roll out per-service flags instead of one "
                            "global kill flag",
                 "pointKind": "statement",
                 "supersedes": "some decision that never existed"},
            ],
            "operators": [],
        }
        r = v2.execute_embed(embed, search, session_id="s1")
        new_pid = r["payload"]["points"][0]["id"]
        assert not any(s["supersedes_by"] == new_pid for s in r["supersessions"])
        assert any("matches no S3 prior" in w for w in r["warnings"])
        # ambiguous (two priors, same content) → skipped (never guess)
        search2 = {"entities": [], "events": [],
                   "points": [{"id": "pt_a", "content": old_content,
                               "kind": "statement"},
                              {"id": "pt_b", "content": old_content,
                               "kind": "statement"}]}
        embed["points"][0]["supersedes"] = old_content
        r2 = v2.execute_embed(embed, search2, session_id="s1")
        assert not any(s["supersedes_by"] == new_pid
                       for s in r2["supersessions"])
        assert any("ambiguous" in w for w in r2["warnings"])

    # ── #9906: a point-level ``supersedes`` ref must SURVIVE a fold ─────

    def test_noop_fold_carries_supersedes_ref_to_the_surviving_point(self):
        """#9906 (the measured drop): a point that folds as NOOP still asserts
        its reversal.

        Before the fix the NOOP branch ``continue``d past the ``supersede_ref``
        collection site, so the CORRECTS record was never built — and NOTHING
        was written to ``warnings`` either: this exact call returned
        ``stats.noops=1``, ``payload.points=[]``, ``supersessions=[]``,
        ``warnings=[]``. A consumer of "did this decision get superseded?"
        therefore could not tell "no reversal was asserted" from "a reversal
        was asserted and dropped" — and the #8503 receipt reported
        ``supersede_refusals == 0`` on a run that dropped a replace record.

        A restatement of a prior decision is the NORMAL case for a reversal
        (it duplicates the claim it replaces), so this was the normal case,
        not the corner. The fold already resolved the survivor id, so the ref
        is applied to the SURVIVOR: `supersedes_by` is the existing prior, not
        a new point, and no payload point is minted.
        """
        old_content = ("ship the lease fix all-at-once behind a single "
                       "global kill flag")
        # The ref names a DIFFERENT, earlier-session decision (the one this
        # restatement reverses) — not the duplicate it folds onto.
        reversed_decision = ("hold the lease fix until the platform team "
                             "signs off on the rollout")
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_dup", "content": old_content,
                              "kind": "statement"},
                             {"id": "pt_old_decision",
                              "content": reversed_decision,
                              "kind": "statement"}]}
        embed = {
            "entities": [], "events": [],
            "points": [
                # duplicates pt_dup verbatim -> NOOP
                {"content": old_content, "pointKind": "statement",
                 "supersedes": reversed_decision,
                 "supersedes_kind": "explicit_reversal"},
            ],
            "operators": [],
        }
        r = v2.execute_embed(embed, search, session_id="s1")
        # the fold still holds — no new point, one noop
        assert r["stats"]["noops"] == 1, r["stats"]
        assert r["payload"]["points"] == [], r["payload"]["points"]
        # …and the reversal is no longer dropped
        record = next((s for s in r["supersessions"]
                       if s["superseded"] == "pt_old_decision"), None)
        assert record is not None, r["supersessions"]
        assert record["supersedes_by"] == "pt_dup"
        assert "reversal" in record["evidence"]
        # it rides the canonical payload channel (the commit id covers it)
        assert any(s == record for s in r["payload"]["supersessions"])
        # the record SHAPE is unchanged (#9906: the shape is not the fix)
        assert set(record) == {"superseded", "supersedes_by", "evidence"}
        assert r["warnings"] == [], r["warnings"]

    def test_merge_fold_carries_supersedes_ref_to_the_surviving_point(self):
        """#9906 on the MERGE door (#5006 near-duplicate fusion).

        Same shape as the NOOP door and the same silent drop before the fix:
        the MERGE branch ``continue``d at the collection site too. The fusion's
        own premise is that the pair IS one claim, so the candidate's reversal
        assertion transfers to the survivor.
        """
        prior_content = ("ship the lease fix all-at-once behind a single "
                         "global kill flag")
        reversed_decision = ("hold the lease fix until the platform team "
                             "signs off on the rollout")
        # the prior carries FEWER entities than the candidate -> the #9424 fold
        # is refused and the flagged pair becomes a MERGE
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_dup", "content": prior_content,
                              "kind": "statement",
                              "about_entities": ["lease"]},
                             {"id": "pt_old_decision",
                              "content": reversed_decision,
                              "kind": "statement"}]}
        embed = {
            "entities": [], "events": [],
            "points": [{"content": prior_content, "pointKind": "statement",
                        "about_entities": ["lease", "flags", "canary"],
                        "supersedes": reversed_decision,
                        "supersedes_kind": "explicit_reversal"}],
            "operators": [],
        }
        r = v2.execute_embed(embed, search, session_id="s1",
                            merge_flagged=v2._merge_verdict_keys(prior_content))
        assert r["stats"]["merges"] == 1, r["stats"]
        assert r["payload"]["points"] == [], r["payload"]["points"]
        record = next((s for s in r["supersessions"]
                       if s["superseded"] == "pt_old_decision"), None)
        assert record is not None, r["supersessions"]
        assert record["supersedes_by"] == "pt_dup"
        assert r["warnings"] == [], r["warnings"]

    def test_same_session_duplicate_carries_supersedes_ref_to_the_survivor(self):
        """#9906 on the intra-batch door, and WHY it does not break F2.

        The third silent fold in the point loop is ``if n in point_ids:
        continue`` — a point whose normalized content appeared EARLIER in this
        same embed list. Before the fix its ref died there too.

        ⚠️ F2 bounds the CORRECTS *TARGET*, not the emitter: "the search index
        holds only points that existed BEFORE this capture, so a resolved
        target is an EARLIER-session claim by construction (same-session
        reversals are state/validity semantics, never a CORRECTS record)".
        Resolution still runs against ``search`` here, which this capture has
        not written to — so the target stays cross-session by construction and
        no same-session→same-session record can be minted at this door. The
        ``supersedes_by`` side being a same-session point is the ordinary shape
        of every record this channel emits (the new claim IS this session's).
        And the duplicate is the SAME claim as the survivor, so "this claim
        replaces that earlier decision" is equally true of it.
        """
        current = "roll out per-service flags before the deployment freeze"
        reversed_decision = ("hold the lease fix until the platform team "
                             "signs off on the rollout")
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_old_decision",
                              "content": reversed_decision,
                              "kind": "statement"}]}
        embed = {
            "entities": [], "events": [],
            "points": [
                {"content": current, "pointKind": "statement"},
                # same content, second occurrence -> intra-batch duplicate
                {"content": current, "pointKind": "statement",
                 "supersedes": reversed_decision,
                 "supersedes_kind": "explicit_reversal"},
            ],
            "operators": [],
        }
        r = v2.execute_embed(embed, search, session_id="s1")
        assert len(r["payload"]["points"]) == 1, r["payload"]["points"]
        survivor = r["payload"]["points"][0]["id"]
        record = next((s for s in r["supersessions"]
                       if s["superseded"] == "pt_old_decision"), None)
        assert record is not None, r["supersessions"]
        assert record["supersedes_by"] == survivor
        # F2 holds: the TARGET is the earlier-session prior, never the
        # same-session survivor
        assert record["superseded"] != record["supersedes_by"]
        assert r["warnings"] == [], r["warnings"]

    def test_folded_point_supersede_ref_that_cannot_resolve_still_warns(self):
        """#9906 gate: carrying the ref must never mean SILENCE.

        The two doors that cannot carry (a fold whose survivor has no graph id,
        and an empty-content drop) name the ref in ``warnings``, and a carried
        ref the resolver refuses keeps the resolver's own named refusal. No
        path in the point loop drops a ref without a line.
        """
        old_content = ("ship the lease fix all-at-once behind a single "
                       "global kill flag")
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_dup", "content": old_content,
                              "kind": "statement"}]}
        # 1) a carried ref that resolves to NOTHING is refused by name
        embed = {"entities": [], "events": [],
                 "points": [{"content": old_content,
                             "pointKind": "statement",
                             "supersedes": "a decision that never existed"}],
                 "operators": []}
        r = v2.execute_embed(embed, search, session_id="s1")
        assert r["stats"]["noops"] == 1, r["stats"]
        assert r["supersessions"] == [], r["supersessions"]
        assert any("matches no S3 prior" in w for w in r["warnings"]), \
            r["warnings"]
        # 2) the one "cannot carry" form — an empty-content point carrying a
        # ref — names the ref instead of losing it
        embed2 = {"entities": [], "events": [],
                  "points": [{"content": "", "pointKind": "statement",
                              "supersedes": old_content}],
                  "operators": []}
        r2 = v2.execute_embed(embed2, search, session_id="s1")
        assert r2["supersessions"] == [], r2["supersessions"]
        assert any("with no surviving point id" in w
                   for w in r2["warnings"]), r2["warnings"]

    def test_supersede_leg_tolerates_frame_edges_only(self):
        """#8503: the leg resolves a FRAME-edge drift and refuses a content one.

        Four review rounds shaped this rule, and the fourth is why the leg is
        no longer a containment test at all. A tolerant span folds a claim that
        dropped a trailing QUALIFIER ("…kill flag" over "…kill flag after the
        staging canary passes"), and a trailing truncation is exactly what this
        model does — the measured wp07 ref is one. So the leg keeps only the
        drift a string predicate can be trusted with: an EDGE made of frame
        words. The measured truncation is REFUSED, and that is the documented
        residual (§3.2b of the evidence doc) rather than a silent slot.
        """
        # 1) a frame-edge drift resolves: an article dropped at the head
        assert v2._resolve_point_supersede(
            "lease fix ships behind the canary flag at",
            {"points": [{"id": "pt_1", "kind": "statement",
                         "content": "The lease fix ships behind the canary "
                                    "flag"}]}, warnings=[]) is not None
        # 2) the MEASURED truncation does NOT resolve — the prior keeps a
        # content tail ("rather than a week of per-shard canary") the ref lost
        measured_prior = ("Ship the lease fix all-at-once behind a single "
                          "global kill flag rather than a week of per-shard "
                          "canary")
        assert v2._resolve_point_supersede(
            "We ship the lease fix all-at-once behind a single global kill flag",
            {"points": [{"id": "pt_2", "kind": "statement",
                         "content": measured_prior}]}, warnings=[]) is None
        # 3) two candidates refuse even when both match (never guess)
        twin = [{"id": "pt_a", "kind": "statement",
                 "content": "The lease fix ships behind the canary flag"},
                {"id": "pt_b", "kind": "statement",
                 "content": "The lease fix ships behind the canary flag"}]
        w: list[str] = []
        assert v2._resolve_point_supersede(
            "lease fix ships behind the canary flag at",
            {"points": twin}, warnings=w) is None
        assert any("ambiguous" in x for x in w), w
        # 4) a ref that is not the prior's copy fails open
        w = []
        assert v2._resolve_point_supersede(
            "we should ship per-service flags for the next rollout instead",
            {"points": [{"id": "pt_3", "kind": "statement",
                         "content": measured_prior}]}, warnings=w) is None
        assert any("matches no S3 prior" in x for x in w), w
        # 5) the floor: a short ref is not a copy of anything
        assert v2._resolve_point_supersede(
            "the lease decision",
            {"points": [{"id": "pt_3", "kind": "statement",
                         "content": measured_prior}]}, warnings=[]) is None

    def test_supersede_band_refuses_every_substitution(self):
        """#8503 code-review finding: the leg must not FOLD a substitution.

        The first cut of the recall band divided by the ref's token count
        alone, so ONE differing content token was free: an entity swap, a
        changed number, a flipped role order or a changed scope word all
        scored ≥0.85 and terminalized a live belief on the prior (no
        un-supersede API exists). Frame-edge-trimmed token EQUALITY is the
        shape that cannot cross them — a negator, a condition, a connective and
        a date are never trimmed, so they sit inside the compared core and are
        decided by equality rather than by a separate gate; each pair below is
        one that `distinguishing_difference` refuses to even FOLD.
        """
        def resolves(ref: str, prior: str) -> bool:
            return v2._resolve_point_supersede(
                ref, {"points": [{"id": "pt_x", "content": prior,
                                  "kind": "statement"}]}, warnings=[]) is not None

        # a substituted NAMED ENTITY (two teams, two real regressions)
        assert not resolves(
            "report the latency regression to the payments team on the "
            "incidents channel",
            "report the latency regression to the search team on the "
            "incidents channel")
        # a substituted NUMBER (30s vs 60s)
        assert not resolves(
            "raise the batch writer timeout to 30 seconds and keep the "
            "retry budget at 3",
            "raise the batch writer timeout to 60 seconds and keep the "
            "retry budget at 3")
        # a ROLE INVERSION (cause/effect swapped, same content multiset)
        assert not resolves(
            "the pgbouncer restart caused the connection storm on every replica",
            "the connection storm caused the pgbouncer restart on every replica")
        # OPPOSITE negation (a negator is a frame word → containment cannot
        # see it, so the polarity test must be SET equality, not presence)
        assert not resolves(
            "the cache is shared across the teams",
            "the cache is not shared across the teams")
        # a substituted SCOPE word in an otherwise identical sentence
        assert not resolves(
            "the retry budget must not exceed three attempts for the payments "
            "queue",
            "the retry budget must not stay below three attempts for the "
            "payments queue")
        # an exchanged CONNECTIVE (a frame word, invisible to containment):
        # "tuesday and wednesday" is not "tuesday or wednesday"
        assert not resolves(
            "We ship the lease fix on tuesday and wednesday behind the canary "
            "flag",
            "We ship the lease fix on tuesday or wednesday behind the canary "
            "flag")
        # a DELETED gating qualifier: containment still holds, so the
        # condition set must be compared — an ungated claim may not supersede
        # a gated decision
        assert not resolves(
            "we ship the lease fix behind a kill flag",
            "we ship the lease fix behind a kill flag once the canary passes "
            "in staging")
        # a DELETED condition where BOTH sides spell a hyphenated compound —
        # the sub-token split of "all-at-once" yields the marker "once", which
        # would make the comparison blind to the dropped clause (round 3)
        assert not resolves(
            "we ship the lease fix all-at-once behind a kill flag",
            "we ship the lease fix all-at-once behind a kill flag once the "
            "canary passes in staging")
        # a SUBJECT substitution (pronouns carry an entity in this module's
        # own model). One-sided presence is an ADDITION and stays allowed —
        # the measured ref prefixes "We" to a prior that states no subject.
        assert not resolves(
            "We ship the lease fix behind the canary flag",
            "They ship the lease fix behind the canary flag")
        # a substituted PREPOSITION — a frame word whose role is load-bearing
        # ("by 30 seconds" is not "to 30 seconds"). The span test keeps frame
        # words INSIDE the span, so an exchange breaks it (round 3).
        assert not resolves(
            "raise the batch writer timeout by 30 seconds and keep the retry "
            "budget at 3",
            "raise the batch writer timeout to 30 seconds and keep the retry "
            "budget at 3")
        # a SUBJECT substitution written with PUNCTUATION around the pronoun —
        # the pronoun set must be tokenised like everything else, or one quote
        # mark restores the axis (round 3)
        assert not resolves(
            '"they" ship the lease fix behind the canary flag',
            "we ship the lease fix behind the canary flag")
        # OPPOSITE POLARITY above the token floor: the floor must not be what
        # refuses it, or the polarity predicate is unpinned (round 3)
        assert not resolves(
            "we ship the lease fix behind the single global kill flag",
            "we do not ship the lease fix behind the single global kill flag")
        # and the FLOOR itself, isolated: a short ref whose core EQUALS the
        # prior's still refuses (nothing else in the leg would)
        assert not resolves(
            "retry budget at 3",
            "the retry budget at 3")
        # a pronoun ref substituting a NAMED SUBJECT in the prior — the
        # one-sided-pronoun allowance must not reach this (round 4)
        assert not resolves(
            "They can raise the batch writer timeout to 30 seconds",
            "The payments team can raise the batch writer timeout to 30 seconds")
        # a TRAILING QUALIFIER the ref dropped, spelled outside the condition
        # vocabulary — this is why the leg is no longer a containment test
        assert not resolves(
            "Ship the lease fix all-at-once behind a single global kill flag",
            "Ship the lease fix all-at-once behind a single global kill flag "
            "after the staging canary passes")
        assert not resolves(
            "Raise the batch writer timeout to 30 seconds",
            "Raise the batch writer timeout to 30 seconds for the payments "
            "queue")
        # a leading CONDITION is a frame word, so the edge trim must not
        # remove it — an ungated claim may not supersede a gated decision
        # (review round 5: without this case the condition predicate is
        # unpinned and its removal leaves the whole suite green)
        assert not resolves(
            "we ship the lease fix all-at-once behind a single global kill flag",
            "If we ship the lease fix all-at-once behind a single global kill "
            "flag")
        # a trailing DATE-SCOPE word is likewise not trimmable
        assert not resolves(
            "we ship the lease fix all-at-once behind a single global kill flag",
            "we ship the lease fix all-at-once behind a single global kill flag "
            "today")
        # and a TRAILING TEMPORAL ADVERB — `now` is in neither `_DATE_WORDS`
        # nor `_CLOCK_UNITS`, so without its own entry in `_TEMPORAL_SCOPE`
        # this pair folds (review round 5's isolating case)
        assert not resolves(
            "we ship the lease fix all-at-once behind a single global kill flag",
            "we ship the lease fix all-at-once behind a single global kill flag "
            "now")
        # THE CONTIGUITY DISCRIMINATOR (above the 5-token floor, every other
        # gate neutral): the ref DROPS the prior's middle span
        # ("rather than a week of per-shard canary" keeps only "rather than
        # canary"), so it is an ordered subsequence but not a contiguous one.
        # Contiguous-span refuses; the pre-tightening ordered test resolved.
        # This is the only case in this pin that the tightening itself
        # decides — the others are refused by the negation / condition /
        # connective / pronoun gates or by the token floor.
        assert not resolves(
            "ship the lease fix all-at-once behind a single global kill flag "
            "rather than canary",
            "Ship the lease fix all-at-once behind a single global kill flag "
            "rather than a week of per-shard canary")
        # a ref taken from TWO clauses of one prior likewise refuses (here the
        # 5-token floor and the negation-set gate also fire, so this case
        # corroborates contiguity rather than isolating it)
        assert not resolves(
            "we ship the alpha runbook",
            "we ship the alpha runbook and we do not ship the beta runbook")
        # and the positive control: a FRAME-EDGE drift still resolves (an
        # article dropped at the head and one added at the tail)
        assert resolves(
            "lease fix ships behind the canary flag at",
            "The lease fix ships behind the canary flag")

    def test_point_supersede_self_ref_skipped(self):
        """op_04 self guard: a ref resolving to the point ITSELF (same id)
        is skipped with a warning — a self-CORRECTS would poison the graph."""
        content = "roll out per-service flags instead of one global kill flag"
        # identical content in the search ⇒ the candidate is NOOP-folded and
        # never emitted; the self-guard fires when the resolved prior id ==
        # the emitted point id (defensive — content-addressing makes the
        # honest path a NOOP first)
        from tortoise.extractor_v2 import _content_id
        pid = _content_id("pt", content)
        search = {"entities": [], "events": [],
                  "points": [{"id": pid, "content": content,
                              "kind": "statement"}]}
        embed = {"entities": [], "events": [],
                 "points": [{"content": content, "pointKind": "statement",
                             "supersedes": content}],
                 "operators": []}
        r = v2.execute_embed(embed, search, session_id="s1")
        # NOOP fold — no payload point, no record, no CORRECTS
        assert r["payload"]["points"] == []
        assert all(s["superseded"] != s["supersedes_by"] for s in r["supersessions"])


# ── #4716: the mint obeys E7, and minted endpoints get a real turn ─────────
#
# Three defects, one seam: the operator-endpoint mint was a payload-local side
# door around the E7 4-way consolidation the ordinary point path ~100 lines
# above already implements (Defect A), and `turn_by_point` was built BEFORE the
# mint so a minted endpoint could never be direction-canonicalized (Defect C).
# These pins are hermetic — a hand-built S3 search index, no graph, no LLM.


class TestMintConsolidation4716:
    """Part 2 (mint-vs-E7) + Part 3 (mint turn) pins for #4716."""

    def test_mint_folds_exact_duplicate_endpoint(self):
        """Indicators: an endpoint whose content already exists in-graph
        creates NO second Point, and the operator wires to the canonical id.
        The pre-#4716 mint appended a payload point unconditionally, so the
        belief was duplicated and the operator wired to the copy (#4652's
        exact case)."""
        prior = "the ingest queue has no backpressure control"
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": prior, "dst": "a second fresh claim",
                                "op_type": "IMPL"}]}
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_prior_a", "content": prior,
                              "kind": "statement"}]}
        r = v2.execute_embed(embed, search, session_id="s1")
        contents = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert prior not in contents, "the in-graph prior must NOT be re-minted"
        assert "a second fresh claim" in contents
        op = r["payload"]["operators"][0]
        assert op["src"] == "pt_prior_a"
        assert op["dst"] == contents["a second fresh claim"]
        # exact fold is accounted on the result-level `noops` (the channel the
        # eval ingest reads; production writes no `duplicates` — see #4716).
        # The record carries the CANONICAL prior's content (#4716 re-review) so
        # the commit layer can resolve a MITIGATES reason for a folded ref.
        assert [n["point_id"] for n in r["noops"]] == ["pt_prior_a"]
        assert r["noops"][0]["reason"] == "identical"
        assert r["noops"][0]["content"] == prior
        assert any("operator endpoint folded (#4716 mint-vs-E7)" in w
                   for w in r["warnings"])
        # one mint (the other endpoint), not two
        assert r["stats"]["operator_endpoints_minted"] == 1

    def test_mint_folds_paraphrase_endpoint(self):
        """#4652: a PARAPHRASE endpoint is the case a commit-time content-hash
        lookup cannot see — the pre-fix mint committed a near-duplicate Point
        carrying its own confidence history. E7's paraphrase-NOOP band folds it
        instead (the two token sets are equal but the strings differ)."""
        prior = "backpressure control is missing from the ingest queue"
        para = "the ingest queue is missing backpressure control"
        assert v2._norm(prior) != v2._norm(para)
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": para, "dst": "an unrelated claim here",
                                "op_type": "IMPL"}]}
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_prior_b", "content": prior,
                              "kind": "statement"}]}
        r = v2.execute_embed(embed, search, session_id="s1")
        contents = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert para not in contents
        assert "an unrelated claim here" in contents
        assert r["payload"]["operators"][0]["src"] == "pt_prior_b"
        assert r["noops"] and r["noops"][0]["reason"] == "paraphrase"
        assert r["noops"][0]["point_id"] == "pt_prior_b"
        # the record names the PRIOR's content (not the paraphrased ref), so a
        # dampener on a folded src resolves to the canonical claim
        assert r["noops"][0]["content"] == prior

    def test_mint_entity_guard_reads_the_graph_index(self):
        """#4656 gap 1: the entity guard's set was built ONLY from
        `payload_entities`, so an Object already in the graph but not
        re-emitted this session was minted as a claim Point — a fabricated
        statement made out of a participant name, against the prompt's own
        OPERATOR REFERENCING hard rule. The guard now reads `idx["entities"]`
        too and is fail-closed: the operator drops with a warning."""
        entity_name = "cleaning-pass tier"
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": entity_name,
                                "dst": "a fresh claim", "op_type": "IMPL"}]}
        search = {"entities": [{"id": "obj_plan_1", "name": entity_name,
                                "kind": "core:plan"}],
                  "events": [], "points": []}
        r = v2.execute_embed(embed, search, session_id="s1")
        assert r["payload"]["operators"] == []
        assert not any(p["content"] == entity_name
                       for p in r["payload"]["points"])
        # the other endpoint was minted then pruned with the dropped operator
        assert r["payload"]["points"] == []
        assert r["stats"]["operator_endpoints_minted"] == 0
        assert any("NOT minted" in w and "ENTITY" in w for w in r["warnings"])
        assert any("did not resolve" in w for w in r["warnings"])

    def test_mint_update_decision_falls_through_to_add_with_a_warning(self):
        """An UPDATE cannot be expressed by a mint: it hardcodes
        ``reason="NEW"`` and emits no supersession record, so an E5 REVISES
        fold is not expressible (DELETE is never returned by
        ``classify_consolidation`` from content alone — D5). The mint must not
        silently pretend it folded — it ADDs and says which decision it saw."""
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": "the release happens at 7pm on friday",
                                "dst": "an unrelated claim here",
                                "op_type": "IMPL"}]}
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_prior_c",
                              "content": "the release happens at 6pm on friday",
                              "kind": "statement"}]}
        r = v2.execute_embed(embed, search, session_id="s1")
        contents = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert "the release happens at 7pm on friday" in contents
        assert r["noops"] == []
        assert any("minted as ADD (#4716 mint-vs-E7)" in w
                   and "UPDATE" in w for w in r["warnings"])

    def test_minted_endpoints_get_source_turns_and_nand_is_canonicalized(self):
        """Part 3 (#4656 gap 2): `turn_by_point` was built before the mint, so
        a NAND whose endpoints were minted could never be direction-
        canonicalized (#909). Now the mint anchors its endpoint ref text to a
        real turn, the map is built after the mint, and the inverted NAND is
        swapped with a counted warning."""
        older = "the cache is probably the source of the stale reads"
        newer = "the stale reads are not caused by the cache at all"
        edus = [
            {"index": 0, "role": "user", "text": f"I think {older}"},
            {"index": 1, "role": "user", "text": f"actually, {newer}"},
        ]
        # the model inverted the direction: the EARLIER claim is src
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": older, "dst": newer, "op_type": "NAND"}]}
        r = v2.execute_embed(embed, {"points": []}, session_id="s1", edus=edus)
        ids = {p["content"]: p["id"] for p in r["payload"]["points"]}
        assert set(ids) == {older, newer}
        for p in r["payload"]["points"]:
            assert p["source_turn_id"] in (0, 1)
            assert p["quote"]
        assert any("NAND direction canonicalized" in w for w in r["warnings"])
        op = r["payload"]["operators"][0]
        assert op["op_type"] == "NAND"
        assert op["src"] == ids[newer]      # the newer counter-claim attacks
        assert op["dst"] == ids[older]

    def test_minted_endpoint_without_a_transcript_anchor_stays_unquoted(self):
        """Nothing is fabricated: with no transcript anchor the minted Point
        keeps the pre-#4716 shape (empty quote, no source_turn_id) — the
        canonicalizer's silent None is correct exactly here."""
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": "a claim absent from the transcript",
                                "dst": "another claim absent from it too",
                                "op_type": "IMPL"}]}
        edus = [{"index": 0, "role": "user", "text": "unrelated words spoken"}]
        r = v2.execute_embed(embed, {"points": []}, session_id="s1", edus=edus)
        for p in r["payload"]["points"]:
            assert p["quote"] == ""
            assert "source_turn_id" not in p
        # the mint states its own case — the generic emitted-point E3 warning
        # text (which describes a different event) stays out of the payload
        assert any("has no transcript anchor" in w for w in r["warnings"])
        assert not any("has no resolvable source turn" in w
                       for w in r["warnings"])

    def test_minted_quote_is_kept_only_on_a_verbatim_anchor(self):
        """#4716 review P2 (three reviewers): `_resolve_source_turn`'s
        >=0.6 token-overlap band is not proof the ref text is IN the turn, and
        `quote` is trusted as a verbatim excerpt downstream
        (`retrieval._is_own_source` / `_same_fact`). The turn is still recorded
        — that is what the NAND canonicalizer needs — but the quote must stay
        empty rather than fabricating an excerpt."""
        turn = ("I believe the stale reads are probably caused by the cache "
                "layer")
        ref = "the cache is probably the source of the stale reads"
        # the overlap band fires (0.625 >= 0.6) with no verbatim containment
        assert v2._source_turn_overlap(turn, ref) >= 0.6
        assert ref.lower() not in turn.lower()
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": ref, "dst": "an unrelated claim",
                                "op_type": "IMPL"}]}
        edus = [{"index": 0, "role": "user", "text": turn}]
        r = v2.execute_embed(embed, {"points": []}, session_id="s1", edus=edus)
        minted = next(p for p in r["payload"]["points"]
                      if p["content"] == ref)
        assert minted["source_turn_id"] == 0
        assert minted["quote"] == "", (
            "a band anchor must NOT be stored as a verbatim quote")

    def test_minted_endpoint_referenced_by_no_surviving_operator_is_pruned(self):
        """#4716 acceptance carries #4654's orphan-Point criterion: when a
        payload point is re-keyed and its operator still drops, the endpoint
        must not be left committed as an unsupported assertion. The prune is
        the deliberate post-condition — assert it explicitly (no orphan)."""
        ref = "an endpoint whose operator will not survive"
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": ref, "dst": ref,
                                "op_type": "IMPL"}]}   # degenerate self-edge
        r = v2.execute_embed(embed, {"points": []}, session_id="s1")
        assert not any(p["content"] == ref for p in r["payload"]["points"]), (
            "a minted endpoint referenced by no surviving operator must be "
            "pruned, not committed as an orphan claim")
        # minted, then pruned — the counter is post-prune by design
        assert r["stats"]["operator_endpoints_minted"] == 0
        assert any("pruned (#2552 mint-before-wire)" in w
                   for w in r["warnings"])

    def test_prior_row_content_is_total_on_an_empty_prior_id(self):
        """The total-function contract (#4716 review cycle 4, a line that no
        test executed): `classify_consolidation` returns an EMPTY `prior_id`
        when the matched prior row carries no id, so an unguarded
        `_prior_row_content` would match the first id-less row and return
        ANOTHER point's content — a fabricated reason downstream. The guard is
        unreachable from production (`search_graph` drops id-less rows) but the
        contract must be total for direct `execute_embed` callers."""
        assert v2._prior_row_content([{"content": "AAA"}], "", "FB") == "FB"
        # an id-less first row must never be selected as the match
        priors = [{"content": "AAA"}, {"id": "", "content": "BBB"}]
        assert v2._prior_row_content(priors, "", "FB") == "FB"
        # and a real id still resolves, incl. an empty prior content → fallback
        assert v2._prior_row_content([{"id": "p1", "content": "CCC"}],
                                     "p1", "FB") == "CCC"
        assert v2._prior_row_content([{"id": "p1", "content": ""}],
                                     "p1", "FB") == "FB"

    def test_mint_fold_noop_record_carries_the_canonical_prior_content(self):
        """The `content` key on a fold record is what lets the commit layer
        resolve a MITIGATES reason when the operator's ref IS the folded
        prior's graph id — the extractor must therefore name the PRIOR's
        content, not the ref it was handed."""
        prior = "the ingest queue has no backpressure control"
        embed = {"entities": [], "events": [], "points": [],
                 "operators": [{"src": prior, "dst": "an unrelated claim here",
                                "op_type": "IMPL"}]}
        search = {"entities": [], "events": [],
                  "points": [{"id": "pt_prior_content_1", "content": prior,
                              "kind": "statement"}]}
        r = v2.execute_embed(embed, search, session_id="s1")
        assert r["noops"], "the fold must be recorded"
        assert r["noops"][0]["point_id"] == "pt_prior_content_1"
        assert r["noops"][0]["content"] == prior


# ── #8503: operator SELECTION — the rules that decide what a claim is and
# which operator KIND the mapper picks. The planted-operator corpus measured
# 5/14 (2026-10-24) with two named loss mechanisms; 5 of the 8 planted
# endpoints spoken on an ASSISTANT turn were never emitted as a Point while 18
# of the 20 user-turn endpoints were, and the one displaced-theory edge was
# wired IMPL instead of NAND. These pin the rules that produced those losses,
# so a future prompt edit cannot silently revert them.
class TestOperatorSelectionRules:
    def test_assistant_asserted_claims_are_licensed_not_excluded(self):
        """An assistant-asserted claim is a BELIEF, not chatter (#8503).

        The pre-#8503 rule ("an assistant suggestion/proposal is NOT a user
        fact — do not emit it as a statement point unless the user confirmed
        it") was scoped for USER-PERSONAL-STATE facts and read by the mapper
        as a blanket ban on assistant turns: measured 5 of 8 assistant-turn
        planted endpoints never emitted vs 2 of 20 user-turn ones. A Point
        carries NO speaker (E3: derived from the source turn at read time), so
        the blanket form deleted beliefs — including the hypothesis a later
        NAND attacks.
        """
        for tmpl in (v2.S2_TMPL, v2.S4_TMPL):
            # whitespace-flattened: the two templates wrap the same rule at
            # different columns, so a raw substring test would pin the WRAP
            # rather than the rule.
            flat = " ".join(tmpl.split())
            assert "USER VS ASSISTANT" in flat
            assert "the SPEAKER is not a filter on CLAIMS" in flat
            # the rule that produced the loss must be GONE, not just softened
            assert "do not emit it as a statement point unless the user" \
                " confirmed it" not in flat
            # and the exclusion is scoped to what asserts nothing
            assert "BARE OFFERS" in flat
            # an interrogative FRAME is not a disqualifier: the embedded claim
            # counts (measured: two planted endpoints live in such turns)
            assert "A QUESTION THAT ASSERTS A CLAIM" in flat
            assert "HYPOTHESIS UNDER INVESTIGATION" in flat
            # a user-personal-state fact still belongs to the user alone
            assert "USER-PERSONAL-STATE" in flat

    def test_displaced_theory_is_a_nand_attacker_never_an_impl(self):
        """A retrospective's finding REFUTES the theory it displaced (#8503).

        The measured `wp05_retro_writeup_op_01` NEGATE edge graded
        `edge_missing` because the mapper emitted IMPL from the root-cause
        claim to the theory it refuted. The shared S2/S4 rule block now names
        that kind error, so both mapping stages carry it.
        """
        shared = v2._s2s4_rules()
        assert "A THEORY THE CONVERSATION DISPLACES" in shared
        assert "never wire IMPL" in shared
        # the block reaches BOTH rendered prompts (one source, all stages)
        assert "A THEORY THE CONVERSATION DISPLACES" in v2.render_s2_prompt()
        assert "A THEORY THE CONVERSATION DISPLACES" in v2.render_s4_prompt(
            "a story", {"entities": [], "events": [], "points": []},
            {"entities": [], "events": [], "points": [], "operators": []})

    def test_operational_outcome_that_evidences_a_claim_is_durable(self):
        """A rollback that restored traffic is EVIDENCE, not mechanics (#8503).

        The two user-turn endpoints that were never emitted were both
        operational OUTCOMES (the rollback/traffic-normalized claim and the
        chaos-run result). The value filter's strip-don't-drop rule covered a
        decision carrying an issue id but not an outcome carrying a command
        and a clock time.
        """
        assert "An operational OUTCOME that EVIDENCES a claim" in v2.S2_TMPL
        assert "Keep the outcome AND its measured effect" in v2.S2_TMPL
        # the pre-existing strip-don't-drop rule it extends is untouched
        assert "STRIP, DON'T DROP" in v2.S2_TMPL

    def test_entity_supersede_is_not_the_reversal_channel(self):
        """An entity supersede writes NO operator edge — but it IS written (#8503).

        The measured cross-session `wp07_bluepeak_followup_op_04` SUPERSEDE
        graded `edge_missing` while the receipt's own warnings showed the
        mapper expressing the reversal as an entity lifecycle
        ("'per-service flags' supersedes='all-at-once rollout' does not resolve
        to an S3 search result", "lifecycle=superseded … is not expressible in
        the Layer-1 payload"). The CORRECTS edge is the point-level channel;
        the entity form writes an ObjectSuperseded fold instead — which is why
        the rule may not say the entity form "has no write-path form".

        Code review round 7 (PR #9873): the first wording said exactly that,
        and "an entity lifecycle alone records nothing", while the shipped
        write path accepts an entity's own `supersedes` (any lifecycle but
        `superseded`) into `payload["supersessions"]` → `apply_supersessions`
        → ObjectSuperseded + `_fold_object_superseded`. A prompt that denies a
        working channel invites the model to abandon the canonical entity
        shape for every reversal — a regression in the recall this PR repairs.
        """
        shared = v2._s2s4_rules()
        flat = " ".join(shared.split())
        assert "An ENTITY-level supersede is NOT this channel" in flat
        assert "POINT-LEVEL SUPERSEDE" in flat
        # the false blanket claim must be GONE, not softened
        assert "has no write-path form" not in flat
        assert "entity lifecycle alone records nothing" not in flat
        # and the true one stated: a separate, working channel, plus the
        # spelling that really is refused.
        assert "ObjectSuperseded" in flat
        assert "SEPARATE channel" in flat
        assert "REFUSED either way" in flat

    def test_entity_supersede_is_refused_only_for_lifecycle_superseded(self):
        """Two-sided: the refused spelling and the accepted one, pinned.

        The rule now says `lifecycle="superseded"` is refused either way. That
        is a claim about the write path, so it is pinned against the write
        path: the same entity with `created` resolves to a supersession record,
        and with `superseded` it does not (direction ambiguous / nothing to
        express). Without this the rule and the collector can drift apart in
        either direction.
        """
        search = {"entities": [{"id": "obj_old_flags",
                                "name": "global rollout flag",
                                "kind": "core:other"}],
                  "events": [], "points": []}
        accepted = v2.execute_embed(
            {"entities": [{"name": "per-service flags",
                            "kind": "core:other",
                            "lifecycle": "created",
                            "supersedes": "obj_old_flags"}],
             "events": [], "points": [], "operators": []},
            search, session_id="s1")
        assert accepted["supersessions"] == [{
            "superseded": "obj_old_flags",
            "supersedes_by": "per-service flags",
            "evidence": "entity lifecycle supersedes (conversation-driven)",
        }], accepted["supersessions"]
        refused = v2.execute_embed(
            {"entities": [{"name": "per-service flags",
                            "kind": "core:other",
                            "lifecycle": "superseded",
                            "supersedes": "obj_old_flags"}],
             "events": [], "points": [], "operators": []},
            search, session_id="s1")
        assert refused["supersessions"] == [], refused["supersessions"]
        assert any("is ambiguous (direction unclear)" in w
                   for w in refused["warnings"]), refused["warnings"]

    def test_one_mitigates_per_action_pair(self):
        """Two points expressing one action need two dampeners (#8503).

        Both measured MITIGATES misses had the right action in the graph as
        two points (the decision and its implementation) and the mapper wired
        the dampener to the other one. The rule now asks for one MITIGATES per
        pair rather than an arbitrary choice between them.
        """
        shared = v2._s2s4_rules()
        assert "ONE MITIGATES PER PAIR" in shared
        # the half that names WHY a sibling point is also a src
        assert "The SRC of a MITIGATES is ANY point" in shared


# ── #8503, the DELIVERABLE's own claims — the artifact's layer ─────────────
#
# A fresh-context review of PR #9873 found three defects, all in the
# documentation/attribution layer rather than the executable change, and all
# three are the SAME shape: a summary that states more than the measurement.
# They are pinned here because the evidence doc IS the deliverable of #8503 —
# the executable change ships 5/14, so the attribution is the product, and an
# attribution nobody pins re-stales the moment a section is edited.
#
# ⛔ TWO OF THE THREE PINS MOVED OUT OF THIS FILE (code-review round 9, P1).
# This module is registered `core` AND is a `slow_files` member, so slow files
# are subtracted from `tier1` — and a docs-only diff (the bundle README, the
# index row) takes `select()`'s docs-only early return, which runs tier1 ONLY.
# The bundle-registration pin and the verdict-banner pin therefore ran in NO
# leg on the exact diff class that breaks them. They are file scans, so they
# MOVED to `tests/test_evidence_8503_claims.py` (registered in BOTH `core` and
# `tier1`, because `docs/evidence/8503/` matches no CORE_ALSO entry) — and that
# file was itself deleted by `#14924` as a document-shape pin (a bundle README
# row and a banner sentence), so those two pins now run in NO leg. The gap this
# paragraph records is therefore OPEN again, deliberately: the bundle README is
# a document, and a stale row in it is fixed in the document.
#
# What stays HERE is (3): the `_resolve_point_supersede` docstring claimed an
# acceptance gate the shipped leg does not have (same negation + condition
# markers), which a maintainer would "restore" as a second predicate the same
# docstring calls dead code — a pin on `tortoise/extractor_v2.py`'s own source,
# correctly bound to a CODE diff (this file's lane), not to a doc one.
def _flat(text: str) -> str:
    return " ".join(text.split())


class TestEvidence8503Claims:
    def test_the_supersede_leg_documentation_matches_the_shipped_predicate(self):
        """No negation gate and no condition gate exist; the doc must say so.

        Both are LOAD-BEARING (``_EDGE_TRIMMABLE`` never removes them), so
        they sit inside the compared core and equality decides them. A
        docstring promising a separate predicate invites a maintainer to
        restore dead code — in the direction that FOLDS a negated claim, which
        terminalizes a live belief with no un-supersede API.
        """
        doc = _flat(v2._resolve_point_supersede.__doc__)
        assert "carry the same negation and condition markers" not in doc, (
            "the docstring claims a negation/condition gate the leg does not have")
        assert "no negation gate" in doc, (
            "the docstring must state the absence positively, not leave it to "
            "a reader's inference")
        # the code side of the same claim: no marker set is consulted by the
        # predicate, so a reader who restores one is restoring dead code.
        import inspect
        span_src = inspect.getsource(v2._span_contains)
        assert "_NEGATION_MARKERS" not in span_src and "_CONDITION_MARKERS" not in span_src
        assert "_EDGE_TRIMMABLE" in span_src, (
            "the leg's one predicate is the frame-edge trim — if that moves, "
            "this pin must be re-derived rather than silently kept")
        assert "containment is blind" not in _flat(v2._supersede_pronouns.__doc__)
        # the floor's own comment must describe the EQUALITY test, not a
        # containment test the leg no longer performs.
        module_src = Path(v2.__file__).read_text(encoding="utf-8")
        floor_comment = module_src[:module_src.index("SUPERSEDE_REF_MIN_TOKENS = 5")]
        tail = floor_comment[floor_comment.rindex("# #8503:"):]
        assert "Ordered containment is a" not in tail, (
            "the SUPERSEDE_REF_MIN_TOKENS comment still describes containment")
        assert "EQUALITY test" in tail, (
            "the comment must name the equality test the leg actually performs")
        # the tokenizer's own docstring is the OTHER half of the same rot: it
        # argued for a contiguous-span design the leg no longer has.
        tok_doc = _flat(v2._supersede_ref_tokens.__doc__)
        assert "contiguous-span" not in tok_doc, (
            "the tokenizer docstring still argues for a contiguous-span design")
        assert "SEQUENCE EQUALITY" in tok_doc, (
            "the tokenizer docstring must name the comparison that replaced it")


# ── #9733: compact selection closes over a selected pack's own references ──
#
# `_select_pack_kinds` narrows PACK KINDS by story trigger words, but the list is
# rendered under "EVERY kind you emit MUST come from this list" — so a pack whose
# RELATIONS name another namespace's kind offered a closed vocabulary its own
# declarations could not be spelled in (`packs/investment-portfolio-manager`:
# `marks`/`constrainedBy` endpoints are `venture:investment`, and three of the
# four `portfolio:` trigger words are not also `venture:` triggers — only the
# bare `portfolio` one is, and it is also a `pm:` trigger — so that one mention
# never demonstrated the defect). The closure is taken
# over the DECLARED REFERENCES (the brief's reserved `pack_refs` section), not
# over the manifests' `depends_on` list — see `_select_pack_kinds`' docstring
# and `test_the_namespace_closure_is_deliberately_not_taken`.

PORTFOLIO_STORY = "the board reviewed the investment mandate last week"


def _declared_pack_relations() -> list[tuple[str, str, str]]:
    """Every kind-to-kind relation the SHIPPED manifests declare, as
    ``(predicate, fromKind, toKind)`` — namespaced endpoints only.

    Read off the MANIFESTS, not off the brief's `pack_refs`: this is the
    declared-INTENT side, and the residual set below is a gap between what the
    packs declare and what the catalog brief can offer. `pack_refs` has already
    dropped the `core:`/bare values (both are always spelled), so it cannot
    answer "which declarations can no closure reach".

    `default_packs_dir()`, not a cwd-relative `Path("packs")`: the manifests
    must be the ones `build_master_list()` actually compiled, and that
    resolution honours `TORTOISE_PACKS_DIR` first and falls back to the repo
    root. A cwd-relative glob agrees with it only when pytest is run from the
    repo root.
    """
    import yaml

    from tortoise.pack_registry import default_packs_dir

    rels: list[tuple[str, str, str]] = []
    for path in sorted(default_packs_dir().glob("*/manifest.yaml")):
        raw = yaml.safe_load(path.read_text()) or {}
        for rel in ((raw.get("ontology") or {}).get("relations") or []):
            if not isinstance(rel, dict):
                continue
            a, b = rel.get("fromKind"), rel.get("toKind")
            # shape, not key: `fromKind`/`toKind` also carry entity types
            # (`packs/venture` declares `toKind: Subject`)
            if not (isinstance(a, str) and isinstance(b, str)):
                continue
            if ":" not in a or ":" not in b:
                continue
            if a.split(":")[0] == "core" or b.split(":")[0] == "core":
                continue
            rels.append((str(rel.get("predicate")), a, b))
    return rels


def test_compact_definitions_survive_selection_and_reference_closure(monkeypatch):
    """A short definition can be the only distinction between two kind labels."""
    master = v2.build_master_list()
    master["pack_kinds"]["venture:investment"] = "A stake in a company"
    cases = [
        (PORTFOLIO_STORY, "venture:investment"),
        ("deploy code", "dev:code"),
        ("product roadmap", "product-strategy:product"),
    ]
    for mode in ("compact", "verbose"):
        monkeypatch.setenv("TORTOISE_EXTRACTOR_PROMPT", mode)
        for story, kind in cases:
            rendered = v2._render_master(master, story, core_only=False)
            for key, definition in [(kind, master["pack_kinds"][kind]),
                                    ("core:WorkItem", master["objects"]["core:WorkItem"])]:
                assert any(key in row and definition in row for row in rendered.splitlines()), key


def test_compact_schema_budget_with_and_without_selection():
    import tiktoken

    encode = tiktoken.get_encoding("cl100k_base").encode
    master = v2.build_master_list()
    verbose = len(encode(v2._render_master_verbose(master)))
    full = v2._render_master_compact(master, "lunch was fine")
    narrow = v2._render_master_compact(master, "tranche")
    assert len(encode(narrow)) < 0.75 * verbose
    assert len(encode(full)) < verbose
    for kind, definition in master["pack_kinds"].items():
        assert any(kind in row and definition in row for row in full.splitlines()), kind


class TestCompactReferenceClosure:
    def test_a_referenced_kind_survives_selection(self):
        """The defect, asserted at the level it lives: the trigger words select
        `portfolio:*`, and the position kind its relations point at must come
        with them. Without the refs map the kind is dropped — which is the
        pre-#9733 head, so this assertion FAILS on the unfixed code."""
        m = v2.build_master_list()
        assert "venture:investment" in m["pack_kinds"]
        assert "venture:investment" in v2._select_pack_kinds(
            PORTFOLIO_STORY, m["pack_kinds"], m["pack_refs"])
        # The discrimination pin: the trigger words alone do not select it.
        assert "venture:investment" not in v2._select_pack_kinds(
            PORTFOLIO_STORY, m["pack_kinds"])
        assert "venture:investment" not in v2._select_pack_kinds(
            PORTFOLIO_STORY, m["pack_kinds"], {})

    def test_the_compact_render_carries_the_referenced_kind(self):
        """End-to-end: the kind reaches the rendered closed list, and the
        narrowing the mode exists for still holds (this is not the all-packs
        fallback)."""
        m = v2.build_master_list()
        rendered = v2._render_master_compact(m, PORTFOLIO_STORY)
        assert "- venture:investment" in rendered, rendered
        hit = v2._select_pack_kinds(
            PORTFOLIO_STORY, m["pack_kinds"], m["pack_refs"])
        assert set(hit) != set(m["pack_kinds"]), "all-packs fallback"
        assert "dev:issue" not in hit, list(hit)

    def test_every_declared_endpoint_of_a_selected_pack_is_closed(self):
        """The general guard over the REAL catalog: for every KIND that declares
        a namespaced relation partner, a story that selects it gets every one of
        its partners in the list. A new pack (or a new relation) needs no engine
        edit — only the partner must be a kind the brief carries.

        Keyed by kind (#9733) and NOT by declaring namespace: `pack_refs` has no
        namespace rows to iterate, and the old namespace-shaped loop also read
        `_PACK_TRIGGERS[f"{ns}:"][0]` directly was a `KeyError` for any
        ref-declaring namespace with no trigger row, a catalog state the engine
        explicitly supports and injects whole (extractor_v2.py `_PACK_TRIGGERS`
        read, ``triggers is None``). That guard would then have gone red for a
        non-defect on the next such pack, and the cheapest way to green it is to
        add an engine trigger row — exactly the per-pack engine edit this branch
        documents as a deliberate decision. A kind in a trigger-less namespace is
        selected whole, so it is exercised by asserting the partner arrives, not
        by synthesising a story for it.
        """
        m = v2.build_master_list()
        assert m["pack_refs"], "fixture: the catalog must declare endpoints"
        empty = v2._select_pack_kinds(
            "zzz no trigger word at all zzz", m["pack_kinds"])
        assert set(empty) == set(m["pack_kinds"]), "fixture: expected fallback"
        for kind, partners in m["pack_refs"].items():
            triggers = v2._PACK_TRIGGERS.get(f"{kind.split(':')[0]}:")
            if triggers is None:
                # trigger-less namespace: injected whole, closure is moot
                continue
            story = f"the {triggers[0]} was reviewed last week"
            hit = v2._select_pack_kinds(story, m["pack_kinds"], m["pack_refs"])
            if kind not in hit:
                # not every kind of a selected namespace carries its namespace's
                # trigger word; the closure is about selected kinds, so a kind
                # the story did not reach makes no claim here.
                continue
            for partner in partners:
                if partner in m["pack_kinds"]:
                    assert partner in hit, (kind, partner, story)

    def test_a_reference_from_an_unselected_pack_is_not_added(self):
        """Closure follows the SELECTION, not the catalog: a pack the story did
        not select contributes no endpoint, or every prompt would drift toward
        the all-packs set one reference at a time."""
        m = v2.build_master_list()
        hit = v2._select_pack_kinds(
            "deploy the hotfix and fix the CI test failure",
            m["pack_kinds"], m["pack_refs"])
        assert "dev:issue" in hit
        assert "venture:investment" not in hit, list(hit)

    def test_a_reference_to_an_uninstalled_kind_is_inert(self):
        """Fail-open: a graph-gated brief that does not install the dependency
        has no such kind to add, and must not raise (the same direction as
        every other branch in the selector)."""
        pack_kinds = {"portfolio:mandate": "m", "dev:issue": "i"}
        refs = {"portfolio:mandate": ["venture:investment"],
                "dev:issue": ["gone:kind", 7, None]}
        hit = v2._select_pack_kinds(
            "the investment mandate", pack_kinds, refs)
        assert hit == {"portfolio:mandate": "m"}, hit

    def test_a_malformed_row_cannot_make_the_render_raise(self):
        """The RENDER path never raises on a malformed master.

        `pack_refs` reaches `_select_pack_kinds` through `_build_master_from_brief`,
        which filters each ROW to a list/tuple but not its ELEMENTS — so a hand-built
        or JSON-round-tripped master can carry a nested list, which is unhashable
        and made `partner in pack_kinds` raise `TypeError: unhashable type: 'list'`
        from inside the render. Same contract as `_values_suffixes` ("the RENDER
        path must never raise on it") and as this module's own shape guards.
        """
        m = v2._build_master_from_brief(
            {"a:one": "d", "pack_refs": {"a:one": [["x"], 7, None, "b:two"]}})
        assert m["pack_refs"] == {"a:one": [["x"], 7, None, "b:two"]}, (
            "fixture: `_build_master_from_brief` keeps the row's elements as-is")
        rendered = v2._render_master_compact(m, "a story about a")
        assert "a:one" in rendered
        hit = v2._select_pack_kinds("a story about a", m["pack_kinds"],
                                    m["pack_refs"])
        assert hit == {"a:one": "d"}, hit

    def test_a_non_iterable_row_cannot_make_the_render_raise(self):
        """The same contract, for the ROW rather than its elements.

        `_build_master_from_brief` filters each row to a list/tuple, so this
        reaches only a HAND-BUILT or caller-supplied master — which is exactly
        the master the contract names (“a master built by hand (or from JSON) can
        carry a non-dict here, and the RENDER path must never raise on it”).
        `refs.get(k) or ()` guards only a FALSY row, so a truthy non-iterable
        raised `TypeError: 'int' object is not iterable` from the `for` itself,
        before the per-element `isinstance(partner, str)` test could run.
        """
        m = v2._build_master_from_brief({"a:one": "d"})
        m["pack_refs"] = {"a:one": 7}  # hand-built: a truthy non-iterable row
        rendered = v2._render_master_compact(m, "a story about a")
        assert "a:one" in rendered, (
            "the malformed row must not cost the selected kind its render")
        assert v2._select_pack_kinds("a story about a", m["pack_kinds"],
                                     m["pack_refs"]) == {"a:one": "d"}

    def test_the_refs_are_undirected_and_drop_core_and_bare(self):
        """The DIRECT contract of `_relation_endpoint_refs` — the only pin on it.

        Every catalog-level assertion above reaches this function only through
        `ontology.relations` of the SHIPPED manifests. Two consequences, both
        measured: (a) no shipped manifest uses
        `extraction.relationTemplates[].fromKind/toKind`, so deleting that
        collection site left the whole suite green; (b) the `core:` and bare-name
        exclusions were un-pinned entirely. This row is hermetic — its own
        manifest, no catalog — so each clause fails on its own mutation.
        """
        from tortoise.value_extractor import _relation_endpoint_refs

        raw = {
            "ontology": {"relations": [
                # a foreign pairing, named in ONE direction only
                {"fromKind": "a:one", "toKind": "b:two"},
                # …and BOTH are partners of each other once collected
                {"fromKind": "b:two", "toKind": "a:three"},
                # core is always rendered — never a ref
                {"fromKind": "a:one", "toKind": "core:plan"},
                # a bare value is a CORE PascalCase kind — the validator rejects
                # an unprefixed camelCase endpoint (`pack_registry`: "must be a
                # core PascalCase kind or 'namespace:kind'"), and core is
                # rendered on every path, so this is dropped as one
                {"fromKind": "a:one", "toKind": "Bare"},
            ]},
            "extraction": {"relationTemplates": [
                {"fromKind": "a:one", "toKind": "c:three"},
            ]},
        }
        assert _relation_endpoint_refs(raw) == {
            "a:one": ["b:two", "c:three"],
            "b:two": ["a:one", "a:three"],
            "a:three": ["b:two"],
            "c:three": ["a:one"],
        }, _relation_endpoint_refs(raw)
        # shape-intolerant, not shape-crashing
        for junk in (None, [], "x", 7, {"ontology": "nope"},
                     {"ontology": {"relations": [None, 7, {"fromKind": 3}]}}):
            assert _relation_endpoint_refs(junk) == {}, junk

    def test_a_bare_template_endpoint_resolves_against_the_declaring_pack(self):
        """The SECOND declaration site resolves bare endpoints; the first does not.

        `pack_registry` treats the two sites differently and this function has to
        follow it. `ontology.relations` accepts only a known core PascalCase kind
        or `namespace:kind` — a bare camelCase there is REJECTED, so a bare value
        is core. `extraction.relationTemplates` is resolved by
        `_resolve_kind_ref`, whose first rule is `ref in pack_kinds`, i.e. a bare
        value is THIS pack's own kind spelled short.

        Two defects this row exists for, both of them #9733's own class surviving
        on that second site: (a) a bare endpoint is a real partner, not core, so
        dropping it leaves the pairing half-offered; (b) `_pair` used to return
        early on the bare side and discard the NAMESPACED partner too, so
        `{fromKind: valuationMark, toKind: venture:investment}` contributed
        nothing at all — the very defect the fix removes, unclosed.

        Non-vacuous by construction: the pre-fix signature takes no `namespace`
        (``TypeError``), and neither the bare resolution nor the surviving
        namespaced partner exists without it.
        """
        from tortoise.value_extractor import _relation_endpoint_refs

        raw = {"extraction": {"relationTemplates": [
            # a SAME-namespace endpoint spelled short, with a foreign partner:
            # both sides must survive, in both directions
            {"fromKind": "valuationMark", "toKind": "venture:investment"},
            # a bare core kind is rendered on every path — no partner to close
            {"fromKind": "Project", "toKind": "venture:investment"},
        ]}}
        assert _relation_endpoint_refs(raw, "portfolio") == {
            "portfolio:valuationMark": ["venture:investment"],
            "venture:investment": ["portfolio:valuationMark"],
        }, _relation_endpoint_refs(raw, "portfolio")
        # …and the SAME rows under `ontology.relations` still drop the bare side
        # (the validator rejects that spelling there), while keeping nothing of
        # its partner: a core-kind pairing needs no closure.
        onto = {"ontology": {"relations": [
            {"fromKind": "valuationMark", "toKind": "venture:investment"},
        ]}}
        assert _relation_endpoint_refs(onto, "portfolio") == {}, \
            _relation_endpoint_refs(onto, "portfolio")
        # With no namespace known the bare side is dropped, never guessed.
        assert _relation_endpoint_refs(raw) == {}, _relation_endpoint_refs(raw)

    def test_a_bare_relation_pair_adds_nothing_to_the_shipped_catalog(self):
        """`pack_refs` for the REAL catalog is unchanged by the bare resolution.

        No shipped manifest declares `extraction.relationTemplates` (only
        `packs/_template` shows it, commented out), so the new namespace-aware
        branch must be inert on every shipped pack: the derived map over `packs/`
        is byte-identical whether each pack passes its namespace or not. That is
        what makes the `zero half-offered relations` measurement independent of
        this change.
        """
        import yaml as _yaml

        from tortoise.pack_registry import default_packs_dir
        from tortoise.value_extractor import _relation_endpoint_refs

        packs = default_packs_dir()
        for manifest in sorted(packs.glob("*/manifest.yaml")):
            raw = _yaml.safe_load(manifest.read_text()) or {}
            ns = raw.get("namespace") or manifest.parent.name
            assert _relation_endpoint_refs(raw, str(ns)) == \
                _relation_endpoint_refs(raw), manifest

    def test_the_closure_iterates_to_a_fixpoint(self):
        """A kind the closure ADDS brings the partners of its own declarations.

        This is the P1 a fresh-context reviewer left open on the first cut of
        this fix, which keyed `pack_refs` by declaring NAMESPACE and kept only
        foreign refs ("a same-namespace partner is already selected with it").
        That premise is false the moment a namespace is selected PARTIALLY —
        which is exactly what co-selecting one foreign kind produces. Measured
        on the real catalog at that head: a `dev` story gained
        `product-strategy:feature` and nothing else of `product-strategy`, so
        five of that namespace's own declared edges became half-offered and the
        metric the fix exists for went 2 → 6 (WORSE for `dev`).
        """
        m = v2.build_master_list()
        hit = v2._select_pack_kinds(
            "deploy the hotfix and fix the CI test failure",
            m["pack_kinds"], m["pack_refs"])
        # the foreign kind the first hop adds…
        assert "product-strategy:feature" in hit
        # …and, transitively, every partner of ITS declared edges.
        for partner in m["pack_refs"]["product-strategy:feature"]:
            assert partner in hit, (partner, sorted(hit))
        # narrowing is still not the all-packs fallback
        assert set(hit) != set(m["pack_kinds"])

    def test_no_relation_is_left_half_offered(self):
        """The METRIC the whole fix exists for, over the real catalog.

        A relation is half-offered when exactly one of its two namespaced
        endpoints is in the narrowed list — the "closed vocabulary its own
        declarations cannot be spelled in" state, which is the defect #9733
        names. Two-sided: the trigger words ALONE leave relations half-offered
        (so the assertion is not vacuous), and the closure leaves NONE — for
        every shipped namespace that is story-selected.

        ⛔ The count is over pairs where BOTH endpoints are in `pack_kinds`, and
        that is not a convenience, it is the reachable universe: a kind declared
        in `objectKinds`/`documentKinds` with no `kindDef` never reaches the
        catalog brief (the narrow-prompt asymmetry recorded in
        `docs/EXPANSION_PACKS.md`), so no selector — this closure or any other —
        can offer it. "ZERO" here therefore means zero AMONG THE ENDPOINTS THE
        BRIEF CARRIES; the declared-but-brief-less residuals are enumerated in
        `test_declared_endpoints_absent_from_the_brief_are_known` so the
        qualification cannot silently grow. Without that pairing, "zero" reads
        as a claim about all declared relations, which would be false (measured:
        `dev:software` is a declared endpoint with no `kindDef`, so a relation
        naming it — `dev:bug → dev:software` — is half-offered on any story that
        selects the dev namespace). The
        third pair this docstring used to name, `agent-ops:rule →
        agent-ops:rationale`, LEFT the population in #14936 when `rule` became a
        core kind — the pair is `core:rule → agent-ops:rationale`, and the helper
        drops any relation with a `core:` endpoint, so it can never be the missing
        half. Stated here because the sibling docstring 150 lines down already says
        so: one file must not hold two answers for one measurement).

        Reads the pairings off the BRIEF (`pack_refs`), not off a second YAML
        parse, so it cannot drift from what the selector actually consumes.
        """
        m = v2.build_master_list()
        pack_kinds, refs = m["pack_kinds"], m["pack_refs"]
        # every declared pairing, both directions, restricted to kinds offered
        # by the brief (a brief-gated graph simply has fewer)
        pairs = set()
        for kind, partners in refs.items():
            if kind not in pack_kinds:
                continue
            for partner in partners:
                if partner in pack_kinds:
                    pairs.add((kind, partner))
        assert pairs, "fixture: the catalog must declare namespaced pairings"

        def half_offered(sel):
            return sum(1 for a, b in pairs if (a in sel) != (b in sel))

        # `must_discriminate` is True for every namespace this test exercises
        # (dev, portfolio, product-strategy, marketing): each declares at least
        # one FOREIGN pairing, so the trigger-words-alone selection leaves
        # those relations half-offered and the pre-fix list is visibly broken.
        # (#16667 added the `marketing` ↔ `product-strategy` bridges —
        # campaign→product/feature/valueProposition,
        # audience↔customerSegment, keyword→product/customerSegment — so
        # `marketing` moved from the intra-namespace-only column to the
        # discriminating one.) `pm` is the namespace that still declares only
        # intra-namespace pairings (pm↔pm, plus `core:`), so it is what the
        # `False` branch below is for — but `pm` is not among the stories
        # exercised here, so that branch is currently UNEXERCISED. A namespace
        # that selects on its own trigger words selects its every kind, so no
        # relation can be half-offered and the pre-fix side is trivially zero.
        stories = {
            "deploy the hotfix and fix the CI test failure": ("dev", True),
            "the board reviewed the investment mandate last week":
                ("portfolio", True),
            "our product feature addresses a customer segment":
                ("product-strategy", True),
            "the campaign ran on a new channel for the audience":
                ("marketing", True),
        }
        regressed = {}
        for story, (ns, must_discriminate) in stories.items():
            pre = v2._select_pack_kinds(story, pack_kinds)
            if must_discriminate:
                assert half_offered(pre) > 0, (
                    f"{ns}: the trigger words alone leave NO half-offered "
                    f"relation — this story stopped discriminating, so the "
                    f"assertion below is vacuous for it")
            else:
                assert half_offered(pre) == 0, (
                    f"{ns} was recorded as intra-namespace-only; it now has a "
                    f"foreign pairing and must discriminate: "
                    f"{sorted((a, b) for a, b in pairs if (a in pre) != (b in pre))}")
            post = v2._select_pack_kinds(story, pack_kinds, refs)
            if half_offered(post):
                regressed[ns] = sorted(
                    (a, b) for a, b in pairs if (a in post) != (b in post))
            # …and it is still the NARROWING, not the all-packs fallback.
            assert set(post) != set(pack_kinds), (ns, "all-packs fallback")
        assert not regressed, (
            "the closure left a declared relation unspellable: "
            f"{regressed}")

    def test_declared_endpoints_absent_from_the_brief_are_known(self):
        """The RESIDUAL SET behind "zero half-offered relations", enumerated.

        `_relation_endpoint_refs` collects every namespaced endpoint a manifest
        declares, but `compile_value_brief`'s CATALOG loop iterates only
        `kindDefs` — so a kind declared in `objectKinds`/`documentKinds` with no
        `kindDef` is absent from `pack_kinds`, and a relation pointing at one is
        half-offered in the rendered prompt no matter what the selector does.
        (The TENANT loop synthesizes those kinds; the catalog loop does not — the
        narrow-prompt asymmetry `docs/EXPANSION_PACKS.md` already records.)

        That is pre-existing and out of #9733's scope, but it means the "zero"
        in `_select_pack_kinds`' docstring and in the docs holds only for
        endpoints the brief carries. This row is what keeps that qualifier
        honest: the residual set is pinned, so a new one reds HERE instead of
        quietly widening the gap under a claim of zero. If a future change
        closes the asymmetry (synthesize kindDefs-less declared kinds in the
        catalog loop, as the tenant loop does), this row is the place to update.

        #14936 SHRANK this set: `rule` became a CORE kind, so the agent-ops
        relation is now `core:rule → agent-ops:rationale` and this helper
        excludes any relation with a `core:` endpoint (a core kind is always
        spelled in the brief, so it cannot be the missing half). The
        asymmetry itself is unchanged — `agent-ops:rationale` is still a
        declared `pointKind` with no `kindDef` — see the docs note.

        #16667/#16716 MOVED this set (same size, one swapped): `marketing:keyword`
        gained `behavior.altitude: spine`, and a concept carrying any
        `VALID_KINDDEF_KEYS` behavior key becomes a `kindDef` (so it LEFT the
        residual — it is now offered by the brief, with an empty description);
        `dev:software` (a scopeNote-only specialization since #16187, the same
        deliberate shape as `dev:api`/`dev:database`) now appears as an endpoint
        of the #16667/#16716 `packs/dev` Bridge-4 relations, so
        `_declared_pack_relations()` names it and it ENTERS the residual as
        declared-but-brief-less. The asymmetry itself is unchanged.
        """
        m = v2.build_master_list()
        pack_kinds = m["pack_kinds"]
        residual = {e for _, a, b in _declared_pack_relations()
                    for e in (a, b) if e not in pack_kinds}
        assert residual == {
            "dev:api", "dev:database", "dev:software",
        }, (
            "the declared-but-brief-less endpoint set moved. If it GREW, the "
            "\"zero half-offered relations\" claim (extractor_v2 docstring, "
            "docs/EXPANSION_PACKS.md) is now wrong by more than it says and the "
            "docs must be updated with it; if it SHRANK, that is an improvement "
            "worth saying out loud. Either way, do not just re-pin this set \u2014 "
            f"update the claim. got: {sorted(residual)}")

    def test_nothing_matched_still_returns_everything(self):
        """The all-packs fallback returns before the closure runs — it is
        already the whole vocabulary, and a refs map must not narrow it."""
        m = v2.build_master_list()
        hit = v2._select_pack_kinds(
            "zzz no trigger word at all zzz", m["pack_kinds"], m["pack_refs"])
        assert hit == m["pack_kinds"]

    def test_a_matched_namespace_with_no_pack_kinds_does_not_widen_to_the_catalog(
            self):
        """#14936: "nothing matched" is a statement about NAMESPACES.

        `agent-ops` contributed the ONLY kind that its trigger words could
        select (`rule`), and the promotion moved that kind to core — so the pack
        now contributes no `pack_kinds` row at all. The fallback used to test the
        SELECTION set, so those stories rendered the whole catalog: measured
        `policy` / `standing rule` / `protocol` / `destructive action` went from
        1 kind to all 46, on exactly the corpus the promotion exists for.

        A matched-but-core-only namespace must therefore leave the selection empty
        rather than inverting the mode: the core kinds (including `core:rule`) are
        still rendered by the core section, so nothing the model needs is lost.
        """
        m = v2.build_master_list()
        assert "agent-ops" not in {k.split(":")[0] for k in m["pack_kinds"]}
        story = "the standing rule on destructive action is a policy"
        hit = v2._select_pack_kinds(story, m["pack_kinds"], m["pack_refs"])
        assert hit == {}, hit
        rendered = v2._render_master_compact(m, story)
        assert "core:rule" in rendered, (
            "the promoted kind must still be offered — the PACK KINDS section is "
            "where it left, never the core section")

    def test_a_gated_brief_keeps_its_own_kinds_when_the_story_matches_another(
            self):
        """#14936 review, P2 — the counterpart of the pin above.

        On a GRAPH-GATED brief (#2714 approval set / #2031 tenant master) the
        brief carries only the graph's installed namespaces. The `agent-ops` fix
        above judged "nothing matched" against the WHOLE ENGINE trigger table, so
        a `dev:` story against a `product-strategy`+`pm` brief matched a `dev:`
        trigger the brief cannot offer, passed that test, and returned an EMPTY
        selection — where main returned the brief's own kinds. Measured on main
        `19`, on the unfixed head `0`. The conservative fallback exists exactly
        so no needed kind is dropped, so an empty answer here is the defect.

        Both halves are asserted, because the fix must not resurrect the
        `agent-ops` inversion: a matched namespace that IS installed and offers
        no pack kinds still renders nothing in this section (the core section
        carries it), while a matched namespace the brief does NOT carry falls
        back to the brief's own kinds.
        """
        m = v2.build_master_list()
        gated_ns = {"product-strategy", "pm"}
        gated = {k: v for k, v in m["pack_kinds"].items()
                 if k.split(":")[0] in gated_ns}
        refs = {k: v for k, v in (m.get("pack_refs") or {}).items()
                if k.split(":")[0] in gated_ns}
        assert gated  # the premise: a non-empty gated brief
        installed = frozenset(f"{ns}:" for ns in gated_ns)

        dev_story = "deploy the hotfix and fix the CI test failure"
        assert set(v2._select_pack_kinds(dev_story, gated, refs, installed)) \
            == set(gated), (
            "a story matching a namespace the brief does not carry must fall "
            "back to the brief's OWN kinds, never to nothing")

        rendered = v2._render_master_compact(
            dict(m, pack_kinds=gated, pack_refs=refs,
                 _installed_namespaces=installed), dev_story)
        assert "product-strategy:product" in rendered

        policy_story = "the standing rule on destructive action is a policy"
        assert v2._select_pack_kinds(
            policy_story, gated, refs, installed | {"agent-ops:"}) == {}, (
            "agent-ops IS installed here and offers no pack kind — the core "
            "section carries it, so this section stays empty rather than "
            "widening to the catalog")

    def test_the_namespace_closure_is_deliberately_not_taken(self):
        """RECORDED DECISION (#9733): the closure is over REFERENCES, not over
        `depends_on` NAMESPACES.

        The filing asked for the dependency route and assumed "only `portfolio`
        declares `depends_on` today". Measured at this head that premise is
        stale — `dev: [product-strategy, pm]`, `marketing: [product-strategy]`,
        `finance: [product-strategy]`, `gtm: [product-strategy, finance]`,
        `pm: [product-strategy]` and `portfolio: [venture]` all declare one.
        Transitive namespace closure would collapse the narrowing compact mode
        exists for, so the closure follows declared reference edges instead.

        Pinned so a later "generalise it" change is visible rather than silent:
        a reference edge pulls the partner kinds it names — after #16667
        `marketing:` is reachable through `marketing:campaign`/
        `marketing:content` → `product-strategy:feature` (the reference map is
        UNDIRECTED), and after #17016 `pm:` is reachable through the
        `dev:partOfSprint` bridge (`pm:sprint → dev:issue`). `venture:`/
        `portfolio:` stay out because NO selected pack's endpoint references
        them, which is the narrowing this test pins. If either side starts
        failing, the decision moved — update it here and in
        `_select_pack_kinds`' docstring rather than deleting the test.
        """
        m = v2.build_master_list()
        # The marketing:talkingPoint point kind is part of the installed master
        # vocabulary even though this dev story's reference closure does not
        # surface it.
        assert "marketing:talkingPoint" in m["pack_kinds"], sorted(m["pack_kinds"])
        hit = v2._select_pack_kinds(
            "deploy the hotfix and fix the CI test failure",
            m["pack_kinds"], m["pack_refs"])
        assert "dev:issue" in hit
        # #17016: `dev:partOfSprint` (pm:sprint → dev:issue) is a declared
        # reference edge, so the closure pulls the pm kinds it names.
        assert {k for k in hit if k.startswith("pm:")} == {
            "pm:card", "pm:sprint"}, list(hit)
        assert not [k for k in hit if k.startswith(("venture:", "portfolio:"))], list(hit)
        # #16667: the reference closure now REACHES `marketing` — the
        # `marketing:campaign`/`marketing:content` → `product-strategy:feature`
        # bridges are declared edges (the reference map is UNDIRECTED), so a
        # dev story that reaches `product-strategy:feature` transitively pulls
        # every `marketing:` kind.
        # The namespace closure over `depends_on` is STILL not taken: `dev`
        # declares `depends_on: [product-strategy, pm]` and `pm:` is absent
        # (no reference edge reaches it), which is the decision this test pins.
        assert {k for k in hit if k.startswith("marketing:")} == {
            "marketing:audience", "marketing:campaign", "marketing:channel",
            "marketing:competitorContent", "marketing:content",
            "marketing:keyword",
        }, list(hit)
