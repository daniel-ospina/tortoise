"""#14033 — a state question that misses the cue set must not become a search.

The defect: `tortoise/state_intent.py` recognises a state question by a small set
of ANCHORED shapes, and anything it does not recognise falls through to the
ordinary relevance read. For a question that is plainly *about state* but is not
in one of the recognised shapes, that fallthrough is not a miss — it is a
confident answer to a different question. Measured against `origin/main`
``e6b3cf2908ba``:

    has anything we relied on been withdrawn     -> ended        (routes)
    what ended                                   -> ended        (routes)
    what has ended recently                      -> ORDINARY SEARCH
    is the onboarding flow retired?              -> ORDINARY SEARCH
    list what we retired                         -> ORDINARY SEARCH

and nothing in the reply says the state route was never engaged, so an empty
result is indistinguishable from an honest "nothing has ended".

WHAT IS PINNED HERE, and it is the two directions at once — widening a cue set is
only safe if it costs no precision:

* **the two phrasings #14033 names that can move WITHOUT a surface re-cut reach
  the ended population** — `is the onboarding flow retired?` and
  `list what we retired` — each through a NAMED shape, so the row says which
  words selected the population;
* **`what has ended recently` deliberately still does NOT route**, and this file
  pins that too: the `tortoise_search` HANDLER DOCSTRING
  (`tortoise/mcp_server.py` — not the served `ToolDefinition.description`, which
  carries no state-routing sentence) names that exact string as a RELEVANCE
  read, so routing it here would leave that documented contract wrong about a
  phrasing it names — #14033's own acceptance item #3. The adverb is harmless
  to the POPULATION (the ended read is ordered by `endedAt` newest-first, so
  nothing a caller said is narrowed away), so this is deferred rather than
  refused: it moves together with the docstring, which is a frozen baseline cell
  and an owner-gated surface edit (#4282);
* **the four content questions #14033 names must NOT route** — a policy question,
  an attributive participle, and a constrained question are all content lookups,
  and a detector that hijacks them answers a different question than the one
  asked (`have any customers cancelled this month`, `which features are
  deprecated in v3`, `do we archive customer emails`, `which claims were
  retracted by legal`), which is the defect class #13558's precision rounds
  removed;
* **the attributive class stays refused** — `which of our withdrawn claims
  affected pricing` is #14033's own example of a question the default currency
  filter hides the answer to, and it is still NOT routed here on purpose: the
  participle MODIFIES `claims`, which is the same slot as the pinned
  `which archived report has the Q3 numbers`. Routing a modifier is how the
  round-2/4/5 hijacks came back; the caller's way to the population is the
  unqualified form — ⛔ NOT ``ended_scope=True``, which no public door forwards
  (`search_knowledge` refuses a bound filter it cannot apply on `hybrid`, and on
  `full_text` reinterprets it as a property filter that matches nothing, so it
  answers ZERO ROWS);
* **a constraint is still not dropped in silence** — `what has ended in Q3`,
  `what was retired this quarter` and `list what we retired last quarter` keep
  the relevance read, because `in Q3` / `this quarter` are narrowings the
  population read cannot honour. The same tail anchor refuses the adverb, but
  the two are pinned in SEPARATE tests because they refuse for different
  reasons and will move at different times: a window is refused on the merits,
  the adverb is deferred on the contract.

The population itself is not re-tested here: `tests/test_13557_13558_reachable_reads.py`
owns the set semantics (live graph). This file is the ROUTING table, offline and
deterministic, so it runs anywhere **with `TORTOISE_TEST_CARVE_OUT=1`**. ⛔ It is
NOT in the `carve_out:` list — `config/ci-surfaces.yml` registers it as its own
`core` surface row (it must be, so that a diff to `tortoise/state_intent.py`
SELECTS it) — the flag is simply what lets an embedded-only run skip the
suite-wide DB gate. Without the flag a bare `pytest <this file>` fails that gate
with errors arriving one PER COLLECTED TEST — the count is the population size,
not a constant, and it is not a regression (epic #1647 P4).
"""
from __future__ import annotations

import contextlib
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


#: #14033's phrasings that now reach the ended population, and the shape each
#: must reach it through. The shape name is part of the pin: it is what the reply
#: would cite as "which words selected the population".
#: ⛔ Only TWO of the issue's three: `what has ended recently` is pinned as still
#: refused, in `test_the_adverb_tail_stays_out_until_the_docstring_moves_with_it`.
NOW_ROUTING = [
    # a yes/no question about ONE record — "is X retired" is a state question
    # whose predicate IS the ending, and the population answers it WITH the
    # record's own status word (``ended.py`` serves how each record ended).
    ("is the onboarding flow retired?", "is_predicate"),
    ("is our pricing decision withdrawn", "is_predicate"),
    ("is the Q3 target abandoned?", "is_predicate"),
    # …and the same question in another tense / number, and with an ordinary
    # apostrophe or hyphen inside the head noun. Each of these answered `0 rows`
    # before (the relevance read EXCLUDES terminal statuses), so refusing them is
    # the same silent-empty defect in a different spelling.
    ("was the onboarding flow retired?", "is_predicate"),
    ("are our endpoints deprecated", "is_predicate"),
    ("were the claims retracted", "is_predicate"),
    ("is the company's policy archived", "is_predicate"),
    ("is the all-hands meeting cancelled", "is_predicate"),
    # …and the SAME two spellings in the characters a real caller sends: the
    # smart apostrophe an OS keyboard produces, and a head noun carrying an
    # accent. An ASCII-only token class answered `0 rows` for all three (#14491
    # review P2) — the #14033 fallthrough, not a cosmetic miss.
    ("is the company’s policy archived", "is_predicate"),
    ("is the naïve plan archived", "is_predicate"),
    ("is the café plan archived", "is_predicate"),
    # ⛔ …and the TYPOGRAPHIC HYPHENS, which are what a design doc, an autocorrect
    # or a typesetter actually emits for `all-hands`: U+2010 (hyphen), U+2011
    # (non-breaking hyphen — the one a layout tool uses to keep a compound on one
    # line) and U+2013 (en dash). Measured before the boundary fold in
    # `detect_state_question`: all three answered `None`, i.e. `0 rows` from the
    # relevance read — the #14033 defect class in yet another spelling. A
    # decomposed (NFD) accent was the same miss (`cafe` + U+0301), which is why the
    # fold normalises rather than the class getting longer (#14491 review cycle 3,
    # P2).
    ("is the all‐hands meeting cancelled", "is_predicate"),
    ("is the all‑hands meeting cancelled", "is_predicate"),
    ("is the all–hands meeting cancelled", "is_predicate"),
    ("is the cafe\u0301 plan archived", "is_predicate"),
    # ⛔ AND THESE TWO PIN THE NORMALISATION FORM, which is NFC and NOT NFKC. A
    # single word character is what `_NP_WORD_GUARDED` accepts, and compatibility
    # normalisation EXPANDS some of them into a sequence carrying a non-word
    # character — `NFKC("½")` is `1` + U+2044 FRACTION SLASH + `2` — so the run
    # breaks and the question answers `0 rows` (measured, PR #14491 review cycle
    # 5, P1: it routed before the fold). NFC composes the accent above and leaves
    # these alone. ⛔ Switching the fold back to NFKC REDS these two rows: that is
    # the point of them. The cost of NFC — compatibility forms (full-width,
    # ligatures) are not folded — is stated in `detect_state_question`.
    ("is the ½ price plan archived", "is_predicate"),
    ("is the ¼ price plan archived", "is_predicate"),
    # ⛔ AND THE `Pd`/`Cf` CHARACTERS A LIST WOULD MISS — the fold is by CATEGORY,
    # so these route: a SOFT HYPHEN inside the word (what Word/PDF hyphenation
    # inserts), a FULL-WIDTH hyphen (a CJK IME emits it), a FULL-WIDTH apostrophe,
    # and U+2015, which also has to keep the `committed_to` terminator working.
    ("is the all\u00adhands meeting cancelled", "is_predicate"),
    ("is the all\uff0dhands meeting cancelled", "is_predicate"),
    ("is the company\uff07s policy archived", "is_predicate"),
    # an imperative that asks for the SET by clause, not for one named record.
    # ⛔ `show me the retired onboarding flow` is still refused (it asks for ONE
    # record); the `what we <verb>` clause is what makes this a set request.
    ("list what we retired", "list_what"),
    ("list what we archived", "list_what"),
    # the PAST form of `withdrawn`, which the participle family does not contain
    ("list what we withdrew", "list_what"),
]


@pytest.mark.parametrize(("query", "shape"), NOW_ROUTING)
def test_a_state_question_that_missed_the_cue_set_now_reaches_the_population(query, shape):
    from tortoise.state_intent import ENDED, detect_state_question

    got = detect_state_question(query)
    assert got.population == ENDED, (
        f"{query!r} answered as an ordinary search ({got.population!r}, shape "
        f"{got.shape!r}) — a state question the recogniser cannot classify is "
        f"served as a relevance answer, so the caller gets a confident answer "
        f"to a different question and cannot tell the state route never fired "
        f"(#14033)")
    assert got.shape == shape, (
        f"{query!r} reached {got.population!r} by shape {got.shape!r}, not "
        f"{shape!r} — the table this file pins is the routing contract, so a "
        f"shape that drifted is a different claim about the question")


#: #14033's four content questions, which must KEEP the relevance read. Each is
#: a different reason, and the reason is why the widening above is narrow:
#:   * policy (present-habitual) — asks what we do, not which records ended;
#:   * attributive participle inside a `which` clause — a modifier, not the
#:     question's predicate;
#:   * constrained — the caller narrowed the request and a population cannot
#:     apply the narrowing, so routing would serve the whole set as if it had.
STILL_NOT_ROUTING = [
    "have any customers cancelled this month",
    "which features are deprecated in v3",
    "do we archive customer emails",
    "which claims were retracted by legal",
]


@pytest.mark.parametrize("query", STILL_NOT_ROUTING)
def test_the_content_questions_14033_names_still_do_not_route(query):
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is None, (
        f"{query!r} was routed to the {got.population!r} population (shape "
        f"{got.shape!r}) — it is a content question, and a detector that "
        f"hijacks one answers a question the caller did not ask (#14033)")


def test_the_widening_does_not_admit_the_attributive_participle():
    """#14033's own fourth table row stays a relevance read, and says why.

    `which of our withdrawn claims affected pricing` is a question whose answer
    the default currency filter hides — but the participle here MODIFIES
    `claims`, which is exactly the slot the pinned
    `which archived report has the Q3 numbers` occupies. Routing a modifier is
    the round-2/4/5 hijack class, so this refuses and the caller reaches the
    population the stated way instead — the unqualified `which claims were
    withdrawn`. ⛔ NOT by passing ``ended_scope=True``: that parameter is declared
    only on the private ``_tortoise_fts_query`` and no public door forwards it (see
    `tortoise/state_intent.py`'s `_ENDING_BASE` note, which records what each door
    does with the keyword).
    """
    from tortoise.state_intent import ENDED, detect_state_question

    got = detect_state_question("which of our withdrawn claims affected pricing")
    assert got.population is None, (
        f"the attributive participle routed to {got.population!r} (shape "
        f"{got.shape!r}) — `withdrawn` modifies `claims` here, and a detector "
        f"that reads a modifier as the question's predicate is the hijack the "
        f"precision rounds removed")

    # …and the same question in its unqualified form does reach the population,
    # so the refusal above is a boundary and not a dead end.
    assert detect_state_question("which claims were withdrawn").population == ENDED


def test_the_mcp_door_refuses_an_undeclared_ended_scope_keyword():
    """The LIVE MCP door REFUSES `ended_scope`; it does not silently serve the default.

    This is the fact the `_ENDING_BASE` note in `tortoise/state_intent.py` rests on,
    and it has flipped twice in review because nobody measured it against the built
    tool — the reading it replaced cited `fastmcp.utilities.func_metadata.arg_model`
    and pydantic's `extra="ignore"`, and that module does not exist in fastmcp 3.x,
    so the "silently drops it, serves the default population" claim was never
    reproducible here. Measured on this tree instead (the `fastmcp` version
    `uv.lock` pins): the tool schema carries `additionalProperties: False` and the
    call raises — so the three paths over the two doors fail DIFFERENTLY, ONE
    silently (`search_knowledge`'s `full_text` arm serving zero rows; its `hybrid`
    arm REFUSES the bound filter since #15429) and this one loudly.

    ⛔ AND THE DOOR IS THE LIVE ONE (PR #14780 review, finding 6). The row used to
    build the tool from `tortoise_search` — the RETIRED shim — while this same file
    asserts three hundred lines below that `tortoise_search` is retired and that the
    served note rides `tortoise_search_knowledge`. So the guard measured a door a
    caller is told not to use, and `git grep additionalProperties -- tests/` found
    only that retired-door assertion: declaring `ended_scope` (or `include_terminal`)
    on the LIVE door stayed green. The note is served on `tortoise_search_knowledge`,
    so the refusal is pinned on `tortoise_search_knowledge`'s own handler.

    ⛔ Why a test rather than a sentence: the discrimination is about which DOOR
    refuses. Declaring `ended_scope` on either door — the change a reviewer would
    reach for to "fix" the asymmetry — flips the assertions here, and it is an MCP
    surface change that needs owner approval first. A FastMCP release that reverted
    to permissive keyword handling reds the same lines.
    """
    import asyncio

    import pytest
    from fastmcp.tools.function_tool import FunctionTool

    from tortoise.mcp_server import tortoise_search, tortoise_search_knowledge

    for handler, name in ((tortoise_search_knowledge, "tortoise_search_knowledge"),
                          (tortoise_search, "tortoise_search")):
        tool = FunctionTool.from_function(handler)
        properties = tool.parameters.get("properties") or {}
        for refused in ("ended_scope", "include_terminal"):
            assert refused not in properties, (
                f"`{name}` now DECLARES `{refused}` — that is an MCP surface change "
                "needing owner approval (#4282), and it makes the served note's "
                "claim that this door refuses it false")
        assert tool.parameters.get("additionalProperties") is False, (
            f"`{name}`'s built schema is permissive about undeclared keywords "
            f"(additionalProperties={tool.parameters.get('additionalProperties')!r}), "
            "so an undeclared keyword would reach the handler instead of being refused "
            "— the reading this note records as falsified")

        with pytest.raises(Exception) as err:
            asyncio.run(tool.run({
                "query": "has anything we relied on been withdrawn",
                "ended_scope": True,
            }))
        assert "ended_scope" in str(err.value), (
            f"`{name}` accepted or dropped the undeclared keyword instead of raising "
            f"a validation error naming it: {err.value!r}")

    # ⛔ AND THE ONE KEYWORD THAT *IS* ON THE LIVE DOOR IS THE ONE THE NOTE NAMES
    # (finding 6): `include_retracted` is declared and forwards as the read's
    # `include_terminal`, which is the gate term the router refuses on — so it is
    # this door's real silencer, and the note says so. Two halves, then the gate.
    live = FunctionTool.from_function(tortoise_search_knowledge)
    assert "include_retracted" in (live.parameters.get("properties") or {}), (
        "`tortoise_search_knowledge` no longer declares `include_retracted`, so the "
        "served note names a switch this door does not have — which is the finding "
        "this row exists to prevent recurring")

    import inspect

    from tortoise.sdk import TortoiseSDK

    # ⛔ RE-POINTED (#15563), not weakened. This arm used to assert the SOURCE
    # literal `include_terminal=include_retracted`, which pinned a SHAPE rather than
    # the behaviour it existed to prove: `scope=` now resolves the same switch
    # (`include_terminal=(include_retracted or scope_word == SCOPE_ALL)`), so the
    # literal is gone while the property the note claims is unchanged. A caller
    # passing `include_retracted=True` must STILL reach `include_terminal` — measured
    # by calling the arm rather than by matching text, so a future refactor that
    # keeps the behaviour cannot red this, and one that breaks it cannot pass it.
    landed: list[dict] = []
    _arm = TortoiseSDK.__new__(TortoiseSDK)
    _arm._tortoise_fts_query = lambda **kw: landed.append(kw) or []
    _arm.search_knowledge("what ended", mode="hybrid", include_retracted=True)
    assert landed[0].get("include_terminal") is True, (
        "`search_knowledge`'s hybrid arm no longer forwards `include_retracted` as "
        "`include_terminal`, so the note's claim that it silences the state route is "
        "false and there is no way to silence it from this door")

    gate = inspect.getsource(TortoiseSDK._tortoise_fts_query)
    assert "not ended_scope and not include_terminal" in gate, (
        "the state router no longer refuses on `include_terminal`, so "
        "`include_retracted=True` would now ROUTE a state question instead of "
        "keeping the caller's relevance read — the note would be false in the other "
        "direction")


def test_the_served_note_discloses_the_head_noun_bound_it_enforces():
    """The note promises `which <records> were <ending word>`; the bound is ONE ASCII word.

    PR #14780 review, finding 1. The note's ROWS and its key groups are parsed and
    re-measured by the rows above, but its PROSE was pinned by nothing — so a
    paragraph could promise a form the detector silently declined while every test in
    this file stayed green. That is the false-PASS shape #14033 exists to close,
    reproduced inside #14033's own pin.

    ⛔ THE RESOLUTION IS TO STATE THE BREADTH, NOT TO WIDEN THE DETECTOR (this
    branch's cycle-2 fix, F5). The head slot is ONE `[a-z]+` token, and the tempting
    change is to make it admit accents and hyphens — measured, that also admits a
    separator dash, so `which plans—cancelled were archived` and
    `which plans—we-cancelled were archived` weld a participle or a clause
    subject onto the head noun and serve the WHOLE ended population, which is the
    hijack class the sibling shape's closed whitelist exists for. So the bound stays
    and the served sentence carries it, which is what this row measures in both
    directions. The declined spellings are not silent either: each fires a CUE and
    reports `reason: shape`, so the caller learns the route declined rather than
    reading an empty answer as "nothing has ended".
    """
    from tortoise.state_intent import (
        ENDED,
        ROUTING_NOTE,
        detect_state_question,
        missed_route_payload,
        state_cue,
    )

    for routes in ("which claims were withdrawn",
                   "which of our endpoints is deprecated"):
        got = detect_state_question(routes)
        assert got.population == ENDED and got.shape == "which_predicate", (
            f"`{routes}` is the unqualified form the served note promises, and it "
            f"returned {got.shape!r}/{got.population!r}")

    for declined, why in (
        ("which all-hands meetings were cancelled", "a MODIFIED head noun (two words)"),
        ("which caf\u00e9 plans were archived", "a non-ASCII head noun, and two words"),
        ("which r\u00e9sum\u00e9s were archived", "a non-ASCII head noun"),
        # ⛔ THE DASH-WELD CLASS (PR #14780 review, cycle 6 finding 4). These two are
        # the exact spellings `state_intent.py`'s backstop comment says a widened
        # head slot would admit: the separator dash welds a participle (or a clause
        # subject) onto the head noun, so the ending word is no longer the question's
        # own predicate but the whole ended population is served for it. Measured
        # on a widened cut (`[a-z][a-z-]*`): both ROUTE, and every assertion in this
        # row stayed GREEN — the unicode spellings above stay declined under that
        # widening, so they alone do not discriminate the weld class. Pinned here so
        # the widening that was measured and REJECTED cannot be re-applied with a
        # green suite.
        ("which plans\u2014cancelled were archived",
         "a dash-WELD separator: `\u2014` welds the ending word onto the head noun"),
        ("which plans\u2014we-cancelled were archived",
         "a dash-WELD clause subject welded onto the head noun"),
    ):
        got = detect_state_question(declined)
        assert got.population is None, (
            f"`{declined}` ({why}) routed \u2014 the note states the bound, so the "
            "detector and the served text must agree about it; widening the head slot "
            "to admit it also admits the dash-weld class (see this row's docstring)")
        cue = state_cue(declined)
        assert cue, (
            f"`{declined}` fires no cue, so its decline could not be reported at all "
            "— and an unreported decline is the silent-empty defect #14033 exists to fix")
        # …and the decline is REPORTED, not silent: the note's whole thesis.
        report = missed_route_payload(cue, "shape")
        assert report["routed"] is False and report["reason"] == "shape", (
            f"`{declined}` produced {report!r} — a declined state question must "
            "report `reason: shape`, which is what the note promises")
        assert report["hint"], "the decline carries no remedy"

    served = " ".join(ROUTING_NOTE.split())
    assert "ONE plain lowercase ASCII" in served, (
        "the served note no longer states the head-noun bound, so a caller cannot "
        "predict that `which r\u00e9sum\u00e9s were archived` keeps the relevance read "
        "\u2014 the acceptance-3 predictability surface is the note and nothing else")
    assert "`which all-hands meetings were cancelled`" in served, (
        "the note's own declined example is gone; the multi-word head is the measured "
        "instance of the bound")
    assert "keep the relevance read" in served, (
        "the note must say what a declined spelling gets, not only that it is bounded")


def test_the_served_note_names_only_arguments_the_live_door_declares():
    """Every routing switch the note names must exist ON THE DOOR THAT SERVES IT.

    PR #14780 review, finding 6. The note told a caller that `ended_scope=` or
    `include_terminal=True` "keeps the read it asked for" while being served on
    `tortoise_search_knowledge`, whose declaration has neither — so the advertised
    escape hatch was REFUSED, not honoured, and the paragraph contradicted itself two
    lines later ("This tool takes no argument that forces the ended read"). The
    silencer that does exist there, `include_retracted`, was named nowhere.

    Pinned as prose-against-schema, because that is the pair that drifted: the
    refusal test above measures the door, this row measures what the note CLAIMS
    about it. A note that names a keyword the live tool does not declare reds here
    instead of at a caller's keyboard.
    """
    from fastmcp.tools.function_tool import FunctionTool

    from tortoise.mcp_server import tortoise_search_knowledge
    from tortoise.state_intent import ROUTING_NOTE

    declared = set(
        FunctionTool.from_function(tortoise_search_knowledge).parameters.get(
            "properties") or {})
    served = " ".join(ROUTING_NOTE.split())

    # The switch the note advertises must be one this door declares.
    assert "`include_retracted=True`" in served, (
        "the note no longer names `include_retracted=True` as the switch that keeps "
        "the caller's read — then it advertises no switch at all while claiming the "
        "route can be avoided")
    assert "include_retracted" in declared, (
        "the note names `include_retracted` and the live door does not declare it")

    # …and the two keywords it used to offer must stay OFF both the note's promise
    # and the live schema: the note names them only to say they are REFUSED.
    for absent in ("ended_scope", "include_terminal"):
        assert absent not in declared, (
            f"the live door now declares `{absent}` — an MCP surface change (#4282), "
            "and the served note's sentence about it is now wrong in the other "
            "direction")
        assert f"`{absent}=`" in served or f"`{absent}=` " in served, (
            f"the note should name `{absent}=` only to say the door refuses it")
    assert "REFUSED" in served, (
        "the note must say a call passing `ended_scope=`/`include_terminal=` is "
        "refused — that is the fact the previous cut got backwards")
    assert "keeps the read it asked for \u2014 un-routed and un-reported" in served, (
        "the note no longer says a knob-bearing call keeps the read it asked for")

    # ⛔ AND EVERY KNOB THE NOTE SAYS "KEEPS THE READ" IS ONE THIS DOOR DECLARES
    # (#14780 review, cycle 2 finding 2): the first cut of this fix corrected the
    # `ended_scope=` sentence but left the parenthetical naming `fusion_*` and
    # `time_aware`, which the live door REFUSES exactly as it refuses `ended_scope`
    # — measured, `ValidationError: ... Unexpected keyword argument`. The same defect
    # one line above the sentence being fixed, so the list is PARSED, not eyeballed.
    honoured = re.search(
        r"retrieval knob at a value other than its default \(([^)]*)\)", served,
        re.IGNORECASE)
    assert honoured is not None, (
        "the note no longer states which knobs keep the read, so the sentence this "
        "row pins cannot be found")
    named = re.findall(r"`([a-z_][a-z_0-9]*)`", honoured.group(1))
    assert named, (
        "the note's knob parenthetical names no keyword in backticks: "
        f"{honoured.group(1)!r}")

    # ⛔ MEMBERSHIP IN THE SCHEMA IS NOT THE CLAIM — the sentence's claim is that the
    # knob GATES THE ROUTER at a non-default value. Schema membership was the first
    # cut of this pin, and it is not discriminating: `limit` is declared on this door
    # and is deliberately NOT a router gate (it only bounds the page), so a
    # parenthetical naming `relationship_filter`, `limit` stayed green, as did one
    # that DROPPED the genuine gate `traversal_path`. Both mutations were measured
    # green against the membership-only pin. So the expected set is derived from the
    # ONE closed list the router reads — `_retrieval_knobs` inside
    # `search_knowledge` (#13557/#13558: two readers, one list) — intersected with
    # what this door declares, which is exactly the set of knobs a caller can supply
    # in a way that suppresses the state route.
    import ast
    import inspect
    import textwrap

    from tortoise.sdk import TortoiseSDK

    gate_src = inspect.getsource(TortoiseSDK._tortoise_fts_query)
    # ⛔ PARSE THE WHOLE METHOD, not a text slice of the nested function: the inner
    # `_retrieval_knobs` body ends in `sorted(name for name, _supplied in (…) if
    # _supplied)`, so a slice cut at `if _supplied` truncates the call and no longer
    # parses (measured: `SyntaxError: '(' was never closed`).
    gate_tree = ast.parse(textwrap.dedent(gate_src))
    knob_fn = next(n for n in ast.walk(gate_tree)
                   if isinstance(n, ast.FunctionDef)
                   and n.name == "_retrieval_knobs")
    gen = next((n for n in ast.walk(knob_fn)
                if isinstance(n, ast.GeneratorExp)), None)
    assert gen is not None and isinstance(gen.generators[0].iter, ast.Tuple), (
        "`_retrieval_knobs` no longer returns a (name, supplied) tuple list, so this "
        "row can no longer derive the gate set it asserts against")
    gating = {}
    for pair in gen.generators[0].iter.elts:
        assert (isinstance(pair, ast.Tuple) and len(pair.elts) == 2
                and isinstance(pair.elts[0], ast.Constant)), (
            f"`_retrieval_knobs` entry {ast.unparse(pair)} is not a (name, supplied) "
            "pair, so this row cannot tell what it gates")
        gating[pair.elts[0].value] = pair.elts[1]
    assert gating, (
        "`_retrieval_knobs` parses to an EMPTY gate set, so the note's `keeps the "
        "read` sentence has nothing it could truthfully name")

    # ⛔ A NAME IN THE LIST IS NOT A GATE: the gate is the SECOND element of each
    # pair, and a CONSTANT there gates nothing at all. `("traversal_path", False)`
    # passed the name-only cut of this pin with the whole file green (#14780
    # review, cycle 6 finding 2), so the expression is checked, not just the name.
    for knob, supplied in gating.items():
        assert not isinstance(supplied, ast.Constant), (
            f"`{knob}` carries a CONSTANT `supplied` expression "
            f"({ast.unparse(supplied)}), so it can never be non-default and never "
            "gates the state route — yet the note promises it keeps the read. "
            "The supplied test must be an expression over the keyword itself")

    # ⛔ THE OTHER HALF OF THE GATE: supplying one of these is what SILENCES the
    # route (`and not [k for k in _retrieval_knobs() if k != "query"]`). Narrowing
    # that filter to exempt a name is a second way to make the note false with the
    # name list untouched — measured, exempting `threshold` stayed 205-green.
    route_guards = [
        n for n in ast.walk(gate_tree)
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp))
        and isinstance(n.generators[0].iter, ast.Call)
        and getattr(n.generators[0].iter.func, "id", None) == "_retrieval_knobs"]
    assert len(route_guards) == 1, (
        "expected exactly ONE comprehension over `_retrieval_knobs()` in the router "
        f"(the state-route silencer), found {len(route_guards)}")
    exempt = {c.value for c in ast.walk(route_guards[0])
              if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    assert exempt == {"query"}, (
        f"the router's state-route guard exempts {sorted(exempt)}; it must exempt "
        "ONLY `query` (the question, not a knob). Every other name in the closed "
        "list has to silence the route, or the note promises a knob that does not "
        "keep the read it asked for")

    # ⛔ AND A SET OF NAMES IS NOT THE GUARD EITHER (#14780 review, cycle 7 finding
    # 1): the guard is `not [k … if k != "query"]`, so its POLARITY and the
    # enclosing `not` are half the fact. Flipping `!=` to `==` left all 206 rows
    # green while making the route UNREACHABLE — `query is not None` is a
    # precondition of the same arm, so `"query"` is always in the closed list and
    # `[k for k in knobs if k == "query"]` is never empty, so the block whose whole
    # job is #14033 never runs. Deleting the `not` was green too, and fires the
    # route ONLY for knob-bearing calls. Both sides of the guard are AST facts.
    guard_filter = route_guards[0].generators[0].ifs
    assert (len(guard_filter) == 1 and isinstance(guard_filter[0], ast.Compare)
            and isinstance(guard_filter[0].left, ast.Name)
            and len(guard_filter[0].ops) == 1
            and isinstance(guard_filter[0].comparators[0], ast.Constant)), (
        "the state-route silencer is no longer a single `k != <name>` comparison, "
        "so this row cannot tell which calls it silences (found "
        f"{ast.unparse(guard_filter[0]) if guard_filter else 'NO FILTER'})")
    assert (type(guard_filter[0].ops[0]).__name__ == "NotEq"
            and guard_filter[0].comparators[0].value == "query"), (
        "the state-route silencer is now "
        f"`{ast.unparse(guard_filter[0])}`; it must exclude `query` (NotEq). "
        "`query is not None` is a precondition of this same arm, so under `==` the "
        "silencer is never empty and the whole ended route is dead")
    negated = [n for n in ast.walk(gate_tree)
               if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)
               and n.operand is route_guards[0]]
    assert len(negated) == 1, (
        "the state-route silencer is no longer NEGATED at its use site (`and not "
        "[k for k in _retrieval_knobs() …]`), found "
        f"{len(negated)} `not` wrappers — without it the route fires only for "
        "calls that DID supply a knob, the exact inverse of the note's promise")
    # ⛔ AND ONE `not` IS NOT ENOUGH TO COUNT (#14780 review, cycle 8): counting the
    # wrappers whose operand IS the comprehension misses `not not [...]`, which is
    # two wrappers and restores the inverse this row exists to prevent — measured,
    # `not not` passed this pin AND all 206 rows while making the ended route fire
    # only for knob-bearing calls, where the ended arm raises ValueError instead of
    # keeping the caller's read. So the single counted `not` must not itself be
    # negated.
    double_negated = [n for n in ast.walk(gate_tree)
                      if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)
                      and n.operand is negated[0]]
    assert not double_negated, (
        "the state-route silencer is DOUBLE-negated (`not not [...]`), which "
        "restores exactly the inverse: the route then fires ONLY for calls that "
        "supplied a knob, where the ended arm raises ValueError instead of "
        "keeping the read the caller asked for")

    # `query` is in the closed list because a supplied query is itself refused beside
    # a state enumeration — it is the question, not a knob, so it is not the note's
    # subject.
    expected = (set(gating) - {"query"}) & declared
    assert expected, (
        "no member of the router's closed knob list is declared on the live door, "
        "so the note's `keeps the read` sentence has nothing it could truthfully name")
    assert set(named) == expected, (
        "the note's knob parenthetical is not the set of knobs that actually gate "
        f"this door's state route: note names {sorted(set(named))}, gate ∩ declared "
        f"is {sorted(expected)}. A declared-but-non-gating knob in the note promises "
        "a knob that does not keep the read; a missing gate promises it does not. "
        f"(router's closed list: {sorted(gating)}; door declares: {sorted(declared)})")

    # …and the SDK-only knobs stay OFF this door, so the note may name them only as
    # refused. `fusion_*`/`time_aware` are the ones the first cut wrongly promised.
    for sdk_only in ("fusion_weights", "fusion_k", "time_aware"):
        assert sdk_only not in declared, (
            f"the live door now declares `{sdk_only}`; the note files it under "
            "SDK-only and that sentence would be wrong in the other direction")
    assert "are SDK-only" in served, (
        "the note must say the read's other knobs are SDK-only, so a caller knows "
        "naming one here is not a way to keep their read")

def test_the_served_note_names_the_determiner_set_and_not_a_class(
        ):
    """`optionally behind a determiner` implied ANY determiner; the set is nine words.

    PR #14780 review, cycle 3, finding 4. The note said a head noun may sit
    "optionally behind a determiner (or `of` and one)", which reads as the whole
    determiner class — and it is not: measured, `which two claims were withdrawn`,
    `which some claims were withdrawn` and `which both claims were withdrawn` all
    keep the relevance read, while the nine articles/possessives/demonstratives the
    pattern carries all route. A NOTE THAT OVERSTATES ITS OWN PATTERN IS the finding
    this file exists to close (#14033), so the set is stated in the note and both
    halves are measured here: the names the note spells are the pattern's own
    alternation (derived, never retyped), the count in the note is that set's own
    length, and the quantifiers it excludes are measured to decline.
    """
    from tortoise.state_intent import (
        _ENDING_SHAPES,
        ENDED,
        ROUTING_NOTE,
        detect_state_question,
    )

    served = " ".join(ROUTING_NOTE.split())
    pattern = dict(_ENDING_SHAPES)["which_predicate"].pattern
    found = re.search(r"\(\?:\(\?:([a-z|]+)\)\\s\+\)\?", pattern)
    assert found, (
        "the `which_predicate` determiner alternation no longer parses out of the "
        f"pattern, so this row cannot derive the set it asserts: {pattern!r}")
    determiners = found.group(1).split("|")
    assert len(determiners) >= 2, determiners

    assert f"one of {len(determiners)} fixed determiners" in served, (
        "the note no longer states how many determiners the pattern carries — "
        f"the pattern carries {len(determiners)}: {determiners}")
    for determiner in determiners:
        assert f"`{determiner}`" in served, (
            f"the pattern admits `{determiner}` as a determiner and the served note "
            "does not name it, so a caller cannot predict the route from the note")

    # Both directions, measured on the detector rather than assumed from the pattern.
    routed = detect_state_question(f"which {determiners[0]} claims were withdrawn")
    assert routed.population == ENDED, (
        f"`which {determiners[0]} claims were withdrawn` is the determiner form the "
        "note promises and the detector no longer routes it")
    # ⛔ THE QUANTIFIERS ARE THE OTHER DIRECTION: they are determiners by the broad
    # reading the note used to invite, and the detector declines them.
    for quantifier in ("two", "both", "some"):
        got = detect_state_question(f"which {quantifier} claims were withdrawn")
        assert got.population is None, (
            f"`which {quantifier} claims were withdrawn` now routes — then the "
            "note's determiner sentence is narrower than the detector and this row "
            "must widen with it")


def _method_ast(fn):
    """Parse a method's OWN source, so an assertion can require a CALL, not a word.

    ⛔ THE SOURCE-SUBSTRING CUT OF THE ASSERTIONS BELOW WAS NOT DISCRIMINATING
    (#14780 review, cycle 6 finding 3): `"entity_type='event'" in source` was
    satisfied by a DOCSTRING inside `_search_sessions`, `"max_rrf" and "return []"`
    by an unrelated guard 70 lines earlier, and `"_issue_insight_relevant" in source`
    by the method's own definition. Each was measured green against a mutation that
    made the note false. So the facts are read from the AST (or by CALLING the
    method), never from `inspect.getsource(...)` membership.
    """
    import ast
    import inspect
    import textwrap

    return ast.parse(textwrap.dedent(inspect.getsource(fn)))


def _router_calls(tree, method_name="_tortoise_fts_query"):
    """Every CALL to the router in a parsed method — never a mention of its name."""
    import ast

    return [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (getattr(n.func, "attr", None) or getattr(n.func, "id", None))
        == method_name]


def test_the_served_note_scopes_the_ended_rows_to_the_arm_that_serves_them(
        monkeypatch):
    """Only `mode='hybrid'` SERVES the ended rows, and "reaches the router" is NOT that.

    PR #14780 review, cycles 3-5. The ROUTES table was served unqualified on a
    SIX-mode door, so the first fix scoped it — and the two wrong ways to scope it
    are recorded here because this row cost two cycles:

    * "only in `mode='hybrid'`" was challenged as false because `sessions`,
      `entry_points` and `issue_insight` DO reach `_tortoise_fts_query` through
      their delegates. Replacing it with the exception list "(`full_text`/`tag`
      excepted)" then asserted something stronger and FALSE: a routed read is not a
      served one. Measured: `sessions` asks the router for `entity_type="event"`,
      and the ended population's `FAMILIES` are point/object/subject, so the router
      DECLINES it (`routed: False, reason: 'family'`); `entry_points` routes and
      then drops every row (`max_rrf` is 0 — ended rows carry no `scores`); and
      `issue_insight` routes and then GATES the rows on EP confidence or two shared
      tokens — a relevance gate, not a currency one, so a routed row CAN still
      reach the caller there (`#15583` review round 10 measured exactly that, and the
      served help says so). What is true, and what the note states, is narrower:
      `hybrid` is the only arm whose PAGE is the routed population.
    ⛔ Reachability and routing are different facts and this row pins the second
    one: the hybrid arm forwards, and each other reach either declines by family
    or discards the rows it routed.
    """
    import ast
    from types import SimpleNamespace

    import tortoise.sdk as sdk_module
    from tortoise import ended
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import ROUTING_NOTE

    served = " ".join(ROUTING_NOTE.split())
    assert "(in `mode='hybrid'`)" in served, (
        "the note's ROUTES table no longer names the arm that serves the ended "
        "rows; it is served on a door with six modes and only one of them serves "
        "this population")

    # 1. The hybrid arm is the one that forwards to the router — the CALL, in that
    #    arm's own body, not the phrase anywhere in the facade.
    facade_ast = _method_ast(TortoiseSDK.search_knowledge)
    hybrid_arms = [
        n for n in ast.walk(facade_ast)
        if isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
        and any(isinstance(c, ast.Constant) and c.value == "hybrid"
                for c in n.test.comparators)]
    assert len(hybrid_arms) == 1, (
        "expected exactly ONE `if mode == 'hybrid'` branch in the facade, found "
        f"{len(hybrid_arms)} — the arm the note names cannot be located")
    hybrid_forwards = [
        c for stmt in hybrid_arms[0].body for c in _router_calls(ast.Module(
            body=[stmt], type_ignores=[]))]
    assert hybrid_forwards, (
        "the facade's `mode == 'hybrid'` arm no longer CALLS the router, so the "
        "arm the note names is not the arm that serves this population")

    # 2. `sessions` reaches the router but asks for a family the population does
    #    not carry — the decline is the router's, not a row-shape accident. The
    #    `entity_type` is read from the CALL's own keyword: a docstring naming the
    #    family is exactly what made the previous cut of this pin non-discriminating.
    assert "event" not in ended.FAMILIES, (
        "the ended population now carries an `event` family, so a state question "
        "in `mode='sessions'` would be SERVED from it — the note's single-arm "
        "scope is then wrong and must add the mode")
    session_calls = _router_calls(_method_ast(TortoiseSDK._search_sessions))
    assert len(session_calls) == 1, (
        "expected `_search_sessions` to call the router exactly once, found "
        f"{len(session_calls)} — the family it asks for is unmeasured")
    session_kw = {k.arg: k.value for k in session_calls[0].keywords if k.arg}
    family_node = session_kw.get("entity_type")
    assert (isinstance(family_node, ast.Constant)
            and family_node.value == "event"), (
        "`_search_sessions` no longer asks the router for the `event` family "
        f"(its call passes entity_type="
        f"{ast.unparse(family_node) if family_node is not None else 'NOTHING'}), so "
        "what a state question does in `mode='sessions'` is unmeasured by this row "
        "— and a family the ended population DOES carry would serve it, making the "
        "note's single-arm scope false")

    # 3. The other two reaching arms route and then DISCARD. Both are measured
    #    BEHAVIOURALLY or structurally, because the text of a method says nothing
    #    about what it does: `entry_points` is CALLED with a synthetic routed row.
    class _EmptyGraph:
        def query(self, *a, **k):
            return SimpleNamespace(result_set=[])

    fake = SimpleNamespace(
        _get_proj=lambda: SimpleNamespace(g=_EmptyGraph()),
        _tortoise_fts_query=lambda *a, **k: [
            {"id": "p1", "content": "a withdrawn claim",
             "point_kind": "Claim", "scores": {}}],
    )
    monkeypatch.setattr(sdk_module, "_ledger_record", lambda *a, **k: None)
    assert TortoiseSDK._suggest_entry_points(fake, "withdrawn") == [], (
        "a routed row carrying NO `scores` now reaches the caller from "
        "`mode='entry_points'`: the `max_rrf` gate that discards it is gone or "
        "relaxed, so the note's single-arm scope is false for that mode")

    # …and the CONTROL arm: the same call with a real RRF score DOES return the
    # row, so the assertion above cannot be satisfied by a method that always
    # returns []. Measured — `if max_rrf <= 0` relaxed to `< 0` passed the old
    # source-substring pin; this pair reds it.
    fake._tortoise_fts_query = lambda *a, **k: [
        {"id": "p2", "content": "c", "point_kind": "Claim",
         "scores": {"rrf": 0.5}}]
    served_rows = TortoiseSDK._suggest_entry_points(fake, "withdrawn")
    assert [r["id"] for r in served_rows] == ["p2"], (
        "the control arm failed: `_suggest_entry_points` no longer serves a routed "
        f"row that DOES carry an RRF score (got {served_rows!r}), so the discard "
        "assertion above proves nothing about the gate")

    # `issue_insight` drops routed rows at its relevance gate. The gate must be the
    # comprehension's WHOLE condition: `if True or self._issue_insight_relevant(…)`
    # still contains the call, and passed the source-substring cut of this pin.
    insight_filters = [
        n for n in ast.walk(_method_ast(TortoiseSDK._issue_insight))
        if isinstance(n, ast.ListComp)
        and isinstance(n.elt, ast.Name) and n.elt.id == "h"
        and isinstance(n.generators[0].iter, ast.Name)
        and n.generators[0].iter.id == "semantic_hits"]
    assert len(insight_filters) == 1, (
        "expected ONE `[h for h in semantic_hits if …]` relevance filter in "
        f"`_issue_insight`, found {len(insight_filters)} — the gate that discards "
        "routed rows cannot be located")
    insight_gate = insight_filters[0].generators[0].ifs
    assert (len(insight_gate) == 1 and isinstance(insight_gate[0], ast.Call)
            and getattr(insight_gate[0].func, "attr", None)
            == "_issue_insight_relevant"), (
        "the relevance gate is now "
        f"`{ast.unparse(insight_gate[0]) if insight_gate else 'ABSENT'}` — a gate "
        "that is short-circuited (`True or …`) or dropped serves every routed row, "
        "so `mode='issue_insight'` would no longer discard the ended population")


def test_the_served_note_claims_nothing_exclusive_and_no_surface_that_cannot_report():
    """Two served-text claims were FALSE, both P2, and both are pinned here (#14780 cycle 6).

    * **finding 5** — the note called `include_retracted` "this door's ONLY such
      switch (it forwards as `include_terminal`)", three lines after naming five
      more switches on a door that DECLARES six silencers
      (`min_confidence`, `threshold`, `order_by`, `relationship_filter`,
      `traversal_path`, `include_retracted`) and whose router gates on all six. The
      exclusive was false on the natural reading; the axis it meant (which one
      forwards as `include_terminal`) is stated instead.
    * **finding 6** — the note told a caller that the state-question report rides
      "the one customer-facing channel for it", the HOSTED `GET /v1/search`. The
      SELF-HOST twin `tortoise/selfhost_api.py::search` (`GET /v1/search`) calls
      `_tortoise_fts_query(query=q, limit=limit)` — same ended read, no retrieval
      knob — and `_state_question_out` appears NOWHERE in that module, so it answers
      with the rows alone, unreported. The note now says so, and this row pins both
      directions: if the sink is ever threaded through the self-host route, the
      note must stop claiming it cannot report.
    """
    import pathlib

    from tortoise.state_intent import ROUTING_NOTE

    served = " ".join(ROUTING_NOTE.split())

    # finding 5 — no exclusive about a switch the door declares five more of.
    assert "ONLY such switch" not in served, (
        "the note again claims `include_retracted` is this door's ONLY switch that "
        "keeps the read — it declares five more silencers named in the same "
        "sentence, and the router gates on all of them")
    # ⛔ RE-POINTED (#15563), not weakened: the old assertion was that the note says
    # `include_retracted` is "the only switch that forwards as `include_terminal`".
    # That claim is now FALSE — `scope='all'` forwards the same switch — so keeping
    # it would have pinned a falsehood. The AXIS it existed to pin is still pinned:
    # the note must say WHICH switch `include_retracted` is (it forwards as
    # `include_terminal`), and must label it as the deprecated spelling of the value
    # that now owns the axis, so a caller reading a bare `switch` cannot mistake it
    # for a capability of its own.
    # ⛔ AND THE AXIS ASSERTION IS SCOPED TO ITS OWN SENTENCE (#15563 review, P2 —
    # measured): `"include_terminal" in served` was satisfied by the REFUSED list
    # further down the note (“… as are `ended_scope=` and `include_terminal=`”), so
    # deleting the clause that actually states the axis left this test GREEN.
    retracted_clauses = [c for c in re.split(r"(?<=[.!?]) ", served)
                         if "include_retracted" in c]
    assert any("include_terminal" in c for c in retracted_clauses), (
        "the note no longer states, in the sentence about `include_retracted`, the "
        "AXIS it acts on (that it forwards as `include_terminal`); a caller reading "
        "a bare `switch` cannot tell which one the sentence means")
    # ⛔ BOTH FACTS IN THE SAME CLAUSE (#15583 review, P2 — measured): `scope='all'`
    # also appears in the unrelated "A PARAMETER DOES FORCE IT" sentence, so a
    # whole-string check stayed green while the `include_retracted` clause lost its own
    # reference to the value it is a synonym of.
    assert any("DEPRECATED" in c and "scope='all'" in c for c in retracted_clauses), (
        f"the note names `include_retracted` without saying, in THAT sentence, that it "
        f"is the DEPRECATED spelling of `scope='all'` — the overlap the owner's "
        f"decision requires to be labelled (2026-12-07, condition 2): "
        f"{retracted_clauses!r}")

    # finding 6 — the self-host twin, measured, and the note's claim about it.
    selfhost = (pathlib.Path(__file__).resolve().parents[1]
                / "tortoise" / "selfhost_api.py").read_text()
    assert "_state_question_out" not in selfhost and "state_question" not in selfhost, (
        "the self-host `GET /v1/search` route now threads the state-question report, "
        "so the note's 'a SELF-HOST `/v1/search` … answers with the rows alone, "
        "unreported' is FALSE — the note must now name the self-host surface as a "
        "reporting one, and this row must stop asserting it cannot report")
    assert "SELF-HOST" in served and "unreported" in served, (
        "the note no longer tells a caller that the report is HOSTED-only, so a "
        "self-host caller is told about a channel their deployment has no "
        "equivalent of — and the silence #14033 exists to fix persists there, "
        "unannounced")
    # ⛔ AND NO EXCLUSIVE IN THE SENTENCE THAT NAMES THE EXCEPTION (#14780 review,
    # cycle 7 finding 2): the cut that fixed finding 6 said the report rides the
    # hosted body "only" and then added "plus the SDK's caller-owned sink" in the
    # same sentence. The sink is a real reporting surface, not a relay of the
    # hosted body — the router writes it directly (a bare SDK caller with
    # `_state_question_out=` receives `{"routed": True, …}` with no HTTP), and the
    # hosted body is COMPOSED FROM it. Same defect shape as the `ONLY such switch`
    # exclusive this row already forbids.
    assert "response body only" not in served, (
        "the report sentence again calls the hosted body the ONLY surface carrying "
        "the report, in the same sentence that names the SDK sink — the sink is a "
        "reporting surface in its own right (the router writes it directly, and "
        "the hosted body is composed from it), so `only` is false")
    assert "the one customer-facing channel" not in served, (
        "the note again calls the hosted route the ONE customer-facing channel for "
        "the report; that was cycle 6's finding 6 and it is still false for a "
        "self-host deployment")


def test_a_suppressor_keeps_the_state_route_and_its_report_off(monkeypatch):
    """A call carrying the door's own suppressor ROUTES NOTHING and REPORTS nothing.

    ⛔ THIS CLAIM HAD NO CATCHER (#14780 review, P2): deleting `not include_terminal`
    from the router's predicate in `sdk.py`'s state block left the WHOLE suite green
    (measured, 201 pure + 25 docker), so the served sentences that promise it — the
    routing note's "or `include_retracted=True` keeps the read it asked for, un-routed
    and un-reported" and the manifest's `state_question` row — were pinned by nothing.
    A served claim with no catcher is the class this PR exists to close, so the guard
    is pinned here against the REAL method, not against a fake.

    Hermetic: `_get_proj` is the first thing the read touches after the routing
    decision (`self.` is not referenced anywhere earlier in `_tortoise_fts_query`),
    so raising there stops the call immediately AFTER the decision under test — with
    no store, no docker and no graph. The un-suppressed arm is the POSITIVE CONTROL:
    if the router stops writing the sink at all, that arm reds rather than the
    suppression arm passing vacuously.
    """
    from tortoise.sdk import TortoiseSDK

    def _no_store(self):
        raise RuntimeError("hermetic: this arm pins the ROUTER, not the read")

    monkeypatch.setattr(TortoiseSDK, "_get_proj", _no_store)
    sdk = object.__new__(TortoiseSDK)

    # ── the suppressor arm: `include_terminal=True` is what the door's
    # `include_retracted=True` becomes, so this IS the served sentence's predicate.
    suppressed: dict = {}
    with pytest.raises(RuntimeError):
        sdk._tortoise_fts_query(
            "what ended", _state_question_out=suppressed, include_terminal=True)
    assert suppressed == {}, (
        "a call carrying `include_terminal=True` wrote a state-question report "
        f"({suppressed!r}) — the router must keep BOTH the route and the report off "
        "for any call that supplied a knob, and `include_terminal` is the door's own "
        "`include_retracted`")

    # ── the POSITIVE CONTROL: the same question, no suppressor, reaches the router.
    reported: dict = {}
    with pytest.raises(RuntimeError):
        sdk._tortoise_fts_query("what ended", _state_question_out=reported)
    payload = reported.get("state_question") or {}
    assert payload.get("routed") is True and payload.get("population") == "ended", (
        "the control did not route, so the arm above proves nothing about the "
        f"suppressor: {reported!r}")

    # …and a REUSED sink is cleared at entry, so an earlier call's report cannot
    # ride a later call's verdict (`routed` is the key the note says to branch on).
    reused = {"state_question": {"routed": True, "population": "ended",
                                 "shape": "wh_whole_question", "cue": "what ended"}}
    with pytest.raises(RuntimeError):
        sdk._tortoise_fts_query(
            "what ended", _state_question_out=reused, include_terminal=True)
    assert reused == {}, (
        f"a stale report survived a suppressed call: {reused!r} — a caller-owned "
        "sink may be reused, so an old `routed: True` would read as this call's")


def test_the_adverb_tail_stays_out_until_the_docstring_moves_with_it():
    """`what has ended recently` is DEFERRED, not forgotten, and this is the pin.

    #14033 names it as one of the three measured misses, and this change does not
    fix that one. The reason is not precision — `recently` names no boundary and
    the read is ordered by `endedAt` newest-first, so the population read would
    honour it — it is the CONTRACT: the `tortoise_search` HANDLER DOCSTRING
    (`tortoise/mcp_server.py` — not the served `ToolDefinition.description` in
    `tortoise/tool_registry.py`, which carries no state-routing sentence) states
    that `what has ended recently` is a RELEVANCE read, so routing it here would
    leave that documented contract wrong about a phrasing it names, which is
    #14033's acceptance item #3 rather than a way to satisfy it. That docstring
    is a frozen baseline cell (its `co_consts` feed `served_from`, so the edit
    moves the recorded surface identity; an owner-gated re-cut, #4282), so the
    two move in one change or not at all.

    ⛔ This test reds if the adverb tail is admitted WITHOUT the re-cut — that is
    the whole point. Whoever lands the re-cut deletes these rows and moves them
    into ``NOW_ROUTING`` with shape `wh_whole_question`, and the diff then shows
    both halves of the change together.
    """
    from tortoise.state_intent import ENDED, detect_state_question

    for adverb_tailed in (
        "what has ended recently",
        "what ended recently",
        "what has been withdrawn lately",
    ):
        got = detect_state_question(adverb_tailed)
        assert got.population is None, (
            f"{adverb_tailed!r} now routes to {got.population!r} (shape "
            f"{got.shape!r}) while the `tortoise_search` handler docstring still "
            f"names it a relevance read — that leaves the documented contract "
            f"wrong about a phrasing it names (#14033 acceptance #3). Admit it "
            f"only together with the owner-gated docstring re-cut (#4282).")

    # …and the unqualified forms are the advertised route, so the deferral above
    # is a boundary and not a dead end.
    assert detect_state_question("what ended").population == ENDED
    assert detect_state_question("what has been withdrawn").population == ENDED


def test_a_constraint_is_still_not_dropped_in_silence():
    """An appended WINDOW keeps the relevance read, and so does any tail token.

    `in Q3` and `this quarter` are narrowings a population read cannot apply, so
    serving the whole ended set as if the narrowing had been honoured would drop
    what the caller said — the mirror defect of the fallthrough this change
    fixes. It is the same tail anchor that keeps the adverb out (see
    `test_the_adverb_tail_stays_out_until_the_docstring_moves_with_it`), which
    is why the two are pinned separately: they refuse for different reasons and
    will move at different times.
    """
    from tortoise.state_intent import detect_state_question

    for narrowed in (
        "what has ended in Q3",
        "what was retired this quarter",
        "list what we retired last quarter",
        "is our pricing decision withdrawn in Q3",
    ):
        got = detect_state_question(narrowed)
        assert got.population is None, (
            f"{narrowed!r} routed to {got.population!r} (shape {got.shape!r}) — "
            f"a window is a narrowing the population read cannot apply, so "
            f"routing drops what the caller asked for")


def test_the_six_guards_inside_is_predicate_are_each_load_bearing():
    """All six guards of `is_predicate` have a pinned falsifier.

    ⛔ A pin has to be able to reach the guard it pins. The
    `is the payment terms clause given the contract was archived` row of THIS
    file's `NOT_SELECTED` loop is refused by BOTH the NP stop (`the`) and the
    three-word bound: measured, dropping `_NP_STOP` alone leaves it refused
    (`given the contract was` is four words past a bound of three) and widening
    the bound alone leaves it refused (the stop fires first) — it routes only with
    BOTH off. So it pins neither guard on its own, and the strings below are the
    ones that go red when a single guard is removed. ⛔ NOT the similar rows in
    ``tests/test_13557_13558_reachable_reads.py`` (`what is the payment terms
    clause given the contract was archived` and its comma twin): those start with
    `what`, so the `^(?:is|are|was|were)` start anchor refuses them before either
    guard is reached, and they can pin neither. The falsifiers:

    * dropping the tail anchor routes `is the report archived in S3` — a lookup
      whose ending is not the whole predicate;
    * widening the NP bound (three extra words allowed) routes
      `is the very old legacy pricing plan retired` — a five-word NP. ⛔ The
      payment-terms and `when` strings do NOT red under that mutant: each is
      already refused by the NP stop (`the`, `when`), so naming them here would
      be an attribution the measurement does not support;
    * dropping the relative-clause stop routes `is the report that legal
      archived` and `is the ticket that support cancelled` — the NP word run
      would swallow the clause and read its own finite verb as the question's
      predicate, which is the round-4/5 hijack class inside the word budget;
    * dropping the NP stop routes the ZERO-relative spelling, which the
      marker-only guard left open: `is the plan the team abandoned`, `is the
      data we retired`, `is the ticket they deprecated`,
      `is the release the team cancelled`. ⛔ The residual is stated, not hidden:
      a zero relative with a BARE-NOUN subject (`is the claim finance retracted`)
      is lexically identical to a two-word head noun plus a predicate, so it
      routes, and so does one with a bare quantifier subject (`is the plan some
      team abandoned`), and so does a TIME SPAN that names no record
      (`is the quarter ended`) — see the module's ``_NP_STOP`` note for all
      THIRTEEN residuals;
    * …and the same stop is what refuses an ADJUNCT: `is the data safe once
      archived`, `is the report still accurate once archived` and
      `is the policy unless bookings were cancelled` — the ending there belongs
      to an adjunct clause and the question's predicate is `safe` / `accurate` /
      the policy's applicability, so the run would swallow it;
    * the PREDICATE-MODIFIER stop is the SIXTH guard (the pinned test is named
      `test_the_six_guards_inside_is_predicate_are_each_load_bearing`; do not
      renumber this prose by eye), and its falsifier is the
      SEVENTY-EIGHT measured rows of
      :func:`test_a_modified_predicate_is_not_the_question_asked`. ⛔ THE
      BREAKDOWN IS BY GUARD, MEASURED BY REMOVING THAT GUARD ALONE and counting
      the rows that then route — never by tallying the tab, because a tab heading
      is a comment and a count read off it is how this number went stale FOUR
      times: NEGATED 18, APPROXIMATIVE 17, FUTURE (the frame) 10, CONTRACTION 9,
      ADJUNCT/LINKER 8, `of`-COMPLEMENT 7, PROGRESSIVE 5, DISJUNCTION 2. ⛔ Those
      sum to 76, NOT 78: TWO rows are isolated by no arm in this table —
      `is the plan not going to be cancelled` (the NP `{0,3}` bound refuses it
      before any modifier arm is reached) and `is the plan—which was archived`
      (refused by the guarded-token boundary, not by a stop alternative) —
      76 + 2 = 78. That is a property of the rows, not a miscount — re-measure,
      never re-derive.
      Dropping the stop routes that class, which answers the question with the
      POLARITY-INVERTED (or a not-yet-existing, or an in-flight) population.
      ⛔ The APPROXIMATIVE rows are the ones that pin the POSITIONAL arm: a flat
      `hardly|barely|scarcely|rarely` stop word refuses
      `is the old barely visible notice archived` and its THREE siblings — see
      :data:`STOP_WORDS_KEEP_THIS_RECALL`, which reds if anyone flattens it.
      ⛔ The FUTURITY rows are held by the FRAME
      `(to|going|about|due|scheduled) (to) be`, not by a bare `be`: measured,
      dropping the frame routes all six, while a bare `be` alternative — which an
      earlier cut carried — routes nothing it alone can reach;

    * relaxing the START anchor (`^(?:is|are|was|were)` →
      `(?:^|\\b)(?:is|are|was|were)`) routes the two NESTED
      clauses at the end of this loop — measured, with that one edit, nothing
      else in this file moves. That anchor was the clause with no falsifier
      (PR #14491 review, round 3): the shape is a yes/no question that OPENS the
      query, and a subordinate `… is the report archived` is the same indirect
      question class `which vendor said our commitments were archived` refuses.
    """
    from tortoise.state_intent import detect_state_question

    for narrowed_or_subordinate in (
        "is the report archived in S3",
        "is the payment terms clause given the contract was archived",
        "is the policy when a booking is cancelled",
        "is the onboarding flow retired this quarter",
        "is the report that legal archived",
        "is the ticket that support cancelled",
        "is the doc which we archived",
        "is the plan the team abandoned",
        "is the data we retired",
        "is the ticket they deprecated",
        "is the release the team cancelled",
        "is the data safe once archived",
        "is the report still accurate once archived",
        "is the policy unless bookings were cancelled",
        "is the plan anyone abandoned",
        "is the ticket both teams cancelled",
        "is the report nobody archived",
        "is the ticket every team cancelled",
        "is the plan another team abandoned",
        "is the report few engineers archived",
        "the question is the report archived",
        "the question is the onboarding flow retired",
        "is the very old legacy pricing plan retired",
    ):
        got = detect_state_question(narrowed_or_subordinate)
        assert got.population is None, (
            f"{narrowed_or_subordinate!r} routed to {got.population!r} (shape "
            f"{got.shape!r}) — the ending is inside a narrowing or a subordinate "
            f"clause, so the question is not about state (#14033 keeps #13558's "
            f"tail anchor)")


def test_the_imperative_lookup_for_one_record_is_still_refused():
    """The imperative frame is a lookup; only the `what we <verb>` clause is a set.

    ⛔ WHAT THESE ROWS PIN, stated exactly (PR #14491 review, P1/P3): they are
    BOUNDARY pins, not coverage of ``list_what``'s discriminator. Every row here
    refuses because no shape in :data:`_ENDING_SHAPES` admits a bare imperative
    naming a record — `^list …` reaches nothing (`list_what` requires the
    `what we <verb>` clause) and `show me …` reaches nothing at all — so no
    mutant of THIS diff reds them. They are the falsifier against the widening
    that would admit the imperative mood itself (dropping `what we` and relaxing
    the tail anchor), which is the hijack #13558 measured: an imperative naming
    ONE record would then be answered with the whole ended population.

    ``list_what``'s own two guards are pinned where they can be reached:
    removing the shape reds the ``NOW_ROUTING`` rows, and dropping its tail
    anchor reds `list what we retired last quarter` in
    :func:`test_a_constraint_is_still_not_dropped_in_silence`.
    """
    from tortoise.state_intent import detect_state_question

    for one_record in (
        "show me the retired onboarding flow",
        "the retired onboarding flow",
        "onboarding flow retired",
        "list the retired onboarding flow",
        "list our commitments",
    ):
        got = detect_state_question(one_record)
        assert got.population is None, (
            f"{one_record!r} routed to {got.population!r} (shape {got.shape!r}) "
            f"— an imperative naming ONE record is a lookup, not a request for "
            f"the population (#14033 keeps #13558's measured hijack refused)")


#: A PREDICATE MODIFIER between the head noun and the ending — the slot can only
#: be modifying the predicate. ⛔ NOT every row reds on the pre-fix head: measured
#: row by row against `git show 4aecc782d3^:tortoise/state_intent.py`, 55 of 78
#: routed there and TWENTY-THREE did NOT. The bulk are the DASH-JOINED rows, which
#: that head never matched (its token class had no `—`/`–` at all) — that is the
#: hole the boundary fold and the guarded-token rule exist for. Two others are
#: named for what they are rather than left to look like ordinary rows:
#: `is the plan not going to be cancelled` (the NP `{0,3}` bound already refused
#: it — a BOUNDARY pin, not a non-vacuity row) and the four SMART-APOSTROPHE
#: contractions, which are non-vacuity pins only against the INTERMEDIATE head
#: that widened `_NP_WORD_GUARDED` before the `['’-]` contraction arm landed — the hole
#: created by the two changes together, which existed on neither alone:
#:
#: FOUR failure modes, one per bullet below — ⛔ the per-GUARD count is larger
#: (eight arms; see the breakdown in the falsifier docstring above), because one
#: failure mode is closed by more than one arm. None of them is the question
#: asked:
#:
#: * NEGATION — `is the plan not cancelled` was served the population of
#:   **cancelled** records: the polarity-INVERTED answer to the question. That is
#:   #14033's own defect class ("a confident answer to a different question")
#:   reached by a new route, and it is over-admission, not an inherited boundary:
#:   every pre-existing shape refuses the class on the same tree
#:   (`which plans are not cancelled`, `what was not archived`, `what did we not
#:   archive` all stay relevance reads).
#: * FUTURITY / INTENT — `is the v2 api to be retired` asks about something that
#:   has NOT ended; the ended population can only answer with records that have.
#: * PROGRESS — `is the report being archived` is an action in flight. It is the
#:   one member of the class the round-8 cut left open (`to` stops the infinitives,
#:   and no infinitive marker sits in front of a progressive), so it has its own
#:   token and its own rows here.
#: * DISJUNCTION — `is the ticket still open or cancelled` asks about two states
#:   at once, and one population cannot answer both.
MODIFIED_PREDICATE_STAYS_OUT = (
    # negation
    "is the plan not cancelled",
    "is the api not deprecated",
    "is the claim never archived",
    "is the plan not yet archived",
    "was the plan not cancelled",
    "were the claims not retracted",
    "are our endpoints not deprecated",
    # negation spelt with a correlative or a `no longer` — the same class, and
    # the reason `longer`/`neither`/`nor` are stop words while `no` is not
    "is the plan no longer archived",
    "is the plan neither deprecated nor retired",
    "is the ticket still not archived",
    "is the plan any longer cancelled",
    # ⛔ THE DASH-JOINED SPELLINGS. The boundary fold rewrites every separator dash
    # (U+2010..U+2015, U+2212) to `-`, and `-` is a head-noun JOINER (that is what keeps
    # `all-hands` one token), so without a guard the dash re-attaches the stop word to the
    # noun and the whole stop list is bypassed: measured `ended/is_predicate` — the
    # polarity-INVERTED population, i.e. a WRONG ANSWER, not the safe miss — for 12 of the
    # 13 arms across all four separator codepoints. The guard is grammatical: a dash may
    # JOIN a word but may not ABSORB a stop word. Pinned per ARM, not one representative,
    # because each arm is its own alternative and a single row leaves the rest free.
    "is the plan\u2014not cancelled",
    "is the plan\u2013not cancelled",
    "is the plan-not cancelled",
    "is the report\u2014being archived",
    "is the ticket\u2014being archived",
    "is the v2 api\u2014to be retired",
    "is the api\u2013to be retired",
    "is the list\u2014of retired services archived",
    "is the plan\u2014hardly cancelled",
    "is the plan\u2014far from cancelled",
    "is the plan\u2014anything but cancelled",
    "is the plan\u2014never archived",
    "is the plan\u2014once archived",
    "is the plan\u2014or archived",
    "is the plan\u2014which was archived",
    "is the plan\u2014no longer archived",
    # ⛔ AND THE SPELLINGS WHOSE STOP ITSELF CROSSES THE DASH — but TWO mechanisms,
    # and saying which is which matters (measured at this head by substituting the
    # mutated module, per mutant):
    #   * `to\u2014be`/`to-be` and `of\u2014retired`/`of-retired` are held by the `[\s-]+`
    #     WIDENING inside their own arm: reverting either one to `\s+` flips exactly ITS
    #     two rows here from `None` to `ended` (2 rows per arm, 4 in total). Those
    #     spellings had no test at all before this pin.
    #   * `no\u2014longer`/`no-longer` are NOT held by a widening, and no
    #     `no[\s-]+longer` alternative exists at all: `no` is not a stop word, the guard
    #     refuses `-longer`, and the flat `longer` arm is what stops the SPACED spelling
    #     at the next token. Restoring the deleted alternative changes 0 of the 26 probe
    #     rows (this block's dash spellings plus four routing controls) — that is what "inert" means here — and both rows were already
    #     `None` at `4e80bad8c6`, so they pin the `longer` arm, not the guard.
    #     ⛔ An earlier cut of this comment attributed all six rows to the widening and
    #     said "six probe rows" flip; measured, four flip and the `no` pair does not.
    # Pinned here for the same reason as the arms above.
    "is the plan no\u2014longer archived",
    "is the plan no-longer archived",
    "is the v2 api to\u2014be retired",
    "is the v2 api to-be retired",
    "is the list of\u2014retired services archived",
    "is the list of-retired services archived",
    # the APPROXIMATIVE negators — the same polarity INVERTED answer as `not`, in
    # the spelling a caller actually writes. ⛔ One tab, not two: this class used
    # to be documented twice under two review-round labels, which read as two
    # findings. It is ONE finding, and the guard is POSITIONAL, not a word list —
    # see :data:`STOP_WORDS_KEEP_THIS_RECALL` for the real state questions a flat
    # word would refuse.
    "is the plan hardly cancelled",
    "is the plan barely cancelled",
    "is the plan scarcely archived",
    "is the plan hardly archived",
    "is the plan barely archived",
    "is the report rarely withdrawn",
    "is the plan far from cancelled",
    "is the plan anything but cancelled",
    "is the plan hardly been cancelled",
    # the NEGATION-FLAVOURED ADVERBIALS, which the arm accepts as the ONE
    # intervening word — `ever`/`yet` cannot modify a noun in this slot, so they
    # cost no recall, while the adjective `used` in the same slot does (see
    # `STOP_WORDS_KEEP_THIS_RECALL`). These four leaked as ENDED on the head that
    # allowed only an auxiliary (PR #14491 review, P1: the narrowing had widened
    # the leak by one word).
    "is the plan hardly yet archived",
    "is the plan hardly ever cancelled",
    "is the plan rarely ever cancelled",
    "is the plan barely ever cancelled",
    # the HYPHENATED spelling, where the separator is `-` not whitespace and the
    # negator is one compound token (`hardly-ever`)
    "is the plan hardly-ever cancelled",
    # a standalone `n't` token — ⛔ it is caught by the CONTRACTION arm below, not
    # by this one, and it is tabulated HERE because the strings around it are the
    # class it belongs to semantically; the per-guard counts in the docstring are
    # measured by MUTATION for exactly this reason
    # (see the module's `_NP_STOP` note; the CONTRACTED copula `isn't the plan
    # cancelled` is refused by the start anchor instead, a different string)
    "is the plan n't archived",
    # futurity / intent — the ending has not happened, so the ended population
    # cannot answer it (the LAST row is the NP-bound boundary pin above, not a
    # non-vacuity row: the frame arm cannot reach it)
    "is the v2 api to be retired",
    "is the report scheduled to be archived",
    "is the report going to be archived",
    "is the deal about to be cancelled",
    "is the ticket due to be archived",
    "is the plan not going to be cancelled",
    "is the plan still to be cancelled",
    # progress — an action IN FLIGHT, which the ended population cannot represent
    "is the report being archived",
    "is the report still being archived",
    "is the plan being cancelled",
    # disjunction
    "is the ticket still open or cancelled",
    # the CONTRACTION spelling — `n't` is a SUFFIX inside the token, so a bare
    # `n't` alternative stopped only the literal word and these routed
    "is the plan isn't cancelled",
    "is the report wasn't archived",
    "is the ticket hasn't been archived",
    "is the api doesn't work retired",
    # ⛔ AND THE SMART-APOSTROPHE CONTRACTIONS, which the ASCII `n't` suffix
    # MISSED while the head-noun token class admits U+2019: the token `isn’t` then read as an
    # ordinary NP word and the question was served the CANCELLED population
    # (measured, PR #14491 review — the hole was created by the two changes
    # together, and exists on neither alone).
    "is the plan isn’t cancelled",
    "is the ticket hasn’t been archived",
    "is the plan won’t be cancelled",
    "is the api doesn’t work retired",
    # an ADJUNCT/CLAUSE LINKER — the ending is inside the adjunct, so the
    # question's predicate is `safe` / `accurate` / the policy's applicability
    "is the data safe once archived",
    "is the report still accurate once archived",
    "is the policy unless bookings were cancelled",
    "is the report accurate since archived",
    "is the report accurate whereas archived",
    "is the data safe whenever archived",
    "is the policy valid whether archived",
    # an `of`-COMPLEMENT whose head is the ending word: the question is about
    # the LIST, and the ending modifies the complement
    "is the list of retired services archived",
    "is the number of cancelled claims archived",
    "is the total of cancelled claims archived",
    "is the rate of cancelled bookings archived",
)

#: …and the recall the same stop words must NOT cost: the frame words are
#: ordinary noun modifiers and `of`-complements over LIVE records are real
#: questions. Each of these routes at this head and refuses if the corresponding
#: stop alternative is widened past the frame it is about.
STOP_WORDS_KEEP_THIS_RECALL = (
    # ⛔ THE HYPHENATED COMPOUNDS WHOSE HEAD NOUN CONTAINS A STOP WORD. The boundary fold
    # turns `off—the—shelf` into `off-the-shelf`, and a dash guard that refuses on the
    # stop word ALONE gives these back as `None` (the relevance read excludes terminal
    # statuses, so the answer is `0 rows` — the exact silent miss this table exists to
    # prevent). Measured on the first cut of the guard: all five went `ended` -> `None`.
    # The guard is grammatical (the dash is a boundary only where a stop word is followed
    # by the predicate tail), and THESE ROWS are what make that distinction load-bearing
    # rather than a comment: narrowing the guard back to "refuse on the stop word" reds
    # them.
    "is the off-the-shelf plan archived",
    "is the state-of-the-art pipeline retired",
    "is the all-or-nothing deal cancelled",
    "is the either-or choice archived",
    "is the run-of-the-mill endpoint deprecated",
    "is the terms-of-service doc archived",
    "is the end-of-life plan archived",
    "is the go to market plan archived",
    # ⛔ RESIDUAL #3 (numerals) HAD NO FALSIFIER, so the file's own rule — a residual that
    # a later change CLOSES must move the residual list in the same diff — was enforced
    # for #7/#8/#9 and not for #3: measured, adding `one|two` to `_NP_STOP` closes the
    # residual (the row below flips `ended` -> `None`) with the suite FULLY GREEN. One row
    # is enough to make that change red instead.
    "is the onboarding two day workshop cancelled",
    "is the quarter one report archived",
    "is the past due invoice archived",
    "is the point to point integration archived",
    # ⛔ AND `to`/`about` HEADING A NOUN MODIFIER, which is the same recall cost
    # as the compound-head-noun rows above and the reason those tokens may only
    # stop inside the futurity FRAME (`… to be retired`), never flat. Both of these
    # routed at `35c7ab5a5c0e` and were refused at `4aecc782d3ef` / `dd498dff8262`
    # by the flat `to`/`about` stop — measured at each head, so this row reds on
    # that head rather than being a claim about it (#14491 review P3, carried).
    "is the guide to pricing retired",
    "is the book about pricing archived",
    "is the board of directors report archived",
    "is the list of open tickets archived",
    # ⛔ THE APPROXIMATIVE NEGATORS ARE ADJECTIVE MODIFIERS HERE, not predicate
    # ones, so the negation arm must NOT reach them. ⛔ AND THE DISCRIMINATING
    # SPELLINGS ARE THE IN-RUN ONES, not the head-slot ones: `_NP_STOP` applies
    # from slot 2 on, so `is the barely visible notice archived` passes even with
    # a FLAT `barely` stop word (the negator lands in the HEAD-noun slot, where
    # the stop never applies) and therefore pins nothing at all. A flat stop word
    # refuses the four IN-RUN rows below — measured on the head that carried it —
    # so these are the rows that red when someone "simplifies" the POSITIONAL
    # guard back into a word list (#14491 review P1 measured the flat fix as a
    # recall loss, not a closure).
    "is the old barely visible notice archived",
    "is the legacy scarcely used endpoint retired",
    "is the current hardly used service archived",
    "is the old rarely used endpoint archived",
    # ⛔ AND THE NEGATOR-PLUS-ADJECTIVE SPELLINGS, which a GENERIC one-word window
    # refused because it could not tell an auxiliary (`hardly been`) from an
    # adjective (`hardly used`) — the intervening class is closed for exactly this
    # (measured, PR #14491 review P1).
    "is the service hardly used archived",
    "is the endpoint rarely used archived",
    "is the plan barely used archived",
    # …and the head-slot spellings, kept because they are the ones a caller
    # actually types. ⛔ These are a RECALL guard, NOT a non-vacuity pin: they also
    # pass under a flat stop word, so they are named here rather than left to be
    # mistaken for the discriminator above.
    "is the barely visible notice archived",
    "is the hardly noticeable change archived",
    "is the scarcely used endpoint retired",
)


#: ⛔ THE DASH GUARD'S RECALL COST WAS REAL AND IS NOW CLOSED — this comment is the
#: record of that move, deliberately, because the table below used to say the opposite.
#:
#: The first cut of the guard refused a dash on the stop word ALONE, so it also refused
#: every hyphenated head noun whose segment merely HAPPENS to be one: `state-of-the-art`,
#: `all-or-nothing`, `do-it-yourself`, `once-in-a-lifetime`, `take-it-or-leave-it`,
#: `everything-or-nothing`. That was disclosed as residual #14 and pinned as a REFUSAL,
#: on the argument that the only refinement found also re-opened
#: `is the plan—not—really cancelled` to the polarity-INVERTED population.
#:
#: The refinement in place is GRAMMATICAL instead: the dash is a boundary only where
#: what follows is the PREDICATE — a stop word inside a short frame that ENDS on the
#: ending word — with the adverbs in `_NP_DASH_AUX` so `not—really—cancelled` still
#: refuses. So the six rows route AND the hole stays closed. Both halves are pinned: a
#: later round that widens the guard reds the routing rows, one that tightens it reds
#: them too, and one that drops the adverbs reds `DASH_JOINED_NEGATION_REFUSED`.
DASH_JOINED_COMPOUND_ROUTES = (
    "is the all-hands meeting archived",
    "is the all\u2014hands meeting archived",
    "is the go-to-market plan archived",
    "is the point-to-point integration archived",
    "is the all-in-one plan archived",
    "is the made-to-order plan archived",
    "is the up-to-date plan archived",
    "is the day-to-day plan archived",
    "is the self-service plan archived",
)

#: ⛔ AND THE HALF THAT USED TO BE REFUSED — residual #14's six rows, plus the
#: `not-for-profit` spelling that shows why an UNCONDITIONAL negator boundary is not the
#: fix (`-for` is not an auxiliary, so the dash joins). All of these keep the relevance
#: read now; under the first cut of the guard every one of them was `None`.
DASH_JOINED_COMPOUND_FORMERLY_REFUSED = (
    "is the state-of-the-art model retired",
    "is the all-or-nothing plan archived",
    "is the everything-or-nothing plan archived",
    "is the do-it-yourself plan archived",
    "is the once-in-a-lifetime plan archived",
    "is the take-it-or-leave-it plan archived",
    "is the not-for-profit plan archived",
    # ⛔ THESE THREE WERE THE r9 PIN, and they moved HERE when the guard changed
    # (PR #14491 review cycle 7, P2) instead of being left asserting the old
    # behaviour: r9 recorded them as residual #14's cost, which is now closed.
    "is the state-of-the-art plan archived",
    "is the love-of-my-life plan archived",
    "is the once-a-year report archived",
)

#: ⛔ AND THE HALF THAT STILL REFUSES — the honest residue of the same guard, and the
#: class residual #14 narrows to. Each of these is a hyphenated head noun whose marker
#: segment is followed by something that IS a predicate in that slot: `-of retired` is
#: `is the list of retired services archived` one dash away, and `-to be archived` is the
#: infinitive frame the futurity arm exists to stop. They keep the relevance read (a SAFE
#: MISS, never a wrong answer), and they are pinned so that closing them must move this
#: table and the module's residual list in the same diff.
DASH_JOINED_COMPOUND_STILL_REFUSED = (
    "is the list-of-retired-services view archived",
    "is the going-to-be-cancelled plan archived",
    "is the about-to-be-archived list archived",
)

#: The hole the old disclosure used to justify the recall cost, pinned as the thing the
#: refinement must NOT re-open: a dash-joined negation one ADVERB away from the ending.
DASH_JOINED_NEGATION_REFUSED = (
    "is the plan\u2014not\u2014really cancelled",
    "is the plan\u2014not actually cancelled",
    "is the plan\u2014never really archived",
    "is the plan\u2014which\u2014was archived",
)

#: ⛔ THE WELD CLASS, pinned after the grammatical guard was measured leaking it TWICE
#: MORE (PR #14491: 810/810 dash-joined NEGATOR + one non-AUX word, 1701/1701 dash-joined
#: CLAUSE SUBJECT, each reaching the polarity-INVERTED or wrong population while the
#: SPACED twin refused). Every row here is a dash that WELDS an ordinary word onto the
#: head noun so no token-start stop can see it. The `_NP_DASH_AUX` frame cannot close
#: this — `officially` and `anyone` are ordinary words, so the hole moves one word out
#: each time the list is widened — which is why `is_predicate` now admits a dash-joined
#: TOKEN only from `_DASH_COMPOUND_TOKENS`, a closed vocabulary. The consequence is that
#: these refuse STRUCTURALLY: nothing has to recognise `officially`.
DASH_WELD_REFUSED = (
    # one non-AUX word between a negator and the ending (the r12 P1)
    "is the plan\u2014not officially cancelled",
    "is the plan\u2014not soon cancelled",
    "is the plan\u2014not remotely cancelled",
    "is the plan\u2014never officially archived",
    "is the plan\u2014nor soon retired",
    # the disjunction and relative spellings, same shape
    "is the plan\u2014or soon cancelled",
    "is the plan\u2014which officially archived",
    # a CLAUSE SUBJECT welded onto the head noun (the r12 P1)
    "is the plan\u2014anyone abandoned",
    "is the ticket\u2014both teams cancelled",
    "is the data\u2014we retired",
    "is the claim\u2014finance retracted",
    "is the plan\u2014the team abandoned",
    # a registered compound with a negator glued on is a DIFFERENT token, so the
    # WHITELIST cannot be re-opened by prefixing a compound it admits
    "is the all-hands\u2014not cancelled",
    "is the all-hands meeting\u2014not cancelled",
)


@pytest.mark.parametrize("query", DASH_WELD_REFUSED)
def test_a_dash_may_not_weld_an_ordinary_word_onto_the_head_noun(query):
    """The weld class, pinned by rows rather than by a guard's shape.

    The preceding rounds pinned only the spellings the frame already handled
    (`not\u2014really`, `not actually` — every gap word inside `_NP_DASH_AUX`), so the
    table covered exactly the cases the implementation had. These rows are the ones
    OUTSIDE that list, which is where the hole kept reappearing.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is None, (
        f"{query!r} routes to {got.population!r} (shape {got.shape!r}) — a dash-joined "
        f"ordinary word is being served the CANCELLED/ENDED population. The spaced "
        f"twin of this sentence refuses, so this is the polarity-INVERTED / wrong-"
        f"population answer, not a rounding difference")


def test_the_dash_weld_class_leaks_nothing_across_the_sweep():
    """The class, not just its examples — this is the falsifier for the NAME SET.

    Measured on the head before the whitelist: 810/810 across this sweep reached the
    population. A fix that closes the named rows but leaves the class open reds here,
    which is exactly the failure mode four earlier rounds shipped (each round pinned
    the rows it fixed and the hole moved one word out).
    """
    from tortoise.state_intent import detect_state_question

    endings = ("cancelled", "archived", "retired", "withdrawn", "deprecated")
    separators = ("\u2014", "\u2013", "\u2015", "\uff0d", "-")
    weld_words = (
        "officially", "soon", "remotely", "surely", "quickly",
        "anyone", "someone", "both", "each", "we", "they",
    )
    leaks = []
    for weld in weld_words:
        for ending in endings:
            for sep in separators:
                query = f"is the plan{sep}{weld} {ending}"
                got = detect_state_question(query)
                if got.population is not None:
                    leaks.append((query, got.population))
    assert not leaks, (
        f"{len(leaks)} dash-welded spelling(s) still route, e.g. {leaks[:4]} — the "
        f"dash is joining an ordinary word onto the head noun, which is the "
        f"polarity-INVERTED answer class. Close the CLASS (a dash-joined token must be "
        f"registered vocabulary), not the rows")


def test_the_dash_compound_whitelist_is_what_admits_the_routing_rows():
    """The whitelist must be load-bearing, not decorative.

    Two directions, because a whitelist that admits everything and one that admits
    nothing both look 'closed'. Every routing-table compound must be IN the set, and a
    token that is NOT in the set must refuse — so deleting an entry reds the routing
    table and adding one cannot silently widen past a weld.
    """
    from tortoise.state_intent import _DASH_COMPOUND_TOKENS, detect_state_question

    for query in DASH_JOINED_COMPOUND_ROUTES + DASH_JOINED_COMPOUND_FORMERLY_REFUSED:
        for token in query.split():
            if "-" in token:
                assert token in _DASH_COMPOUND_TOKENS, (
                    f"{token!r} (from {query!r}) routes but is not registered — the "
                    f"routing table and the whitelist disagree")
    assert "plan-not" not in _DASH_COMPOUND_TOKENS
    assert detect_state_question("is the plan\u2014not cancelled").population is None


#: ⛔ AN ATTRIBUTIVE ENDING WORD IN THE **HEAD** SLOT, pinned because the guard that
#: refuses it was UNFALSIFIED for a while: the module credited it with closing a real
#: regression against `main`, and deleting the lookahead left all 166 tests GREEN
#: (measured, PR #14491 review round 12, P2). These two rows are the rows that
#: actually flip — measured by removing the lookahead and diffing the answers, not by
#: guessing which spellings it covers. (The dash row the module also cites,
#: `is the superseded-policy document archived`, no longer flips on that mutation
#: alone because `superseded-policy` is not registered vocabulary, so it is pinned
#: here for its BEHAVIOUR rather than credited to this guard.)
HEAD_SLOT_ENDING_REFUSED = (
    "is the deprecated api migration guide archived",
    "is the retired employees list archived",
    "is the superseded-policy document archived",
)


@pytest.mark.parametrize("query", HEAD_SLOT_ENDING_REFUSED)
def test_an_attributive_ending_word_in_the_head_slot_refuses(query):
    """`deprecated` MODIFIES `api migration guide`; it is not the predicate.

    The shape is a yes/no question whose PREDICATE is the ending word. When the ending
    word sits in the HEAD slot it is an adjective, and routing on it answers a content
    lookup with the whole ended population.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is None, (
        f"{query!r} routes to {got.population!r} (shape {got.shape!r}) — the ending "
        f"word there MODIFIES the following noun, so the question's predicate is "
        f"`archived`/absent, not the participle. Deleting the head-slot lookahead is "
        f"what re-opens this")


#: The DETERMINER set is closed and load-bearing for recall: narrowing it to
#: `the|our|your|their|its|my` drops `these`/`those` and silently answers `0 rows`
#: (measured, PR #14491 review round 12, P3 — suite stayed green).
DETERMINER_SUBJECT_ROUTES = (
    "is these endpoints archived",
    "is those claims retired",
    "is this policy archived",
    "is that report cancelled",
)


@pytest.mark.parametrize("query", DETERMINER_SUBJECT_ROUTES)
def test_a_demonstrative_determiner_subject_routes(query):
    """`these`/`those`/`this`/`that` are ordinary determiners, not an edge case."""
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is not None, (
        f"{query!r} keeps the relevance read — a demonstrative subject is the same "
        f"shape as `is the plan archived`, so this is a silent `0 rows` miss caused "
        f"by narrowing the determiner set")



@pytest.mark.parametrize("query", STOP_WORDS_KEEP_THIS_RECALL)
def test_the_predicate_stop_words_do_not_cost_this_recall(query):
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is not None, (
        f"{query!r} keeps the relevance read — the stop word that refuses its "
        f"neighbouring failure spelling (`to`/`due`/`of`) must only apply in the "
        f"FRAME it is about, or a real state question answers `0 rows` (the "
        f"relevance read excludes terminal statuses)")


@pytest.mark.parametrize("query", DASH_JOINED_COMPOUND_ROUTES)
def test_a_dash_joined_compound_still_routes_when_no_segment_is_a_stop(query):
    """The guard's precision half: a hyphen inside a head noun is ordinary spelling.

    These rows are the reason the fix could not simply drop `-` from the token class
    or fold every separator dash to a space — both were measured to red exactly this
    class (`is the all-hands meeting archived`), and both are the wrong fix, not a
    missing one. They route at this head and at `4e80bad8c6`.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population == "ended", (
        f"{query!r} routed to {got.population!r} (shape {got.shape!r}) — a dash "
        f"inside a head noun is a JOINER whose segments are ordinary words "
        f"(`all-hands`, `go-to-market`, `self-service`), so the shape must keep "
        f"firing on it (PR #14491 review: folding dashes to spaces, or dropping `-` "
        f"from the token class, refused this whole class)")


@pytest.mark.parametrize("query", DASH_JOINED_COMPOUND_FORMERLY_REFUSED)
def test_the_dash_guard_recall_cost_is_closed_not_disclosed(query):
    """Residual #14 is CLOSED — the rows that used to be the disclosure now route.

    Every row here was `None` under the first cut of the guard (which refused a dash on
    the stop word alone) and is `ended/is_predicate` now. If this reds, the guard has
    been narrowed back, and the disclosure has to be re-measured rather than the row
    flipped.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population == "ended", (
        f"{query!r} routed to {got.population!r} (shape {got.shape!r}) — residual #14 is "
        f"closed: the dash guard is predicate-anchored, so a compound whose segment is "
        f"a stop word still routes. If this reds, the guard was narrowed back to "
        f"refusing on the stop word alone — re-measure the disclosure rather than "
        f"flipping this row")


@pytest.mark.parametrize("query", DASH_JOINED_NEGATION_REFUSED)
def test_the_refinement_does_not_reopen_the_dash_joined_negation(query):
    """The price the old disclosure refused to pay, pinned.

    `is the plan—not—really cancelled` was the measured objection to the earlier
    refinement. The guard in place keeps it refused — the adverb sits INSIDE the frame
    (`_NP_DASH_AUX`), not outside it — so the recall is recovered without buying back
    the polarity-INVERTED answer.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is None, (
        f"{query!r} routes to {got.population!r} (shape {got.shape!r}) — a dash-joined "
        f"negation is being served the CANCELLED/ENDED population, which is the "
        f"polarity-INVERTED WRONG answer this guard exists to prevent")


@pytest.mark.parametrize("query", MODIFIED_PREDICATE_STAYS_OUT)
def test_a_modified_predicate_is_not_the_question_asked(query):
    """A negated / future / disjunctive predicate must not reach the population.

    The ended population is "records that HAVE ended", so a modifier that flips
    the predicate's polarity, or moves it into the future, or conjoins it with a
    second state, makes the population an answer to a different question. The
    detector's contract is the module's own — *where a shape could go either way
    it does not fire* — so the shape refuses and the caller keeps the relevance
    read they had before (#14033's fallthrough is the lesser harm here: the
    population read would be a WRONG answer, not a miss).
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question(query)
    assert got.population is None, (
        f"{query!r} routed to {got.population!r} (shape {got.shape!r}) — the "
        f"ending is modified by a negation, a futurity or a disjunction, so the "
        f"population is an answer to a different question. A negated predicate "
        f"is the worst: the caller is served the POLARITY-INVERTED set "
        f"(#14033, PR #14491 review P1/P2)")


def test_an_affirmative_temporal_modifier_still_routes():
    """The modifier guard is narrower than "any adverb in the slot", measured.

    ⛔ These rows are the RECALL half of the P1/P2 remedy, and they are why the
    stop list is built from `_NP_STOP`'s alternatives — the flat negators, the
    contracted-auxiliary SUFFIX, the positional approximative arm, the futurity
    frame, `being`, `or`, the clause linkers and the `of`-complement — rather than
    that list plus `yet|still|already` (the shape the review measured). Both close
    the whole over-admission class; the wider list additionally refuses the
    AFFIRMATIVE strings below, which ask exactly the question the ended population
    answers — has this named record already ended. ⛔ THIS TEST IS A RECALL GUARD
    **AND** A NON-VACUITY PIN, and saying which head matters: every row routes at
    `35c7ab5a5c0e` (the head before the predicate-modifier guard landed) and at
    every head from `80574227c5` (where `due`/`going` became a FRAME instead of a
    flat stop) through this one — but NOT at `4aecc782d3ef` or `dd498dff8262`, where
    the flat `due|going` stop refused the two COMPOUND-HEAD-NOUN rows below. That
    two-head recall loss is exactly what the next paragraph is about, and it is
    measured at each head rather than inferred. Every row also answers `None` on
    `origin/main`, which has no `is_predicate` shape at all — so it reds both when
    someone widens the modifier list and when the shape is removed.

    ⛔ The two COMPOUND-HEAD-NOUN rows are the same argument applied to the
    futurity tokens: `due` and `going` are ordinary modifiers of the HEAD NOUN in
    the second slot (`due diligence`, `going concern`), so stopping them refuses a
    plain state question — while the `to` frame already stops every infinitive that
    can reach the tail anchor, i.e. the extra tokens bought no closure at all.
    They are pinned here because the round-8 cut carried them as FLAT stop words,
    which refused both; `80574227c5` narrowed them into the frame, and this is what
    reds if someone flattens them back.
    """
    from tortoise.state_intent import ENDED, detect_state_question

    for affirmative in (
        "is the claim already archived",
        "is the ticket still archived",
        "is the report already withdrawn",
        # head-noun modifiers that a blunt futurity list refused for no closure
        "is the annual due diligence report archived",
        "is the current going concern note archived",
        # …and a plain question, so the guard is a boundary and not a dead end
        "is the plan cancelled",
    ):
        got = detect_state_question(affirmative)
        assert got.population == ENDED, (
            f"{affirmative!r} answered as {got.population!r} (shape "
            f"{got.shape!r}) — `already`/`still` modify the AFFIRMATIVE predicate, "
            f"so this is the state question #14033 exists to route; refusing it "
            f"is a recall loss with no precision gain")


def test_a_head_noun_joined_by_or_is_the_stated_cost_of_that_guard():
    """A KNOWN COST, pinned so it cannot drift silently (module ``_NP_STOP``, r5).

    `is the sales or marketing plan archived` is refused, because a coordinator
    inside the NP is lexically identical to the disjunctive predicate the `or`
    stop closes — and the precision contract says a shape that could go either way
    does not fire. ⛔ This pin is not a virtue: if a later change makes the string
    route, the module's residual list must move in the same diff, which is what
    this test forces.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question("is the sales or marketing plan archived")
    assert got.population is None, (
        f"the `or`-joined head noun now routes to {got.population!r} — that may be "
        f"fine, but the module's ``_NP_STOP`` residual #7 says it does NOT, so the "
        f"disclosure has to move in the same change")


def test_a_two_word_adverbial_negation_is_the_stated_cost_of_the_positional_arm():
    """A KNOWN COST, pinned so it cannot drift silently (module ``_NP_STOP``, r6).

    The approximative-negation arm is POSITIONAL and its lookahead allows ONE
    intervening word, so `is the plan hardly at all cancelled` still reaches the
    CANCELLED population — the polarity-INVERTED answer, and the residual the
    module states as #8. ⛔ Widening the lookahead to two words is NOT the fix:
    it would refuse `is the old barely visible notice archived`, a real state
    question whose negator modifies a noun (see
    :data:`STOP_WORDS_KEEP_THIS_RECALL`). This pin is not a virtue — if a later
    change closes the residual, the module's residual list must move in the same
    diff, which is what this test forces.
    """
    from tortoise.state_intent import detect_state_question

    got = detect_state_question("is the plan hardly at all cancelled")
    assert got.population is not None, (
        f"the two-word adverbial negation now refuses ({got.population!r}) — that "
        f"may be better, but the module's ``_NP_STOP`` residual #8 says it ROUTES, "
        f"so the disclosure has to move in the same change")


def test_a_multi_word_negator_is_the_stated_cost_of_a_closed_negator_list():
    """A KNOWN COST, pinned so it cannot drift silently (module ``_NP_STOP``, r7).

    The negator list is the closed class this module stops, NOT a complete
    negation grammar. Multi-word negators outside it route, and because they are
    negations the population served is the POLARITY-INVERTED answer — this is a
    wrong answer, not a safe miss. ⛔ Closing them is the unbounded word-list
    shape #13128 refuses, so residual #9 discloses it instead; if a later change
    closes any of these, the residual list must move in the same diff.
    """
    from tortoise.state_intent import detect_state_question

    for inverted in (
        "is the plan by no means cancelled",
        "is the plan nowhere near cancelled",
        "is the plan in no way archived",
        "is the plan nothing like cancelled",
    ):
        got = detect_state_question(inverted)
        assert got.population is not None, (
            f"{inverted!r} now refuses — that may be better, but the module's "
            f"``_NP_STOP`` residual #9 says it ROUTES with inverted polarity, so "
            f"the disclosure has to move in the same change")


def test_the_indefinite_and_relative_arm_is_load_bearing():
    """The `whoever|whatever|whichever|such` arm was the one unpinned guard.

    ⛔ It is not dead: removing it routes all four rows below (measured), because
    each is a relative/indefinite subject the run would otherwise swallow and
    then read the run's own word as the question's predicate. Every OTHER arm in
    ``_NP_STOP`` already had a falsifier that reds a row; this one red-ed none, so
    the standard the file applies everywhere else ("a pin must be able to reach
    the guard it pins") was not met here (PR #14491 review cycle 6, P2).
    """
    from tortoise.state_intent import detect_state_question

    for swallowed in (
        "is the report whatever archived",
        "is the report whichever archived",
        "is the report whoever archived",
        "is the report such archived",
    ):
        got = detect_state_question(swallowed)
        assert got.population is None, (
            f"{swallowed!r} routed to {got.population!r} — the relative/indefinite "
            f"subject arm of ``_NP_STOP`` no longer stops the run, so the ending "
            f"is read as the predicate of a clause the caller did not ask about")


def test_the_zero_width_bypass_is_closed():
    """A `Cf` character must not JOIN a predicate modifier into the head noun.

    ⛔ Folding zero-width/format characters by DROPPING them joined the characters
    either side, so `plan` + U+00AD + `not` became the single token `plannot` —
    which starts with `plan`, not `not`, bypassing every negation arm at once and
    serving the POLARITY-INVERTED population (measured across all 170 `Cf` code
    points, PR #14491 review cycle 9). `_fold_typography` maps `Cf` to a SPACE
    instead. Both directions are pinned here: the invisible modifier must still
    refuse, and an invisible character INSIDE a word must still route.
    """
    from tortoise.state_intent import detect_state_question

    for bypass in (
        "is the plan\u00adnot cancelled",
        "is the plan\u200bnot cancelled",
        "is the plan\ufeffnot cancelled",
        "is the plan\u00adamente being archived",
        "is the data safe\u00adonce archived",
    ):
        got = detect_state_question(bypass)
        assert got.population is None, (
            f"{bypass!r} routed to {got.population!r} — a zero-width character let "
            f"a predicate modifier past the NP stop, which answers the question "
            f"with its own negation")

    for inside_word in (
        "is the all\u00adhands meeting cancelled",
        "is the comp\u00adany policy archived",
    ):
        got = detect_state_question(inside_word)
        assert got.population is not None, (
            f"{inside_word!r} keeps the relevance read — a zero-width character "
            f"inside a word is not a clause boundary, and refusing it is the "
            f"`0 rows` fallthrough in another spelling")


def test_the_dash_guard_splits_only_a_predicate_shaped_tail():
    """The guarded token splits at `-<stop>` ONLY where the PREDICATE follows.

    ⛔ THIS PIN USED TO ASSERT THE OPPOSITE, and moving it is the point. The first cut
    of the guard split the token at EVERY `-<stop>`, so `is the state-of-the-art plan
    archived`, `is the love-of-my-life plan archived` and `is the once-a-year report
    archived` kept the relevance read — disclosed as residual #14. The
    predicate-anchored guard (cycle-7, P2) closed that cost, and those three now ROUTE
    (:data:`DASH_JOINED_COMPOUND_FORMERLY_REFUSED`), so renewing them here would pin a
    behaviour the module no longer has — measured red at `1f9dfd0452`, which is why
    this test was rewritten rather than left in place.

    What still keeps the relevance read is the class whose tail IS predicate-shaped —
    the `of`-complement and the futurity frame
    (:data:`DASH_JOINED_COMPOUND_STILL_REFUSED`). A later round that closes THAT class
    must move this pin, the table and the module's residual list together, which is
    what it exists to force. The positives at the end are the reason the fix could not
    simply drop `-` from the token class.
    """
    from tortoise.state_intent import detect_state_question

    for refused in DASH_JOINED_COMPOUND_STILL_REFUSED:
        got = detect_state_question(refused)
        assert got.population is None, (
            f"{refused!r} now routes to {got.population!r} (shape {got.shape!r}) — "
            f"that CLOSES the residue of residual #14, which is fine, but it is not a "
            f"silent change: re-measure that the refinement does not re-open "
            f"`is the plan—not—really cancelled` / `is the plan—which was archived` "
            f"to the CANCELLED/ENDED population, then update "
            f"`tortoise/state_intent.py`'s residual list and this table together")

    for routed in (
        "is the all-hands meeting cancelled",
        "is the go-to-market plan archived",
        "is the up-to-date report archived",
        "is the point-to-point integration archived",
    ):
        got = detect_state_question(routed)
        assert got.population is not None, (
            f"{routed!r} keeps the relevance read — its segments are not stop "
            f"words, so the guarded token must not refuse it")


# ══════════════════════════════════════════════════════════════════════════════
# Acceptance 3 — A CALLER READING ONLY THE SERVED DESCRIPTION CAN PREDICT IT
# ══════════════════════════════════════════════════════════════════════════════
#
# #14033's third acceptance item is a REACHABILITY requirement, and the shape of
# the failure it exists to catch is on the record: the closed re-cut of #14140
# added the routing block to `tortoise_search.__doc__`, and FastMCP never serves a
# docstring when `ToolDefinition.description` is supplied — so the note reached NO
# caller while a test that read the docstring passed. The pins below therefore read
# the SERVED string, and they parse its rows rather than counting characters: a row
# that goes stale reds here instead of quietly misleading a caller.

#: The two headings `ROUTING_NOTE` is allowed to be written with. The note is a
#: SERVED contract, so its own format is pinned rather than left to prose taste.
_ROUTE_HEADING = "ROUTES"
_DECLINE_HEADING = "DOES NOT ROUTE"


def _routing_rows(note: str) -> tuple[list[str], list[str]]:
    """Parse ``ROUTING_NOTE`` into (routes, does-not-route) question rows.

    A row is the note's own spelling — four spaces, then a backticked question.
    A row's PARENTHETICAL continuation (the next line, indented, not backticked and
    starting with ``(``) belongs to it and is skipped; a blank line closes the
    section, so prose can follow a section without being read as rows.
    """
    routes: list[str] = []
    declined: list[str] = []
    section: str | None = None
    for line in note.splitlines():
        if _DECLINE_HEADING in line:
            section = "declined"
            continue
        if f"{_ROUTE_HEADING} —" in line or f"{_ROUTE_HEADING} -" in line:
            section = "routes"
            continue
        row = re.match(r"^\s{4}`([^`]+)`", line)
        if row is not None and section is not None:
            (routes if section == "routes" else declined).append(row.group(1))
        elif line.strip():
            if line.strip().startswith("("):
                continue          # a row's own continuation
            section = None        # anything else ENDS the row block, never joins it
        else:
            section = None
    return routes, declined


def test_the_served_description_predicts_every_row_of_the_issue_table():
    """The note's rows ARE the behaviour — parsed and re-measured, not trusted.

    #14033's six measured phrasings must each be predictable from the served text
    alone, so the note states a status per phrasing and this test holds each status
    against the real detector. A phrasing whose routing changes without the note
    moving reds here, which is the direction the defect class actually fails.
    """
    from tortoise.state_intent import ENDED, ROUTING_NOTE, detect_state_question

    routes, declined = _routing_rows(ROUTING_NOTE)
    assert len(routes) == 4, f"the ROUTES block parsed to {routes!r} — the issue's " \
        "table names four phrasings this read serves (three behaviours, one of them " \
        "two spellings of the same shape); a parser or format change must keep the " \
        "rows machine-readable or this pin stops being a contract"
    assert len(declined) == 2, f"the DOES NOT ROUTE block parsed to {declined!r}"

    for question in routes:
        got = detect_state_question(question)
        assert got.population == ENDED, (
            f"the served description lists {question!r} under {_ROUTE_HEADING}, but "
            f"the detector answers {got.population!r} (shape {got.shape!r}) — the "
            f"note now promises a route that does not exist (#14033 acceptance 3)")

    for question in declined:
        got = detect_state_question(question)
        assert got.population is None, (
            f"the served description lists {question!r} under {_DECLINE_HEADING}, but "
            f"the detector routes it to {got.population!r} (shape {got.shape!r}) — "
            f"the note now denies a route that DOES exist, which sends the caller "
            f"away from an answer they could have had")

    # …and the note is the ISSUE's own table, not a re-collected sample: the four
    # rows the issue measured as misses-or-hits by name are all in it.
    for named in (
        "has anything we relied on been withdrawn",
        "what ended",
        "what has ended recently",
        "is the onboarding flow retired?",
        "list what we retired",
        "which of our withdrawn claims affected pricing",
    ):
        assert named in routes + declined, (
            f"#14033's table names {named!r} and the served note does not — the "
            f"caller cannot predict a phrasing the note does not list")


def test_the_note_leaves_the_description_and_stays_reachable_from_the_published_path():
    """The guidance must still REACH a caller — but no longer on every call (#15521).

    What changed and why, so this pin is not re-widened by a reader who only sees the
    assertions: the state-question note was served in the live door's description, where
    it cost ~832 of that door's ~1,019 tokens on EVERY call — a per-call cost for text a
    caller reads once. Measured 2026-12-08 at `origin/main` `261feb04116f`: the door's
    description was 4,077 chars and the whole 28-tool surface's descriptions were
    ~5,256 tokens. So the how-to moved to `state_intent.ROUTING_DOC` (a repo page the
    shipped `how-to-use-tortoise` skill links to) and the description carries
    `ROUTING_POINTER` instead: which wordings route, and that an empty reply is not
    evidence.

    Three ways this pin can fail, all of them the same defect from a different side:

    * the description stops carrying the pointer, so a caller cannot learn that a
      declined state question is not an empty graph;
    * the note is served NOWHERE — a move that deleted the guidance rather than
      relocating it;
    * the pointer names a page that does not carry the note, or a skill that does not
      link the page — a dangling pointer, which is worse than the verbose version;
    * the pointer names the page in a form its reader cannot RESOLVE — a repo-relative
      path handed to an MCP caller with no checkout (#15563 review P2), which leaves the
      text technically present and practically unreachable.

    ⛔ The BUDGET is now the #15521 target (≤250 tokens = ≤1,000 chars at chars/4), not
    the 4,096 client cutoff: the cost is paid per call, so the number is a product
    number, not a formatting preference — and the pin is the number the issue states,
    not a looser round figure around it, so it cannot drift 6 tokens upward unnoticed.
    """
    from pathlib import Path

    from tortoise.state_intent import (
        ROUTING_DOC,
        ROUTING_NOTE,
        ROUTING_POINTER,
        ROUTING_URL,
    )
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

    live = {t.name: t for t in TOOL_REGISTRY}
    retired = {t.name: t for t in RETIRED_TOOL_REGISTRY}
    assert "tortoise_search_knowledge" in live, (
        "the live search door moved — this pin, the served pointer's own text and "
        "`ROUTING_DOC` all name it")
    assert "tortoise_search" in retired, (
        "`tortoise_search` is live again — then the pointer belongs on it too (it is "
        "the door this issue's measurements were taken through)")

    served = live["tortoise_search_knowledge"].description
    assert ROUTING_POINTER.strip() in served, (
        "the served description no longer carries `ROUTING_POINTER`, so a caller "
        "cannot tell a DECLINED state question from 'nothing has ended' — the "
        "misread #14033 exists to prevent")
    assert ROUTING_NOTE.strip() not in served, (
        "the state-question note is back in the served description (#15521): it is "
        "how-to, it is ~830 tokens, and a description is read on every call — move "
        "it to `ROUTING_DOC` and keep the pointer")
    assert ROUTING_DOC in served, (
        f"the description does not name {ROUTING_DOC!r} — the pointer has to say "
        "where the wordings live or it is an unexplained warning")
    # ⛔ AND IT HAS TO BE THE RESOLVABLE FORM (#15563 review P2). A repo-relative path
    # tells an MCP caller — who has no checkout to resolve it against, and may not have
    # the skill installed — nothing they can act on; the absolute address does. The
    # description is where they meet the guidance, so the address belongs here.
    assert ROUTING_URL in served, (
        f"the description does not carry the absolute address {ROUTING_URL!r} — a "
        "repo-relative path is unresolvable for the MCP caller who reads this "
        "description, which is exactly the caller the pointer exists for")
    assert ROUTING_URL.startswith("https://") and ROUTING_DOC in ROUTING_URL, (
        f"`ROUTING_URL` ({ROUTING_URL!r}) is not an absolute URL for "
        f"{ROUTING_DOC!r} — the pointer is back to a spelling only an insider resolves")
    assert len(served) <= 1000, (
        f"the served description is {len(served)} chars (~{len(served) / 4:.1f} tokens) "
        "and the #15521 target is ≤250 tokens, which at chars/4 is ≤1,000 chars — the "
        "pin is the claim, not a looser round number around it")

    # ⛔ The MOVE, not a deletion: the page the description names must carry the note,
    # whitespace-normalised (the page is markdown; the constant is a python string).
    root = Path(__file__).resolve().parents[1]
    page = root / ROUTING_DOC
    assert page.is_file(), (
        f"`ROUTING_DOC` points at {ROUTING_DOC!r} and no such file is in the tree — "
        "a served pointer to a missing page is worse than the prose it replaced")
    page_text = " ".join(page.read_text(encoding="utf-8").split())
    assert " ".join(ROUTING_NOTE.split()) in page_text, (
        f"{ROUTING_DOC} does not publish `ROUTING_NOTE` — the guidance was "
        "relocated from the description to a page that does not hold it")

    # ⛔ And the SKILL must link that page (not copy it): this is the reachability
    # half. The served copy is a pinned mirror of
    # `daniel-ospina/tortoise-skills-and-integrations`, so a red here means the
    # upstream skill was re-cut without the link, or the link was removed.
    skill = (root / "website/apps/dashboard/public/skills/how-to-use-tortoise"
             / "SKILL.md")
    assert skill.is_file(), (
        "the served `how-to-use-tortoise` copy is gone — re-derive this pin rather "
        "than dropping it: it is the only path the guidance reaches an agent by")
    assert ROUTING_DOC in skill.read_text(encoding="utf-8"), (
        f"the shipped how-to-use-tortoise skill does not link {ROUTING_DOC!r}, so the "
        "guidance #15521 moved off the description is reachable from nothing an "
        "agent loads")
    # ⛔ The SAME ADDRESS, not merely the same path (#15563 review P2): the pointer on the
    # surface and the link in the skill are one destination spelled once, so a moved page
    # cannot leave the surface sending callers somewhere the skill no longer points.
    assert ROUTING_URL in skill.read_text(encoding="utf-8"), (
        f"the served skill does not link {ROUTING_URL!r} — the address the description "
        "names and the address the skill links have drifted apart")


    # The live door's default mode reaches the state router. Without this the note
    # would describe a route the serving tool never takes.
    #
    # ⛔ TWO HALVES, because ONE whole-method substring is not a pin (#14780 review):
    # `_tortoise_fts_query` occurs in the `mode == "hybrid"` arm, so
    # `assert "_tortoise_fts_query" in inspect.getsource(search_knowledge)` stayed
    # GREEN when the DEFAULT was mutated to `mode: str = "full_text"` (measured: the
    # whole file stayed green) — the note would be served on a door whose default
    # never reaches the router. So the default is read from the SIGNATURE, and the
    # forward is looked for INSIDE the hybrid arm's own slice, never anywhere in the
    # method.
    import inspect

    from tortoise.sdk import TortoiseSDK

    default_mode = inspect.signature(
        TortoiseSDK.search_knowledge).parameters["mode"].default
    assert default_mode == "hybrid", (
        f"`search_knowledge`'s default mode is {default_mode!r}, so a caller who takes "
        "the documented default never reaches the state router — the served note "
        "would predict a route the default door does not take")

    body = inspect.getsource(TortoiseSDK.search_knowledge)
    _arm_marker = 'if mode == "hybrid":'
    _next_arm = 'if mode == "full_text":'
    assert body.count(_arm_marker) == 1 and body.count(_next_arm) == 1, (
        "`search_knowledge`'s mode dispatch no longer has the ONE-of-each shape this "
        f"pin slices ({_arm_marker!r} x{body.count(_arm_marker)}, {_next_arm!r} "
        f"x{body.count(_next_arm)}) — a duplicated marker makes the slice ambiguous, "
        "so re-derive the hybrid arm's boundary rather than dropping the check")
    hybrid_arm = body.split(_arm_marker, 1)[1].split(_next_arm, 1)[0]
    assert "_tortoise_fts_query" in hybrid_arm, (
        "`search_knowledge`'s hybrid arm no longer forwards to `_tortoise_fts_query`, "
        "which is where `detect_state_question` is consulted — the served note would "
        "then promise the ended population on a door that cannot serve it")


#: The note's own spelling of a payload key set: `{a, b, c}`. Read as a contract, so a
#: key the note advertises and no payload carries (or the reverse) reds.
_NOTE_KEY_GROUP = re.compile(r"\{([a-z_, ]+)\}")


def _note_key_groups(note: str) -> list[tuple[str, ...]]:
    """Parse ``ROUTING_NOTE``'s payload-key groups into sorted key tuples."""
    return [tuple(sorted(k.strip() for k in group.split(",") if k.strip()))
            for group in _NOTE_KEY_GROUP.findall(note)]


def test_the_served_report_contract_names_exactly_the_payloads_keys():
    """The note's field list IS the payload — per arm, not as a union.

    #14780 review, finding 2(a): the note advertised `{routed, population, cue,
    reason, hint}` as THE report, while a ROUTED read carries `{routed, population,
    shape, cue}` — so a customer writing `body["state_question"]["reason"]` against
    the served text got a `KeyError` on the successful case, and `shape` \u2014 the
    one field that says WHICH shape fired \u2014 was served nowhere. A union check would
    have passed that text; the per-arm split is the contract, so it is what is read.
    """
    from tortoise.state_intent import (
        ENDED,
        ROUTING_NOTE,
        StateQuestion,
        missed_route_payload,
        routed_payload,
    )

    routed = set(routed_payload(StateQuestion(ENDED, "wh_whole_question", "what ended")))
    declined = set(missed_route_payload("ended", "shape"))
    assert _note_key_groups(ROUTING_NOTE) == [
        tuple(sorted(routed & declined)),
        tuple(sorted(routed - declined)),
        tuple(sorted(declined - routed)),
    ], (
        "the served note's key groups are not the payloads' own keys, arm by arm — "
        f"routed={sorted(routed)}, declined={sorted(declined)}, "
        f"note={_note_key_groups(ROUTING_NOTE)}. A caller codes against this text: "
        "a key named here that no payload carries is a KeyError, and a key a "
        "payload carries but the note omits is a field nobody can find")


def test_the_served_note_describes_cue_on_both_arms():
    """`cue` is the wording that was seen \u2014 and its value differs per arm.

    #14780 review, finding 2(b): the note said "the cue is the question's own
    PREDICATE, never an ending word that happens to sit near a wh-word", and the
    SAME change ships `state_cue()`, whose whole job is to fire on exactly such an
    ending word and whose result becomes the payload's `cue`. Pinned on the row the
    note itself files under DOES NOT ROUTE, so the two readings cannot drift apart.

    #14780 review, cycle 2 finding 1: that fix over-corrected \u2014 it said `cue` is
    "the ending word that was SEEN" for EVERY payload, while a ROUTED read
    publishes the whole matched question (`detect_state_question` returns
    `m.group(0)`). A caller encoding `cue in ENDING_WORDS` from that served
    sentence reads False on every routed read.

    \u26d4 WHAT THIS ROW DOES AND DOES NOT PROVE (#14780 review, cycle 3 finding 4).
    It measures the PAYLOAD BUILDERS \u2014 which string each shape emits \u2014 and it
    pins the note's sentences. It does NOT prove which string the READ passes to
    them: a builder handed an argument by the test cannot see a call site that
    passes something else, which is how the family clause was wrong while this
    row was green. That half is pinned on the read itself, in
    `tests/test_13557_13558_reachable_reads.py`
    (`test_a_family_decline_reports_the_question_as_its_cue`,
    `test_a_kind_filter_with_no_commitment_kind_does_not_publish_a_route`).
    """
    from tortoise.state_intent import (
        ENDED,
        ROUTING_NOTE,
        detect_state_question,
        missed_route_payload,
        routed_payload,
        state_cue,
    )

    attributive = "which archived report has the Q3 numbers"
    assert detect_state_question(attributive).population is None
    cue = state_cue(attributive)
    assert cue == "archived", (
        "the attributive row is the note's own example: the ending word MODIFIES "
        "`report` and is not the predicate (`has the Q3 numbers`)")
    report = missed_route_payload(cue, "shape")
    assert report["cue"] == "archived", (
        "the payload's `cue` is the ending word that was seen, so the note's "
        "description of the field has to be that \u2014 not the predicate")

    # The ROUTED arm, measured against the builder the read itself uses: `cue`
    # there is the whole matched question, NOT a single ending word.
    routed_question = "what ended"
    routed = routed_payload(detect_state_question(routed_question))
    assert routed["cue"] == routed_question, (
        "a routed read publishes the matched question as `cue`, so a note that "
        "calls it an ending word is false on the arm that matters most")

    # The FAMILY-declined arm, measured the way the read builds it (#14780
    # review, cycle 3 finding 2): the read passes `_state_q.cue` — the matched
    # QUESTION — on a `reason: family` decline, so a note calling every decline's
    # `cue` an ending word is false on exactly the arm this PR added. This row
    # exists because the docstring above claimed BOTH arms were measured while
    # only the routed one and the `shape` decline were.
    family_question = "is the onboarding flow retired?"
    family_shape = detect_state_question(family_question)
    assert family_shape.population == ENDED, (
        "the family row must be a question a shape DOES fire on")
    assert state_cue(family_question) == "retired", (
        "the row is only meaningful while the ending word and the matched "
        "question differ")
    family = missed_route_payload(family_shape.cue or "", "family", ENDED)
    assert family["cue"] == family_question, (
        "a `family` decline publishes the matched question as `cue`, so the note "
        "cannot call it an ending word on that arm")

    served = " ".join(ROUTING_NOTE.split())
    assert "`cue` is the wording that was SEEN and selected the population" in served, (
        "the served note does not say what `cue` carries")
    assert "the matched question on a ROUTED read AND on a `reason: family` decline" in served, (
        "the note must say that `cue` is the matched question on both arms that "
        "carry one (routed, and the family decline)")
    assert "the ending word only on a `reason: shape` decline" in served, (
        "the note must scope the ending-word form to the `shape` decline, the only "
        "arm that publishes it")
    assert "NOT proof that the route fired" in served, (
        "the note must keep saying a `cue` is not proof the route fired")
    assert "the cue is the question's own PREDICATE" not in served, (
        "the note again claims `cue` is the PREDICATE, which the shipped payload "
        "contradicts on `which archived report has the Q3 numbers` (cue=archived, "
        "predicate=`has the Q3 numbers`) \u2014 routing needs the predicate; the "
        "FIELD carries the word seen")


# ══════════════════════════════════════════════════════════════════════════════
# Acceptance 4 — A NON-FIRING STATE CUE IS DISTINGUISHABLE FROM AN EMPTY ANSWER
# ══════════════════════════════════════════════════════════════════════════════
#
# The read path's report rides `_tortoise_fts_query`'s private sink and the hosted
# `GET /v1/search` body (the MCP row list has no field to carry it, and the served
# note says so). What is pinned HERE is the half that is pure: the signal fires
# exactly where a cue was seen, the payload is a closed vocabulary, and neither can
# change what the read returns.

#: State questions the SHAPES decline and a cue must therefore report. Every one is
#: a phrasing from this issue's thread or its table, measured against the detector.
CUED_BUT_NOT_ROUTED = [
    "what has ended recently",                          # the deferral (adverb tail)
    "what was retired this quarter",                    # an appended WINDOW
    "which of our withdrawn claims affected pricing",   # attributive participle
    "which archived report has the Q3 numbers",         # attributive, pinned row
    "has the onboarding flow been retired?",            # present-perfect yes/no
    "what has legal archived",                         # third-party subject
    "is our plan retired this quarter",                  # determiner-led qualifier
    # ⛔ THE BREADTH THE SHAPE ACTUALLY HAS (#14780 review, cycle 2). `which_predicate`'s
    # head slot is ONE `[a-z]+` token (`state_intent.py`), so a multi-word head, a
    # dash-joined one and a NON-ASCII one all keep the relevance read while the cue
    # still fires. Listed here rather than left untested, because the served sentence
    # that promises the `which <records> were <ending word>` route has to state that
    # breadth (a single-word ASCII head noun) or it overpromises: each row below is a
    # phrasing a caller could reasonably expect that route to answer.
    "which all-hands meetings were cancelled",           # dash-joined, multi-word head
    "which caf\u00e9 plans were archived",                # non-ASCII head + two words
    "which r\u00e9sum\u00e9s were archived",              # non-ASCII head
]

#: Statements and non-questions. A cue word inside one of these is a NOTE about an
#: ending, not a question about state — the property the first cut of the whole
#: feature lost, and the reason the signal has a frame at all. The last row is the
#: BARE-VERB boundary the module's precision contract draws: `archive` is not an
#: ended STATE, it is what a policy DOES, so it raises no cue (the same reason the
#: shapes matched only participles after the round-1 P0).
NOT_A_QUESTION = [
    "the meeting was cancelled",
    "legal retracted the claim yesterday",
    "pricing decision Q3 Q4",
    "launch event",
    "do we archive customer emails",
]


def test_a_state_cue_that_does_not_fire_is_reported_not_silent():
    """The signal fires on what the shapes refuse, and only inside a question frame."""
    from tortoise.state_intent import detect_state_question, state_cue

    for question in CUED_BUT_NOT_ROUTED:
        got = detect_state_question(question)
        assert got.population is None, (
            f"{question!r} now ROUTES to {got.population!r} — good, but then it "
            f"belongs in `ROUTING_NOTE`'s ROUTES block and in this list's sibling, "
            f"not here: a routing change and the served note move together")
        cue = state_cue(question)
        assert cue, (
            f"{question!r} is a state question the relevance read answers silently: "
            f"no shape applied AND no cue was reported, which is exactly the outcome "
            f"#14033 acceptance 4 forbids — an empty result here is indistinguishable "
            f"from an honest 'nothing has ended'")

    for statement in NOT_A_QUESTION:
        assert state_cue(statement) is None, (
            f"{statement!r} is not a question about state, so it must not raise a cue "
            f"— a notice on every note that mentions an ending would be noise, and "
            f"noise is how a caller learns to ignore the real one")


def test_the_cue_is_a_signal_not_a_router():
    """The cue is WIDER than the shapes on purpose, and cannot select a population.

    `which features are deprecated in v3` is a content lookup the module pins as
    NOT SELECTED; it carries the cue. That is the correct pair — the read owes the
    caller a sentence saying no population was served, and owes it no different
    rows. A later round that "fixed" the cue into a router would re-open the whole
    hijack class this feature spent its precision rounds removing.
    """
    from tortoise.state_intent import detect_state_question, state_cue

    for content_question in (
        "which features are deprecated in v3",
        "have any customers cancelled this month",
        "which claims were retracted by legal",
    ):
        assert state_cue(content_question), (
            f"{content_question!r} carries an ending cue (it names one) — the notice "
            f"is what tells the caller the population was NOT served")
        assert detect_state_question(content_question).population is None, (
            f"{content_question!r} must keep the relevance read: it is one of the "
            f"four content questions #14033 pins, and only the notice may change")


def test_the_report_is_a_closed_vocabulary():
    """`reason` is a recorded term, and a routed read says so.

    A caller branches on `reason`, so an unrecorded value is the same defect as a
    fifth read-status term: a documented enum whose members a caller cannot know.
    The construction-time refusal is what keeps it closed, rather than a docstring.
    """
    from tortoise.state_intent import (
        COMMITMENTS,
        ENDED,
        MISSED_ROUTE_COMMITMENTS_HINT,
        MISSED_ROUTE_FAMILY_HINT,
        MISSED_ROUTE_HINT,
        MISSED_ROUTE_REASONS,
        StateQuestion,
        missed_route_payload,
        routed_payload,
    )

    assert MISSED_ROUTE_REASONS == ("shape", "family")

    shape_addressed = missed_route_payload("retired", "shape")
    assert shape_addressed["routed"] is False
    assert shape_addressed["population"] is None
    assert shape_addressed["cue"] == "retired"
    assert shape_addressed["hint"] == MISSED_ROUTE_HINT

    family_addressed = missed_route_payload("retired", "family")
    assert family_addressed["routed"] is False
    assert family_addressed["population"] == ENDED, (
        "a FAMILY refusal means a shape DID fire on a family the ended population "
        "does not exist for — reporting `population: None` would misdescribe the "
        "question the caller asked")
    assert family_addressed["hint"] == MISSED_ROUTE_FAMILY_HINT
    assert family_addressed["hint"] != MISSED_ROUTE_HINT, (
        "the two reasons exist because the REMEDY differs: 'ask a recognised form' "
        "is a runaround for a caller whose recognised question the family refused")

    # ⛔ THE SECOND FAMILY REFUSAL (#14780 review, finding 1). The commitment
    # kinds are Object kinds, so a point/event/subject read declines a commitment
    # shape it DID recognise. Defaulting that to ENDED would tell the caller the
    # wrong population was refused, and reusing the ended hint would tell them to
    # pick a family with a lifecycle — which is not the remedy here.
    commitments_refused = missed_route_payload("our commitments", "family", COMMITMENTS)
    assert commitments_refused["routed"] is False
    assert commitments_refused["population"] == COMMITMENTS, (
        "the commitments arm's decline must name the population IT refused")
    assert commitments_refused["reason"] == "family"
    assert commitments_refused["hint"] == MISSED_ROUTE_COMMITMENTS_HINT
    assert commitments_refused["hint"] not in (MISSED_ROUTE_HINT,
                                               MISSED_ROUTE_FAMILY_HINT), (
        "each refusal carries its OWN remedy: this one is entity_type='object', "
        "not 'ask a recognised form' and not 'pick a family with a lifecycle'")

    # A 'shape' decline refused no population, so one passed beside it is refused
    # rather than silently dropped (a field that can be ignored ships the caller a
    # `population` the read never considered).
    with pytest.raises(ValueError):
        missed_route_payload("retired", "shape", COMMITMENTS)

    with pytest.raises(ValueError):
        missed_route_payload("retired", "adverb")

    routed = routed_payload(StateQuestion(ENDED, "wh_whole_question", "what ended"))
    assert routed["routed"] is True
    assert routed["population"] == ENDED
    assert routed["shape"] == "wh_whole_question"
    assert "hint" not in routed, (
        "a routed read needs no remedy — a hint there would read as a problem")


def test_each_hint_spells_the_same_commitment_kinds_the_population_reads():
    """The remedy's kind list is the POPULATION's — pinned, never re-typed.

    Both served remedies spell the four commitment kinds out in prose, while
    ``tortoise/commitments.py``'s ``COMMITMENT_OBJECT_KINDS`` is the list the read
    actually enumerates. Nothing linked them, so adding a fifth kind would leave
    both remedies silently incomplete: the caller is told to re-read with a kind
    list that omits the population's own member, and the notice is a wrong answer
    with a citation.

    ⛔ The pin lives HERE, in the test, and not in ``state_intent``: that module is
    stdlib-only by design (pure text, no model, no graph), so importing the
    population module from it to share one tuple would couple the detector to the
    read it routes to. A test may import both.
    """
    from tortoise.commitments import COMMITMENT_OBJECT_KINDS
    from tortoise.state_intent import (
        MISSED_ROUTE_COMMITMENTS_HINT,
        MISSED_ROUTE_KIND_HINT,
    )

    assert COMMITMENT_OBJECT_KINDS, "the population's kind list is empty"
    for kind in COMMITMENT_OBJECT_KINDS:
        for label, hint in (
            ("MISSED_ROUTE_COMMITMENTS_HINT", MISSED_ROUTE_COMMITMENTS_HINT),
            ("MISSED_ROUTE_KIND_HINT", MISSED_ROUTE_KIND_HINT),
        ):
            assert kind in hint, (
                f"{kind!r} is one of the population's commitment kinds "
                f"(`commitments.COMMITMENT_OBJECT_KINDS`) and {label} does not name "
                "it — either the kind was added to the population and one served "
                "remedy was left behind, or the remedy's list drifted from it")

    # ⛔ AND THE OTHER DIRECTION, so the pin is an EQUALITY rather than a ⊇
    # (#14780 review, cycle 2). The loop above stays green when a kind is DROPPED
    # from `COMMITMENT_OBJECT_KINDS` while both remedies still spell it — a remedy
    # then advertises a kind the population no longer reads, which is the same
    # wrong answer with a citation in the other direction. Each hint states its own
    # set in its own sentence, so the set is read from the served string.
    for label, hint, shape in (
        ("MISSED_ROUTE_COMMITMENTS_HINT", MISSED_ROUTE_COMMITMENTS_HINT,
         r"set to one of ([a-z/]+) through"),
        ("MISSED_ROUTE_KIND_HINT", MISSED_ROUTE_KIND_HINT,
         r"named ([a-z]+(?:, [a-z]+)*(?: and [a-z]+)?):"),
    ):
        found = re.search(shape, hint)
        assert found, (
            f"{label} no longer spells its kind list in the sentence this pin reads "
            f"({shape!r}) — re-derive the shape from the served text rather than "
            "dropping the equality half of this pin")
        named = {part.strip() for part in re.split(r"[/,]| and ", found.group(1))
                 if part.strip()}
        assert named == set(COMMITMENT_OBJECT_KINDS), (
            f"{label} names {sorted(named)} and the population reads "
            f"{sorted(COMMITMENT_OBJECT_KINDS)} — the two are ONE list: a kind the "
            "hint advertises and the read does not serve (or the reverse) is a wrong "
            "answer with a citation, in whichever direction the drift runs")


def test_the_commitments_remedy_names_a_door_that_actually_resolves():
    """A remedy that names a name the caller cannot call is the same defect as no remedy.

    #14780 review, cycle 3: the first fix for the hosted-route half said "re-read
    with entity_type='object' through `tortoise_search_knowledge` or the SDK's
    `tortoise_fts_query`" — and `tortoise_fts_query` is in
    `tortoise.sdk_retired.REMOVED_SDK_METHODS` with an EMPTY destination tuple, so
    following the second half raises a bare `AttributeError` while the notice says
    the door exists. The hint is served text on the ONE publishing channel, so a
    dead door there is worse than a missing one: the caller is told the route out.

    Pinned as a PROPERTY (every `the SDK's `X`` the hint names must resolve on
    `TortoiseSDK` and must take `entity_type`), not as a name, so the next rewrite
    cannot swap one dead door for another.
    """
    import inspect
    import re

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import MISSED_ROUTE_COMMITMENTS_HINT
    from tortoise.tool_registry import TOOL_REGISTRY

    named = re.findall(r"SDK's `([A-Za-z_][A-Za-z0-9_]*)", MISSED_ROUTE_COMMITMENTS_HINT)
    assert named == ["search_knowledge"], (
        f"the hint names SDK door(s) {named}; each one is a promise the caller will "
        "act on, so the list is pinned rather than free-form")
    door = getattr(TortoiseSDK, named[0], None)
    assert callable(door), (
        f"the hint names `TortoiseSDK.{named[0]}` but it does not resolve — a REMOVED "
        "or renamed method is the #4282 retirement class, and a remedy may not point "
        "at one")
    assert "entity_type" in inspect.signature(door).parameters, (
        "the hint's whole remedy is `entity_type='object'`, so the door it names must "
        "accept that argument")
    assert "tortoise_fts_query" not in MISSED_ROUTE_COMMITMENTS_HINT, (
        "`tortoise_fts_query` is a REMOVED public SDK method (it sits in "
        "sdk_retired.REMOVED_SDK_METHODS with an empty destination) — naming it is "
        "the dead-door defect this test exists to stop")
    assert any(t.name == "tortoise_search_knowledge" for t in TOOL_REGISTRY), (
        "the MCP half of the remedy must be a registered tool too")


def test_the_hosted_search_response_carries_the_report(monkeypatch):
    """The customer-facing channel: `GET /v1/search` publishes `state_question`.

    ⛔ Hermetic on purpose — no docker, no graph. The route's own dependencies are
    stubbed (a fake SDK whose read writes the sink exactly as the real one does),
    because what is pinned here is the PASS-THROUGH: the route must thread its sink
    into the read and publish what came back. Without this the payload would reach
    the SDK and stop there, which is the shape of the failure this whole item is
    about — a report nobody can read is the silence again, one layer up.
    """
    import asyncio

    from tortoise import hosted_api as ha
    from tortoise.state_intent import MISSED_ROUTE_HINT, missed_route_payload
    from tortoise.truncation import mark_truncation

    class _FakeSDK:
        """Answers `what has ended recently` the way the real read does: rows, the
        completeness marker every read must record, and a report saying the state
        route declined."""

        def __init__(self):
            self.seen: dict | None = None

        def _tortoise_fts_query(self, q, **kwargs):
            self.seen = kwargs
            sink = kwargs.get("_state_question_out")
            if sink is not None:
                sink["state_question"] = missed_route_payload("ended", "shape")
            mark_truncation(kwargs.get("_truncation_out"), returned=1, candidates=1)
            return [{"id": "p1", "pointKind": "claim", "content": "a row"}]

        def close(self):
            pass

    fake = _FakeSDK()

    async def _fake_sdk_offloaded(org, **kwargs):
        return fake

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_sdk_offloaded)
    monkeypatch.setattr(ha, "_require_scope", lambda *a, **k: None)

    response = asyncio.run(ha.search(q="what has ended recently", limit=10, org={}))

    assert fake.seen is not None, "the route never reached the read"
    assert "_state_question_out" in fake.seen, (
        "the route did not thread the state-question sink into the read, so the "
        "report is computed and thrown away")
    assert response["count"] == 1, "the rows must be unchanged — the field is additive"
    assert response["state_question"] == missed_route_payload("ended", "shape"), (
        "the route received a report from the read and did not publish it")
    assert response["state_question"]["hint"] == MISSED_ROUTE_HINT


def test_the_hosted_search_response_is_unchanged_without_a_state_cue(monkeypatch):
    """An ordinary query's response gains nothing — the additive-only claim.

    This is the byte-identical arm: a caller who never asks about state must not be
    able to observe this feature at all.
    """
    import asyncio

    from tortoise import hosted_api as ha
    from tortoise.truncation import mark_truncation

    class _FakeSDK:
        def _tortoise_fts_query(self, q, **kwargs):
            mark_truncation(kwargs.get("_truncation_out"), returned=0, candidates=0)
            return []

        def close(self):
            pass

    async def _fake_sdk_offloaded(org, **kwargs):
        return _FakeSDK()

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_sdk_offloaded)
    monkeypatch.setattr(ha, "_require_scope", lambda *a, **k: None)

    response = asyncio.run(ha.search(q="launch event", limit=10, org={}))
    assert "state_question" not in response, (
        f"an ordinary content query published {response.get('state_question')!r} — "
        f"the field must ride only a query the state ROUTE engaged or a state cue"
        f" selected — a plain content query is neither")



# ── `scope=` — the caller-named population (owner decision 2026-12-07, #4282) ──
#
# The decision replaced a TAUGHT contract with a NAMED one: `scope="current"`
# | "history" | "all", with an OMISSION meaning today's read. The router stays as a
# safety net, so the default path is unchanged — these tests pin the rules the
# decision states, one per test.
#
# ⛔ THE STUB RETURNS A LIST ON PURPOSE. `hybrid` — the only arm whose PAGE is
# the routed population (`entry_points` and `issue_insight` also reach the router,
# but discard or gate its rows) — returns rows, and `_row_section_envelope` turns a list into a
# `ToolResult`. An earlier cut of these tests returned a DICT from the stub, so the
# uncertainty-line test was GREEN while the note never reached a real `hybrid`
# reply at all (#15563 review, P1, measured end to end). A stub that does not
# produce the shape the arm produces cannot prove anything about that shape.


def _door_with_a_recording_sdk(monkeypatch):
    """Call the LIVE MCP door, capturing what it forwards to the SDK.

    The DOOR is the approved surface, so these tests exercise the handler rather
    than a copy of its mapping. The stub returns the ROWS a `hybrid` read returns
    (a list), so `_row_section_envelope` builds the same `ToolResult` the server
    ships.

    `_transport_mode` is stubbed because `_safe` FAILS CLOSED without it, and
    `_get_org_sdk` because there is no graph here.
    """
    from tortoise import mcp_server as ms

    calls: list[dict] = []

    class _Recording:
        def search_knowledge(self, query, mode, **kwargs):
            calls.append({"query": query, "mode": mode, **kwargs})
            return []

    class _HttpMode:
        def get(self):
            return "http"

    monkeypatch.setattr(ms, "_get_org_sdk", lambda: _Recording())
    monkeypatch.setattr(ms, "_transport_mode", _HttpMode())
    return ms, calls


def _note_of(payload):
    """Read `scopeNote` out of EITHER shape the door produces.

    A rows arm answers a `ToolResult` (the note rides `structured_content`); a
    mapping arm answers a dict (the note rides the mapping). Reading both here is
    what keeps this suite honest about the shape it is asserting.
    """
    if isinstance(payload, dict):
        return payload.get("scopeNote")
    structured = getattr(payload, "structured_content", None)
    if isinstance(structured, dict):
        return structured.get("scopeNote")
    return None


def test_the_scope_default_is_exactly_todays_read(monkeypatch):
    """An OMITTED word forwards `None`, and an explicit `current` forwards `current`.

    The decision's first condition is that an uninformed agent gets today's
    behaviour — and today's behaviour INCLUDES the state router, so the omission
    must not be collapsed to the explicit word: the SDK treats `current` as "the
    live graph, and the ENDED route suppressed" (the LIVE commitments population
    still routes) and `None` as "the read you already get". Sending
    `"current"` for an omission would silently disable the router the default read
    has had since #13557/#13558.
    """
    from tortoise.state_intent import SCOPE_CURRENT

    ms, calls = _door_with_a_recording_sdk(monkeypatch)

    ms.tortoise_search_knowledge(query="launch event", mode="hybrid")
    ms.tortoise_search_knowledge(query="launch event", mode="hybrid",
                                 scope=SCOPE_CURRENT)

    assert calls[0]["scope"] is None, (
        f"an omitted `scope` forwarded {calls[0]['scope']!r}; it must forward None so "
        f"the SDK keeps the default read (router included)")
    assert calls[1]["scope"] == SCOPE_CURRENT, (
        f"an explicit `scope='current'` forwarded {calls[1]['scope']!r}, so the SDK "
        f"cannot tell it apart from an omission and cannot give the live read the "
        f"word advertises")
    assert calls[0]["include_retracted"] is False, (
        "the default call no longer leaves `include_retracted` False")


def _arm_that_records_kwargs(sink: dict):
    """A stand-in for the hybrid arm that RECORDS the kwargs it is handed.

    Typed on purpose: an untyped `.update(` receiver would raise
    `tools/sdk_privatise.py --check`'s ratchet (that walk counts them and reds on
    a rise), and the count is a signal about the SDK's call sites, not a place to
    spend headroom for a four-line stub.
    """

    def _record(**kwargs):
        for name, value in kwargs.items():
            sink[name] = value
        return []

    return _record


def test_the_omitted_scope_translates_to_the_live_population():
    """The DEFAULT's TRANSLATION is the live population, read at the arm (#15582).

    `test_the_scope_default_is_exactly_todays_read` above pins what the DOOR
    FORWARDS (a `scope=` kwarg); `test_history_reaches_the_ended_population` and
    `test_all_includes_both` pin the two NAMED words at the arm. Nothing read the
    kwargs an OMITTED word produces, so a translation that handed the default to
    the ended population — `ended_scope=(scope_word != SCOPE_ALL)` — left all 315
    tests in this file's neighbourhood green while every default hybrid search
    served ended rows. The EFFECT had one indirect grader
    (`test_13036_capstone_v2.py::TestSearchReturnsSeededClaim` reds 2 rows under
    that mutant, measured), but a translation that still serves the live row — the
    `""`/`"   "`/`" CURRENT "` folds narrowing or breaking — reds nothing there, and
    no test read the kwargs at all. That is a wrong answer presented as a true
    one, so it is pinned here rather than argued in a comment: the carve-out in
    `test_15429_search_wire_shape.py::IN_METHOD_APPLICATION` exempts `scope` from
    the forwarding probe on the strength of this file measuring its translation.

    Every NOT-SET spelling is covered — deliberately named as the branch, not counted,
    because a cardinality here has drifted twice. The branch is `sdk.py`'s
    `_scope_given = not (scope is None or (isinstance(scope, str) and not
    scope.strip()))`: the approved default itself (OMITTED), `None` and `""` (the
    `scope is None` and the `not scope.strip()` arms), and the whitespace-only form
    (`"   "`). Each is a separate Python binding that can regress on its own:
    narrowing the branch to `is None:` left `""` raising a hard refusal with the rest
    of the suite green, and dropping `.strip()` refused the whitespace form — both
    green everywhere else (#15582 reviews, P3).

    ⛔ `" CURRENT "` IS NOT A NOT-SET SPELLING (#15583 review, P1): it folds to the
    WORD `current` but it NAMES one, which is a different axis and the one that now
    decides the ended route. It is asserted on its own below.
    """
    from tortoise.sdk import TortoiseSDK

    seen: dict = {}
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = _arm_that_records_kwargs(seen)

    sdk.search_knowledge("launch event", mode="hybrid")  # scope OMITTED

    assert seen.get("ended_scope") is False, (
        f"a hybrid search with `scope` OMITTED reached the arm with "
        f"ended_scope={seen.get('ended_scope')!r} — an OMITTED word keeps today's "
        f"read, and for this non-history query that is the live relevance read, so the "
        f"ended population must not be what it means (#15582)")
    assert seen.get("include_terminal") is False, (
        f"a hybrid search with `scope` OMITTED reached the arm with "
        f"include_terminal={seen.get('include_terminal')!r} — an omission is the "
        f"read an existing caller gets, not the widened `all` one")

    #: Only the NOT-SET spellings: `sdk.py` now declares `scope: str | None = None`,
    #: so an explicit `current` IS distinguishable from an omission — that difference
    #: is what this PR exists to create (`suppress_ended_route`, pinned by
    #: `test_the_scope_default_is_exactly_todays_read` and by the padded case below).
    #: The loop's members are separate bindings the SDK normalises itself, so they CAN
    #: regress (#15582 review P3) — and a regression in them is what it catches.
    #:
    #: ⛔ `" CURRENT "` IS NOT IN THIS LOOP ANY MORE (#15583 review, P1 — measured).
    #: It used to be grouped with the NOT-SET spellings, because it folds to the same
    #: WORD. But "which word" and "did the caller NAME one" are different axes, and the
    #: second one now decides the ENDED route: a padded `" CURRENT "` is a NAMED
    #: `current` after the SDK's `.strip().lower()`, so it suppresses that route
    #: (`suppress_ended_route=True`) while an omission keeps it. Its own assertion
    #: follows, and it is the STRONGER one: the population must still be live.
    for spelling, call in (
        ("explicit None",
         lambda: sdk.search_knowledge("launch event", mode="hybrid", scope=None)),
        ("explicit ''",
         lambda: sdk.search_knowledge("launch event", mode="hybrid", scope="")),
        ("whitespace-only '   '",
         lambda: sdk.search_knowledge("launch event", mode="hybrid", scope="   ")),
    ):
        other: dict = {}
        sdk._tortoise_fts_query = _arm_that_records_kwargs(other)
        call()
        assert other == seen, (
            f"`scope` {spelling} reached the arm as "
            f"(ended_scope={other.get('ended_scope')!r}, "
            f"include_terminal={other.get('include_terminal')!r}) but an OMITTED "
            f"word reached it as (ended_scope={seen.get('ended_scope')!r}, "
            f"include_terminal={seen.get('include_terminal')!r}) — the approved "
            f"default says every not-set spelling is the SAME read")

    padded: dict = {}
    sdk._tortoise_fts_query = _arm_that_records_kwargs(padded)
    sdk.search_knowledge("launch event", mode="hybrid", scope=" CURRENT ")

    assert padded.get("ended_scope") is False, (
        f"a padded `' CURRENT '` reached the arm with "
        f"ended_scope={padded.get('ended_scope')!r} — it is the `current` word, so the "
        f"ended population must not be what it means (#15582)")
    assert padded.get("include_terminal") is False, (
        f"a padded `' CURRENT '` reached the arm with "
        f"include_terminal={padded.get('include_terminal')!r} — `current` is not the "
        f"widened `all` read")
    assert padded.get("suppress_ended_route") is True, (
        f"a padded `' CURRENT '` reached the arm with "
        f"suppress_ended_route={padded.get('suppress_ended_route')!r} — the word was "
        f"NAMED, so the ended route must be suppressed; an omission keeps it (#15583)")
    # ⛔ AND AN OMISSION CARRIES NO WORD AT ALL (#15583 review, P2 — measured): the
    # equality below takes `seen` as its BASE, so on its own it pins only the PADDED
    # value and accepts whatever the omission path produced. Reverting
    # `search_knowledge`'s `if _scope_given else None` moves both sides together and
    # left this whole file green (237 passed), so the one property that line exists to
    # establish has to be asserted where a capture cannot absorb it.
    assert seen.get("_scope_word") is None, (
        f"an OMITTED `scope` reached the arm with "
        f"_scope_word={seen.get('_scope_word')!r} — nobody named a word, so the "
        f"parameter must carry none (`None`, never the resolved `current`); the "
        f"resolved word makes 'named' indistinguishable from 'defaulted'")
    # ⛔ AND NOTHING ELSE MOVED (#15583 review, P2): the three assertions above name the
    # keys this PR intends to differ on; this one keeps the whole-kwarg granularity the
    # not-set spellings still get, so a regression in ANY other forwarded kwarg for the
    # padded spelling still reds here.
    assert padded == {**seen, "suppress_ended_route": True,
                      "_scope_word": "current"}, (
        f"a padded `' CURRENT '` differs from an OMITTED word in more than the two "
        f"keys a NAMED word changes (`suppress_ended_route`, and `_scope_word` \u2014 "
        f"which records the word for a refusal's wording and is `None` on an "
        f"omission): "
        f"{ {k: v for k, v in padded.items() if seen.get(k) != v} !r}")


def test_history_reaches_the_ended_population():
    """`scope="history"` REPLACES the read with the ended population.

    `history` is `ended_scope=True` on the SDK's read. It is NOT the same switch as
    `all`: `ended_scope` replaces the read, `include_terminal` widens it.
    """
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    landed: list[dict] = []
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: landed.append(kw) or []

    sdk.search_knowledge(mode="hybrid", scope=SCOPE_HISTORY)

    assert landed[0].get("ended_scope") is True, (
        f"scope='history' did not select the ended population "
        f"(ended_scope={landed[0].get('ended_scope')!r}) — the word would be accepted "
        f"and dropped")
    assert not landed[0].get("include_terminal"), (
        "scope='history' also set include_terminal — that is the `all` read")


def test_all_includes_both():
    """`scope="all"` is the MIXED case — the live read widened to include ended rows."""
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_ALL

    landed: list[dict] = []
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: landed.append(kw) or []

    sdk.search_knowledge("what ended", mode="hybrid", scope=SCOPE_ALL)

    assert landed[0].get("include_terminal") is True, (
        f"scope='all' did not include the ended rows "
        f"(include_terminal={landed[0].get('include_terminal')!r})")
    assert not landed[0].get("ended_scope"), (
        "scope='all' replaced the read with the ended population instead of widening it")


def test_an_explicit_current_does_not_serve_the_ended_population(monkeypatch):
    """`current` must mean what the served help advertises: the LIVE graph.

    ⛔ `#15563` review, P2, measured: the first cut forwarded `"current"` for both an
    omission and an explicit word, so a caller who named `current` to force a live
    read still received ended rows — silently, while the help said "the live graph".
    An EXPLICIT word now suppresses the ENDED route (and only that one — the LIVE
    commitments population still routes, see
    `test_an_explicit_current_suppresses_the_ended_population_only`).

    ⛔ AND THE ASSERTION IS ON WHICH POPULATION IS SERVED, NOT ON THE KWARG (#15563
    review, P2, then #15583 review, P1). The first cut of THIS test asserted the
    forwarded `suppress_ended_route` flag — but the gate that consumes it lives one
    layer BELOW the stub the test installs, so deleting the gate's condition left both
    halves green. The second cut counted calls to the RECOGNISER; that read red now
    that the flag gates the ENDED arm alone (the LIVE commitments population must still
    route — see `test_an_explicit_current_suppresses_the_ended_population_only`), so
    the sink below is the assertion: what the router REPORTED is what it served.
    """
    from tortoise import state_intent
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import ENDED, StateQuestion

    seen: list[str] = []
    monkeypatch.setattr(state_intent, "detect_state_question",
                        lambda q: seen.append(q) or StateQuestion(ENDED, None, "ended"))

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    question = "has anything we relied on been withdrawn"

    def _report(suppress: bool) -> dict | None:
        sink: dict = {}
        # No graph here — the routing DECISION happens before any read, which is all
        # this test measures, so a downstream failure is expected and irrelevant.
        with contextlib.suppress(Exception):
            sdk._tortoise_fts_query(query=question, entity_type="point",
                                    suppress_ended_route=suppress,
                                    _state_question_out=sink)
        return sink.get("state_question")

    # The pairing is the falsifier: the first call proves the route is wired at all, so
    # a `None` for the second means it was SUPPRESSED rather than never built.
    served = _report(False)
    assert served and served.get("routed") is True, (
        f"an OMITTED `scope` no longer routes the ended population at all, so this "
        f"test's second half cannot speak for the first: {served!r}")
    assert _report(True) is None, (
        "an explicit `scope='current'` still served the ended population, so the "
        "served help's 'the live graph' is false for the caller who named the word")
    assert seen == [question, question], (
        f"the recogniser was consulted {len(seen)} time(s) for two calls — the flag "
        f"must choose which POPULATION is served, not whether the question is read")


def test_the_scope_refusals_are_the_sdks_own_and_fire_before_the_arm(monkeypatch):
    """Each `scope` refusal must be pinned ABOVE the door, not only by it.

    ⛔ `#15563` review, P2, measured: the MCP door refuses `history`+`query` and the
    synonym conflict FIRST, so deleting the matching SDK guard reddened no test — a
    non-MCP caller got no sentence at all, while both sites' comments claimed they
    "render the SAME functions, so they cannot disagree".
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_ALL, SCOPE_HISTORY

    reached: list[dict] = []
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: reached.append(kw) or []

    with pytest.raises(ValueError) as history_refused:
        sdk.search_knowledge("what ended", mode="hybrid", scope=SCOPE_HISTORY)
    assert "scope='all'" in str(history_refused.value), (
        f"the SDK's `history`+`query` refusal does not name the value that does what "
        f"the caller asked: {history_refused.value}")
    assert "omit `query`" in str(history_refused.value).lower(), (
        f"the refusal does not offer the enumeration as the other way out: "
        f"{history_refused.value}")

    # `history` cannot carry a `query` (it is an enumeration), so the conflict is
    # probed on the BARE call — that is the pair whose silent resolution the review
    # measured, and it must be the CONFLICT refusal, not the query one.
    with pytest.raises(ValueError) as conflict_refused:
        sdk.search_knowledge(None, mode="hybrid", scope=SCOPE_HISTORY,
                             include_retracted=True)
    assert "include_retracted" in str(conflict_refused.value), (
        f"the synonym conflict does not name the deprecated argument: "
        f"{conflict_refused.value}")

    assert reached == [], (
        f"a refused call still ran its read ({len(reached)} arm call(s)) — the guard "
        f"fires after the population was resolved instead of before")

    # The synonym alone is STILL served (deprecation window), and it lands on `all`.
    sdk.search_knowledge("launch", mode="hybrid", include_retracted=True)
    assert reached[-1]["include_terminal"] is True and not reached[-1]["ended_scope"], (
        f"`include_retracted=True` no longer forwards as `include_terminal`: "
        f"{reached[-1]}")
    assert SCOPE_ALL == "all"


def test_an_explicit_current_is_served_on_every_arm(monkeypatch):
    """`scope='current'` is the served schema's DEFAULT, so no arm may refuse it.

    ⛔ `#15563` review, P2, measured: the arm guard's not-set default was `None`
    while the schema advertises `"default": "current"`, so every client that
    materialises the advertised default errored on all five non-hybrid arms — calls
    that WORK on `main`. The other two values are still refused there, because
    serving them would answer as if the value had applied.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_CURRENT, SCOPE_HISTORY

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    # Every arm's TERMINAL call, stubbed: what this test measures is the GUARD, so
    # nothing may fail below it (a missing `_proj` would prove only that the read
    # has no graph, not that the value was accepted).
    sdk._list_knowledge = lambda *a, **kw: []
    sdk._search_sessions = lambda *a, **kw: []
    sdk._suggest_entry_points = lambda *a, **kw: []
    sdk._issue_insight = lambda *a, **kw: []
    sdk._query_points_by_tag = lambda *a, **kw: []

    for mode in ("full_text", "tag", "sessions", "entry_points", "issue_insight"):
        extra = {"tag": "launch"} if mode == "tag" else {}
        # `query` itself is an arm argument — passing it to an enumeration arm is a
        # DIFFERENT refusal (#15429) and would mask the one this test measures.
        query = ("launch" if "query" in TortoiseSDK.SEARCH_ARM_ARGUMENTS[mode]
                 else None)
        sdk.search_knowledge(query, mode=mode, scope=SCOPE_CURRENT, **extra)

    # `query=None`: `full_text` does not apply `query` at all, so carrying one here
    # would meet the `scope`-level `history`+`query` sentence instead of the arm
    # guard this assertion names.
    with pytest.raises(ValueError) as refused:
        sdk.search_knowledge(None, mode="full_text", scope=SCOPE_HISTORY)
    assert "cannot be applied on mode" in str(refused.value), (
        f"`history` was served on an arm with no population to read, so the value "
        f"was accepted and dropped: {refused.value}")



def test_history_with_a_query_is_refused_at_the_scope_level(monkeypatch):
    """`history` is an ENUMERATION, so a `query` beside it is refused with its three parts.

    ⛔ `#15563` review, P1, measured: the first cut let this reach the arm, where the
    SDK's `ended_scope` guard refused it with a sentence about `ended_scope` — a
    parameter this door does not expose and which never mentions `scope`. Worse, the
    accompanying notice prescribed `scope='history'` for exactly the query-bearing
    calls that were then refused. The refusal now names the word the caller passed
    and the value that does what they wanted.
    """
    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    refused = ms.tortoise_search_knowledge(
        query="has anything we relied on been withdrawn", scope="history")

    assert not calls, (
        f"the door forwarded `history` + a query to the SDK instead of refusing it: "
        f"{calls!r}")
    message = refused["error"]
    assert "refused" in message and "history" in message, (
        f"the refusal does not say it refused nor name the word: {message!r}")
    assert "'all'" in message and "OMIT `query`" in message, (
        f"the refusal's third part does not name the fix (scope='all', or omit "
        f"query): {message!r}")


def test_an_unknown_scope_is_refused_with_its_three_parts(monkeypatch):
    """#10183 Rule 2: refused, what failed, and what to do — identically on both doors."""
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPES

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    refused = ms.tortoise_search_knowledge(query="launch event", scope="summaries")

    assert not calls, f"the door forwarded an invalid `scope`: {calls!r}"
    message = refused["error"]
    assert "refused" in message, f"the refusal does not say it refused: {message!r}"
    assert "summaries" in message, f"it does not name the value that failed: {message!r}"
    for value in SCOPES:
        assert value in message, (
            f"the refusal does not name `{value}` in its fix: {message!r}")

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: []  # must never be reached
    with pytest.raises(ValueError) as err:
        sdk.search_knowledge("launch event", scope="summaries")
    assert str(err.value) == message, (
        f"the SDK and the MCP door word the same refusal differently:\n"
        f"  door: {message!r}\n  sdk:  {str(err.value)!r}")


def test_the_uncertainty_line_reaches_the_arm_that_routes(monkeypatch):
    """Owner decision, condition 1: "omitting it must never be wrong silently."

    ⛔ THE ASSERTION IS MADE ON THE SHAPE THE SERVER ACTUALLY SHIPS. `hybrid` returns
    rows, so the door answers a `ToolResult` whose `structured_content` carries the
    rows — the first cut gated the note on `isinstance(payload, dict)` and therefore
    never reached this arm at all (measured by a reviewer:
    `hybrid: type=ToolResult note=None`); it fired only on the dict-shaped
    `issue_insight` arm, which reaches the router too (its inner search) — but whose
    own prescription, `scope='all'`, that arm refuses, which is why the note is gated
    on the arm that APPLIES `scope`. This test fails on that cut.
    """
    ms, _calls = _door_with_a_recording_sdk(monkeypatch)
    history_question = "has anything we relied on been withdrawn"

    omitted = ms.tortoise_search_knowledge(query=history_question)
    assert not isinstance(omitted, dict), (
        "the rows arm answered a plain dict — `_row_section_envelope` should have "
        "built a ToolResult, so this test is not exercising the shipped shape")
    note = _note_of(omitted)
    assert note, (
        f"a history-shaped question with `scope` omitted came back with no notice on "
        f"the rows arm: {omitted!r} — the caller is never told the word exists")
    assert "scope" in note and "'all'" in note and "'history'" in note, (
        f"the notice does not name the words that fix it: {note!r}")
    assert "\n" not in note, f"the notice is not ONE line: {note!r}"
    assert "omit `query`" in note, (
        f"the notice offers `history` without saying it cannot carry a query, so it "
        f"prescribes a call the door refuses: {note!r}")

    assert _note_of(ms.tortoise_search_knowledge(
        query=history_question, scope="all")) is None, (
        "the notice fired for an explicit scope='all'")
    # ⛔ `history` + a query never reaches the note at all — the shared refusal
    # returns first — so asserting "no note" for it was VACUOUS (#15583 review, P2,
    # measured: it passed whatever the note gate did). Assert the thing that actually
    # happens instead.
    history_refusal = ms.tortoise_search_knowledge(query=history_question,
                                                   scope="history")
    assert "ENUMERATION of the ended records" in str(history_refusal), (
        f"`scope='history'` beside a query no longer gets the shared sentence, so this "
        f"row no longer describes what a caller sees: {history_refusal!r}")
    assert _note_of(history_refusal) is None, (
        "a refusal carried the history notice")
    # ⛔ `current` IS THE THIRD SPELLING AND IT IS NOT SILENT (#15563 review, P1 —
    # measured): it is the schema's advertised `default`, and naming it SUPPRESSES the
    # ENDED route (the LIVE commitments population still routes, #15583 review P1), so
    # the client that materialises the advertised default holds a different read from an
    # omission's. It gets its own line — asserted in
    # `test_an_explicit_current_says_which_read_it_forced`, which is where the reason
    # for the second sentence lives.

    assert _note_of(ms.tortoise_search_knowledge(query="launch event")) is None, (
        "an ordinary content query carried the history notice")


def test_the_uncertainty_line_appears_only_where_its_remedy_works(monkeypatch):
    """The note names a call, so it may only be sent where that call is SERVED.

    ⛔ `#15563` review, P1, measured: `scope` is applied by ONE arm
    (`SEARCH_ARM_ARGUMENTS`), so on `sessions`/`entry_points`/`issue_insight` nothing
    was routed and there is no ambiguity to report — and the note's own
    prescription (`scope='all'`) is REFUSED there. The reply that told the caller to
    act handed them an error, which is the defect class this feature exists to close.
    This test asserts both halves: no note, and the prescription refused, so a future
    widening of the note reddens here rather than in a customer's reply.
    """
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import ENDED, SCOPE_ALL, detect_state_question

    history_question = "has anything we relied on been withdrawn"
    assert detect_state_question(history_question).population == ENDED, (
        "the probe question is no longer history-shaped, so this test measures "
        "nothing — pick a question the recogniser still routes")

    import pytest

    ms, _calls = _door_with_a_recording_sdk(monkeypatch)
    non_applying = [m for m in ("sessions", "entry_points", "issue_insight")
                    if "scope" not in TortoiseSDK.SEARCH_ARM_ARGUMENTS.get(m, frozenset())]
    assert non_applying, (
        "every arm now applies `scope`, so this test's premise is gone — the note's "
        "arm gate must then be removed rather than left as a dead condition")

    for mode in non_applying:
        query = ("launch" if "query" in TortoiseSDK.SEARCH_ARM_ARGUMENTS[mode]
                 else None)
        payload = ms.tortoise_search_knowledge(query=history_question, mode=mode)
        assert _note_of(payload) is None, (
            f"mode={mode!r} carried the history notice, but that arm does not apply "
            f"`scope` — nothing routed, and the notice's own prescription is refused "
            f"there")
        # The same on the EXPLICIT spelling: the arm gate is about whether `scope` was
        # applied, not about which word was omitted, so a materialised advertised
        # default must not be told to act either (#15563 review, P1).
        assert _note_of(ms.tortoise_search_knowledge(
            query=history_question, mode=mode, scope="current")) is None, (
            f"mode={mode!r} carried the explicit-`current` notice, whose prescription "
            f"(`scope='all'`) that arm REFUSES")
        # ⛔ MEASURED ON THE REAL GUARD, not through the door's stub: the door
        # forwards `scope` and the ARM refuses it, so the stub (which never raises)
        # would read as "served" and silently retire this half.
        real = TortoiseSDK.__new__(TortoiseSDK)
        real._list_knowledge = lambda *a, **kw: []
        real._search_sessions = lambda *a, **kw: []
        real._suggest_entry_points = lambda *a, **kw: []
        real._issue_insight = lambda *a, **kw: []
        with pytest.raises(ValueError) as refused:
            real.search_knowledge(query, mode=mode, scope=SCOPE_ALL)
        assert "cannot be applied on mode" in str(refused.value), (
            f"mode={mode!r} now SERVES `scope='all'`, so this test's premise (the "
            f"notice prescribes a refused call) is gone: {refused.value}")

    # ⛔ AND THE SERVED TEXT MUST SAY SO (#15583 review, P2 — measured): the router runs
    # inside `_tortoise_fts_query`, which the text-reading arms all reach, but `hybrid` is
    # the only arm whose ROWS a routed read is allowed to survive — `entry_points`
    # routes and then drops every row, `issue_insight` gates them (`issue_insight_relevant`
    # is token overlap, not a currency filter). So a bare claim that the default read
    # "still routes one" promises ended rows on arms that deliver none, and this test's
    # neighbours pin that reading.
    #
    # ⛔ SCOPED TO THE CLAUSE (#15583 review, P2, on a previous round): a whole-string
    # `in` check passed while ONE of the two routing claims in the same help still named
    # no arm, so each clause is asserted on its own.
    from tortoise.state_intent import ROUTING_POINTER
    from tortoise.tool_registry import SEARCH_SCOPE_HELP

    for served_text, clause, where in (
        (ROUTING_POINTER, "`mode='hybrid'` still routes a history",
         "the door description's pointer"),
        (SEARCH_SCOPE_HELP, "still routes one in `mode='hybrid'`",
         "the `scope` help's OMIT clause"),
        (SEARCH_SCOPE_HELP, "the only arm whose PAGE is the routed population",
         "the `scope` help's arm claim"),
    ):
        assert clause in served_text, (
            f"{where} states a routing claim without naming the arm whose rows it "
            f"actually delivers, so the claim is false on every other mode — expected "
            f"{clause!r} in {served_text!r}")

    # ⛔ AND THE NOTICE IT POINTS AT IS DESCRIBED WHERE IT SAYS (#15583 review, P2 —
    # measured): `ROUTING_NOTE` promises "the one-line `scope` NOTICE that the `scope`
    # help describes", and the help described no notice at all — a served pointer to a
    # description that did not exist.
    assert "scopeNote" in SEARCH_SCOPE_HELP, (
        f"the routing note defers to the `scope` help for the one-line notice and that "
        f"help never mentions it: {SEARCH_SCOPE_HELP!r}")
    # ⛔ AND ITS THREE GATES, not just the key's presence (#15583 review, P2 —
    # measured): reverting the sentence to "a history-shaped question also returns a
    # one-line `scopeNote`" reddened nothing, so the served promise could silently
    # outgrow the code again. The gates are the arm, the SPELLING (omitted or
    # `current`), the FAMILY, and `include_retracted` — each asserted here.
    for gate, why in (
        ("with `scope` omitted or `'current'`",
         "the note fires only for an omitted or explicitly-`current` word — "
         "`scope='all'` gets none"),
        ("`point`/`object`/`subject` family",
         "the note is gated on a family the ended read serves"),
        ("without `include_retracted`",
         "the note is suppressed beside the deprecated alias, whose read is `all`"),
    ):
        assert gate in SEARCH_SCOPE_HELP, (
            f"the `scope` help promises the one-line notice without its "
            f"{why!r} gate, so the sentence promises a key the code withholds: "
            f"{SEARCH_SCOPE_HELP!r}")


def test_the_served_notice_sentence_is_pinned_as_a_sentence_and_as_a_fact(monkeypatch):
    """The `scope` help's `scopeNote` sentence is a SERVED promise; nothing pinned it.

    ⛔ `#15583` review, P2 — MEASURED AT `6e84c93c21`: reloading the wording this PR
    spent three rounds removing —

        "On `mode='hybrid'`, a history-shaped question also returns a one-line
         `scopeNote` in the reply naming the population that answered it."

    — left this whole file GREEN (`236 passed`). That wording is false four ways: it
    does not scope the promise to `scope` omitted or `'current'` (a `history` read
    carries no note), it does not name the family restriction (`enumerate_ended`
    refuses a family with no lifecycle, so the note's own remedy is rejected there), it
    does not exclude `include_retracted` (which floors the read to `all`), and it says
    the note names "the population that answered it" when both approved lines name the
    WORD that reaches the ended records. A help that re-acquires any of those claims
    ships a promise the door does not keep, with a green suite.

    Two layers, because neither alone is enough:

      * TEXT — the sentence is compared IN FULL against the approved wording. A
        substring pin is exactly what let the false wording pass: it contained
        `scopeNote`, and the three clause pins above sit in an EARLIER sentence.
      * BEHAVIOUR — every clause that sentence states is exercised on the live door, so
        the pin cannot be "updated" to a sentence the code does not do.
    """
    from fastmcp.tools import FunctionTool

    from tortoise.ended import FAMILIES
    from tortoise.mcp_server import tortoise_search_knowledge
    from tortoise.state_intent import SCOPE_ALL, SCOPE_CURRENT, SCOPE_HISTORY
    from tortoise.tool_registry import SEARCH_SCOPE_HELP, _with_search_scope_help

    # ── TEXT: the approved sentence, in full, ending the help ───────────────────────
    # ⛔ THE WHOLE STRING, NOT ITS LAST SENTENCE (#15583 review, P1 — measured): a
    # pin on the closing `scopeNote` sentence let an EARLIER claim in the same help go
    # false with this file green — replacing "it takes no `query`" with "it takes any
    # `query`" (a call the door REFUSES, `mcp_server.py:8604`) left `237 passed`. Every
    # sentence of this string is a promise to a caller, so equality is the only pin that
    # covers them all — and it ends the shape treadmill by construction: a wording edit
    # must come here and say what it changed.
    approved = (
        f"Which population to answer from: `{SCOPE_CURRENT}` = the live graph only "
        f"(naming it stops a history-shaped question being routed) \u2014 UNLESS "
        f"`include_retracted=True` is also set, whose own label makes it the deprecated "
        f"spelling of `'{SCOPE_ALL}'` and which resolves the read to BOTH populations; "
        f"OMIT it for the "
        f"default read, which still routes one in `mode='hybrid'` — the only arm whose "
        f"PAGE is the routed population (`entry_points` routes and then drops those "
        f"rows; `issue_insight` can still surface one through its own relevance gate). "
        f"The advertised `default: {SCOPE_CURRENT}` is "
        f"the schema's spelling for \"not supplied\": naming it is a CHOICE, and it "
        f"suppresses that route. `{SCOPE_HISTORY}` = the ENDED point/object/subject "
        f"records (withdrawn/superseded/closed), ENUMERATED — it takes no `query`; "
        f"`{SCOPE_ALL}` = both, and the value that answers a TEXT question across "
        f"them — but only in `mode='hybrid'`: the other arms REFUSE `'{SCOPE_HISTORY}'` "
        f"and `'{SCOPE_ALL}'` (they have no population to name) and serve their own read — "
        f"the live graph by default, with `include_retracted` reaching the ended rows on "
        f"`full_text`/`tag` and a text or relevance match able to return one on "
        f"`entry_points`/`issue_insight`. "
        f"An unknown value is refused naming the set. On `mode='hybrid'`, a "
        f"history-shaped question with `scope` omitted or `'{SCOPE_CURRENT}'`, on a "
        f"`point`/`object`/`subject` family and without `include_retracted`, also "
        f"returns a one-line `scopeNote` naming the word that reaches the ended records.")
    if approved != SEARCH_SCOPE_HELP:
        at = next(
            (i for i, (got, want) in enumerate(
                zip(SEARCH_SCOPE_HELP, approved, strict=False))
             if got != want),
            min(len(SEARCH_SCOPE_HELP), len(approved)))
        raise AssertionError(
            f"the served `scope` help is not the approved text — every sentence in it "
            f"is a promise, and a pin on the LAST sentence alone let an earlier false "
            f"claim ship green (measured: `it takes any `query`` passed). First "
            f"divergence at char {at}: served "
            f"{SEARCH_SCOPE_HELP[max(0, at - 70):at + 70]!r} vs approved "
            f"{approved[max(0, at - 70):at + 70]!r}")

    # ⛔ THE APPROVED COPY MOVED TWICE IN ROUND 10 (#15583 review, P1/P2 — measured):
    # the arm claim said "the only arm where a ROUTED read's rows reach you", which is
    # FALSE — `issue_insight` gates a routed row behind EP confidence or two shared
    # tokens, so it can still reach the caller, while `entry_points` drops them; and the
    # `all` clause read as if any arm accepted it, while all five non-`hybrid` arms
    # REFUSE `'history'`/`'all'`. Both corrections are in the approved text, so a
    # re-widening has to come here and say what it changed.
    #
    # ⛔ AND IT MUST BE THE STRING A CALLER READS (#15583 review, P3 — measured):
    # grading the module constant alone left the promise UNSERVED — replacing the
    # schema's `description` with `"Which population to answer from."` kept this file
    # green (`237 passed`), so an augmentation that stopped attaching the help, or
    # attached a different one, would still have been signed off here.
    served = _with_search_scope_help(
        FunctionTool.from_function(tortoise_search_knowledge),
        "tortoise_search_knowledge").parameters["properties"]
    assert served["scope"]["description"] == SEARCH_SCOPE_HELP, (
        f"the `scope` schema description is not the pinned help, so the promise this "
        f"test grades is not the one a caller reads: "
        f"{served['scope']['description']!r}")

    # ── BEHAVIOUR: each clause of that sentence, on the live door ──────────────────
    ms, _ = _door_with_a_recording_sdk(monkeypatch)
    question = "has anything we relied on been withdrawn"

    # "with `scope` omitted or `'current'`" — BOTH spellings carry a note.
    omitted = _note_of(ms.tortoise_search_knowledge(query=question))
    named = _note_of(ms.tortoise_search_knowledge(query=question, scope=SCOPE_CURRENT))
    assert omitted and named, (
        f"the help promises a `scopeNote` for `scope` omitted OR `'{SCOPE_CURRENT}'`; "
        f"got omitted={omitted!r} named={named!r}")
    assert omitted != named, (
        "both spellings carried the same line, so one of them states a cause that is "
        "false for its caller (the omission never named the word)")
    # …and NO note on the population the sentence does not name either way.
    assert _note_of(ms.tortoise_search_knowledge(
        query=question, scope=SCOPE_ALL)) is None, (
        f"`scope='{SCOPE_ALL}'` carried the notice, which the sentence does not "
        f"promise — and whose own remedy is the read the caller already had")

    # "on a `point`/`object`/`subject` family" — each named family is served, and the
    # clause's list is the SAME table `enumerate_ended` reads (not a second literal).
    named_families = ("point", "object", "subject")
    assert set(named_families) == set(FAMILIES), (
        f"the help names {named_families} as the families the notice fires on, but "
        f"`ended.FAMILIES` — the table `enumerate_ended` reads — is {sorted(FAMILIES)}")
    for family in named_families:
        assert _note_of(ms.tortoise_search_knowledge(
            query=question, entity_type=family)), (
            f"the help promises the notice on a `{family}` family and the door sent "
            f"none — the sentence is wider than the code")
    assert _note_of(ms.tortoise_search_knowledge(
        query=question, entity_type="event")) is None, (
        "a family with no lifecycle carried the notice, whose remedy "
        f"(`scope='{SCOPE_HISTORY}'`) `enumerate_ended` REFUSES for it")

    # "without `include_retracted`" — the flag floors the read to `all`, so a note here
    # would name a live-only read the caller never had.
    assert _note_of(ms.tortoise_search_knowledge(
        query=question, include_retracted=True)) is None, (
        "`include_retracted=True` carried the notice, which then claims a live-only "
        "read the flag had already widened to both populations")

    # "naming the word that reaches the ended records" — the WORDS, not "the population
    # that answered it" (the false clause the TEXT layer now forbids).
    for note in (omitted, named):
        assert f"'{SCOPE_HISTORY}'" in note and f"'{SCOPE_ALL}'" in note, (
            f"the note does not name the words that reach the ended records: {note!r}")

    # "…with `include_retracted` reaching the ended rows on `full_text`/`tag`" — the
    # clause this test exists to keep truthful says the enumeration arms are NOT the
    # live graph alone (round 10 said "serve the live graph", which the same schema's
    # `include_retracted` field contradicts), so the ONE switch that reaches those rows
    # there is exercised on the arm that carries it. The `entry_points` half of the same
    # clause is pinned where that arm's stages are
    # (`test_the_entry_points_arm_honours_a_named_current`: an omitted word issues no
    # currency predicate at all).
    from tortoise.sdk import TortoiseSDK as _Sdk
    _arm = _Sdk.__new__(_Sdk)
    _arm._query_points_by_tag = lambda tag, **kw: [
        {"id": "live", "content": "still standing", "status": "live"},
        {"id": "ended", "content": "was retracted", "status": "retracted"},
    ]
    assert [r["id"] for r in _arm.search_knowledge(
        mode="tag", tag="t")["results"]] == ["live"], (
        f"an enumeration arm served an ended row WITHOUT the alias, so the clause's "
        f"\"by default\" half is false: {_arm.search_knowledge(mode='tag', tag='t')!r}")
    assert [r["id"] for r in _arm.search_knowledge(
        mode="tag", tag="t", include_retracted=True)["results"]] == ["live", "ended"], (
        f"the help says `include_retracted` reaches the ended rows on `full_text`/`tag` "
        f"and the tag arm no longer serves one — the clause is wider than the code: "
        f"{_arm.search_knowledge(mode='tag', tag='t', include_retracted=True)!r}")


def test_a_sent_but_empty_query_still_gets_the_scope_sentence(monkeypatch):
    """`query=""` was SENT, so it must not fall through to the arm's own sentence.

    ⛔ `#15563` review, P2, measured: both guards gated on truthiness, so `query=""`
    slipped past the shared `scope` sentence and reached `ended_scope`'s — the one
    that names a parameter this door does not expose, which the shared sentence
    exists to prevent. `_retrieval_knobs` already counts `query is not None` as
    supplied, so the guards now read the same rule the arm does.
    """
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    payload = ms.tortoise_search_knowledge(query="", mode="hybrid", scope=SCOPE_HISTORY)
    text = str(payload)
    assert "ended_scope" not in text, (
        f"`query=""` beside `scope='history'` reached the arm and got `ended_scope`'s "
        f"sentence: {text}")
    assert "scope='all'" in text and "omit `query`" in text.lower(), (
        f"the refusal is not the shared three-part `scope` sentence: {text}")
    assert calls == [], (
        f"the refusal fired after the read was forwarded ({len(calls)} call(s))")

    # The SAME rule one layer down, so a non-MCP caller gets the same sentence.
    import pytest

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: pytest.fail(
        "an empty `query` beside `scope='history'` reached the arm")
    with pytest.raises(ValueError) as refused:
        sdk.search_knowledge("", mode="hybrid", scope=SCOPE_HISTORY)
    assert "ended_scope" not in str(refused.value), (
        "the SDK let `query=\"\"` through to the arm's sentence: "
        f"{refused.value}")


def test_a_non_string_scope_is_refused_not_read_as_absent(monkeypatch):
    """A SENT value that is not a string is refused, exactly as `main` refused it.

    ⛔ `#15563` review, P2, measured: `_scope_given = isinstance(scope, str) and …`
    collapsed EVERY non-str to "never named", so `scope=123` / `True` / `['current']`
    were served as the default read with nothing said — where `origin/main` refused
    them with the three-part sentence. That is #10183 Rule 2's silence class, and no
    test covered it: the unknown-value test only probes a string.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    reached: list[dict] = []
    sdk._tortoise_fts_query = lambda **kw: reached.append(kw) or []

    for sent in (123, 1.5, True, ["current"], {"scope": "all"}):
        with pytest.raises(ValueError) as refused:
            sdk.search_knowledge("launch", mode="hybrid", scope=sent)
        assert "not a population this read can answer from" in str(refused.value), (
            f"a non-string scope ({sent!r}) did not get the three-part refusal: "
            f"{refused.value}")
    assert reached == [], (
        "a refused `scope` still ran the read — the value was accepted and dropped")

    # The not-set spellings are still served, and still mean "today's read".
    for absent in (None, "", "   "):
        sdk.search_knowledge("launch", mode="hybrid", scope=absent)
    assert all(r["suppress_ended_route"] is False for r in reached), (
        "a not-set `scope` spelling was read as NAMED, which would suppress the "
        "router on the default call")


def test_history_on_an_arm_without_scope_names_the_mode_not_a_dead_end(monkeypatch):
    """The first refusal a caller meets must be the one they can act on.

    ⛔ `#15563` review, P2, measured: the shared `history`+`query` sentence sits ABOVE
    the arm guard, so on `sessions`/`entry_points`/`issue_insight` it pre-empted the
    sentence that names the mode — while its own remedy (`scope='all'`) is refused on
    those very arms, making a TWO-hop repair where `main` gave one.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._search_sessions = lambda *a, **kw: []
    sdk._suggest_entry_points = lambda *a, **kw: []
    sdk._issue_insight = lambda *a, **kw: []

    for mode in ("sessions", "entry_points", "issue_insight"):
        with pytest.raises(ValueError) as refused:
            sdk.search_knowledge("launch contract", mode=mode, scope=SCOPE_HISTORY)
        assert f"mode={mode!r}" in str(refused.value), (
            f"mode={mode!r} answered with a sentence that does not name the mode, so "
            f"the fix it prescribes (`scope='all'`) is refused on this same arm: "
            f"{refused.value}")
        assert "ENUMERATION of the ended records" not in str(refused.value), (
            f"mode={mode!r} got the `scope`-level sentence instead of the arm's, "
            f"re-introducing the two-hop repair: {refused.value}")

    # …and the door must not pre-empt it either: it forwards, and the arm speaks.
    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    payload = ms.tortoise_search_knowledge(query="launch contract", mode="sessions",
                                           scope=SCOPE_HISTORY)
    assert "ENUMERATION of the ended records" not in str(payload), (
        f"the door pre-empted the arm's sentence with one whose remedy it refuses: "
        f"{payload!r}")
    assert calls, "the door neither refused nor forwarded the call"


def test_a_capitalised_mode_still_gets_the_uncertainty_line(monkeypatch):
    """`mode` is normalised by the SDK, so the note's lookup must normalise too.

    ⛔ `#15563` review, P2, measured: `search_knowledge` does
    `(mode or "hybrid").strip().lower()`, and the served `mode` is an unconstrained
    string — so `mode='Hybrid'` / `' hybrid '` route and serve the ended rows. An
    un-normalised lookup in the door dropped the note for those spellings, which is
    condition 1's silence for a value the SDK accepts.
    """
    ms, _calls = _door_with_a_recording_sdk(monkeypatch)
    history_question = "has anything we relied on been withdrawn"

    for spelling in ("Hybrid", " hybrid ", "HYBRID"):
        assert _note_of(ms.tortoise_search_knowledge(query=history_question,
                                                     mode=spelling)) is not None, (
            f"mode={spelling!r} is the same routed arm as `hybrid` and served the "
            f"ended rows, but carried no notice — the caller is never told the word "
            f"exists")


def test_the_deprecated_synonym_still_works_and_is_labelled(monkeypatch):
    """`include_retracted` is a SYNONYM for `scope="all"`, and the schema says so.

    Both halves are required by the decision's condition 2: the old spelling keeps
    working, and the served help marks it as the old spelling — two spellings for
    one thing is the overlap that costs agents accuracy. A contradiction between the
    two is REFUSED rather than silently resolved.
    """
    from fastmcp.tools import FunctionTool

    from tortoise.mcp_server import tortoise_search_knowledge
    from tortoise.sdk import TortoiseSDK
    from tortoise.tool_registry import _with_search_scope_help

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    ms.tortoise_search_knowledge(query="what ended", include_retracted=True)
    assert calls[0]["include_retracted"] is True, (
        "the deprecated spelling stopped reaching the SDK")

    landed: list[dict] = []
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: landed.append(kw) or []
    sdk.search_knowledge("what ended", mode="hybrid", include_retracted=True)
    assert landed[0].get("include_terminal") is True, (
        "`include_retracted=True` no longer forwards as `include_terminal`")

    for other in ("history",):
        # `history` cannot carry a query (it is an enumeration), so the conflict is
        # probed on the BARE call — that is the pair whose silent resolution the
        # review measured, and it must be the CONFLICT refusal, not the query one.
        refused = ms.tortoise_search_knowledge(include_retracted=True, scope=other)
        assert "conflicting populations" in str(refused), (
            f"`include_retracted=True` beside `scope={other!r}` was silently resolved "
            f"to one population instead of refused: {refused!r}")

    # ⛔ `current` IS NOT A CONFLICTING POPULATION (#15563 review, P1 — measured).
    # It is the schema's advertised `default`, so a client that MATERIALISES that
    # default sends this exact pair while naming nothing of its own — and `main`
    # SERVED it, resolving to `all`. The reviewed cut refused it, breaking a call that
    # worked (decision condition 2: the deprecated spelling keeps an existing call's
    # read). Both doors are asserted, because both carried the guard.
    before = len(calls)
    served_pair = ms.tortoise_search_knowledge(include_retracted=True, scope="current")
    assert "conflicting" not in str(served_pair), (
        f"the advertised default (`scope='current'`) beside `include_retracted=True` "
        f"was refused instead of served: {served_pair!r}")
    assert len(calls) == before + 1 and calls[-1]["include_retracted"] is True, (
        f"the served pair never reached the SDK: {calls[-1:]!r}")
    sdk.search_knowledge("what ended", mode="hybrid", scope="current",
                         include_retracted=True)
    assert (landed[-1].get("include_terminal") is True
            and not landed[-1].get("ended_scope")), (
        f"`include_retracted=True` beside the advertised default did not resolve to "
        f"the `all` read `main` gave it — the pair is WIDENED, never REPLACED: "
        f"{landed[-1]}")

    served = _with_search_scope_help(
        FunctionTool.from_function(tortoise_search_knowledge),
        "tortoise_search_knowledge").parameters["properties"]

    assert served["scope"]["enum"] == ["current", "history", "all"], (
        f"the served `scope` is not the approved closed set: {served['scope']!r}")
    assert served["scope"]["default"] == "current", (
        f"the served default is {served['scope'].get('default')!r}, not `current`")
    label = served["include_retracted"]["description"]
    assert "DEPRECATED" in label, (
        "`include_retracted` is served with no deprecation label (decision cond. 2)")
    assert "all" in label, (
        "the deprecation note does not say WHICH value it is a synonym of")

    # ⛔ AND THE CLAIM IS SCOPED TO ARMS, SO THE SCOPE MUST BE PINNED (#15583 review,
    # P2 — measured). Both assertions above are satisfied by the FALSE pre-round
    # wording ("… same read, kept for a deprecation window; prefer `scope=`."), so the
    # sentence this round corrected had no assertion that could fail: reverting the fix
    # changed no result. The label now claims something BEHAVIOURAL — that
    # `include_retracted` is the deprecated spelling of `scope='all'` only in
    # `mode='hybrid'`, and that on the enumeration arms it is the ONLY ended-rows switch
    # BECAUSE those arms refuse `scope='all'` and `scope='history'` (they SERVE the
    # advertised default `scope='current'` — see the behavioural half below). A claim
    # nothing can redden is worse than an absent one, because the next reader takes the
    # green as evidence.
    #
    # ⛔ THE SERVED SENTENCE IS AN APPROVED ARTIFACT, SO IT IS PINNED LITERALLY
    # (#15583 review rounds 1-4 — every hole below MEASURED, not argued).
    #
    # Four cuts of this pin tried to enforce a SHAPE — first the same `; `-segment,
    # then the same sentence, then the same sentence plus each named value — and each
    # was defeated by one more separator or one more word:
    #   * arms moved into a PERIOD-separated follow-on sentence -> green (round 1);
    #   * `mode='hybrid'` kept in a trailing parenthetical while the synonymy widened
    #     back to "same read everywhere" -> green (round 2);
    #   * round 3, each green against `re.split(r"(?<=[.;])\s+")`: an EM DASH (which
    #     this label uses TWICE), `! `, `? `, `: `, a bare newline, an APPENDED
    #     "On every other mode too it is the ONLY ended-rows switch.", and a NOT-inverted
    #     claim ("it is NOT the ONLY ended-rows switch") — and `next(...)` took only the
    #     first matching segment, so an appended claim was never read at all.
    # That is the treadmill of pinning WORD SHAPE instead of the fact being served.
    # So the pin is EXACT: any edit reddens, which is the right trade for a string that
    # IS the served customer contract (decision condition 2), not incidental prose. A
    # deliberate rewording must update this assertion in the SAME commit — and no
    # separator, polarity flip, or trailing blanket claim can slip past it.
    #
    # The FACTS the sentence asserts are pinned separately and behaviourally below, so
    # this is a contract pin, never the only evidence that the sentence is true.
    from tortoise.state_intent import SCOPE_ALL, SCOPE_CURRENT, SCOPE_HISTORY

    expected_label = (
        f"DEPRECATED spelling of `scope='{SCOPE_ALL}'` in `mode='hybrid'` — same read "
        f"there; on the enumeration arms (`full_text`/`tag`) it is the ONLY ended-rows "
        f"switch, because those arms refuse `scope='{SCOPE_ALL}'` and "
        f"`scope='{SCOPE_HISTORY}'` (the advertised default `scope='{SCOPE_CURRENT}'` is "
        f"served there and reads the live graph). Kept for a deprecation window.")
    assert label == expected_label, (
        "the served `include_retracted` label is a CONTRACT sentence (decision cond. 2) "
        "and no longer matches it. If the rewording is deliberate, change this pin in "
        "the same commit — a shape-based pin was tried for four rounds and every "
        "separator, polarity flip and appended claim defeated it. Note the label must "
        "still name `mode='hybrid'` as the ONE arm where the synonym exists, both "
        "enumeration arms, the two values they refuse, and that they SERVE the "
        f"advertised default. Served: {label!r}")

    # ⛔ THE BEHAVIOURAL HALF, on the REAL guard — the door's stub never raises, so
    # asserting this through `ms` would read as "served" and silently retire the half
    # that matters. Measured at this head: `scope` is in `SEARCH_ARM_ARGUMENTS` for
    # `hybrid` and ABSENT for both enumeration arms, so the label's "because those arms
    # refuse `scope=`" is a fact about code rather than prose. If an arm ever GROWS
    # `scope`, this reddens and the label must be re-argued instead of left claiming a
    # refusal that no longer happens.
    #
    # ⛔ EVERY EXIT IS ATTRIBUTABLE (#15583 review rounds 2 and 3, P2 — measured). The first
    # cut was `with pytest.raises(ValueError)` around a bare `__new__` instance, and deleting
    # the drop-guard's `scope` entry reddened it as
    # `AttributeError: 'TortoiseSDK' object has no attribute '_proj'` — the call walked
    # into the arm body. The test DID redden, so it was not a false PASS, but it reddened
    # through an UNRELATED row, and the two messages below were unreachable on the very
    # mutation they describe. A catch that lands on the wrong row is not a proof (the
    # mutation-attribution contract's rule 2, as printed by
    # `brief-gate.sh --mutation-section`), so the exits are separated here.
    # ⛔ AND THE CLASS IS CLOSED, NOT ENUMERATED (round 3, P2 — measured: re-spelling the
    # guard's `ValueError` as `TypeError` reddened with a BARE traceback and no attribution,
    # because only two exception types were named). A terminal `except Exception` makes every
    # exit carry this test's own message; naming a third type would leave a fourth.
    # ⛔ `scope='current'` IS SERVED THERE (#15583 review round 3, P2 — measured). The
    # clause used to say "because those arms refuse `scope=`", which is FALSE for the
    # schema's advertised `default`: `_scope_as_guard` is cleared for exactly that word,
    # and `test_a_materialised_default_is_served_on_the_arms_without_scope` pins that
    # the call `main` served is still served. So the label names the two values it
    # actually refuses, and this probes BOTH of them — probing only `all` left the
    # false half of the clause unpinned.
    real = TortoiseSDK.__new__(TortoiseSDK)
    for arm in ("full_text", "tag"):
        assert "scope" not in TortoiseSDK.SEARCH_ARM_ARGUMENTS[arm], (
            f"mode={arm!r} now applies `scope`, so the label's claim that it is the "
            f"ONLY ended-rows switch there no longer describes the arm")
        for refused_word in (SCOPE_ALL, SCOPE_HISTORY):
            try:
                real.search_knowledge(None, mode=arm, scope=refused_word)
            except ValueError as refused:
                assert "cannot be applied on mode" in str(refused), (
                    f"mode={arm!r} refused `scope={refused_word!r}` with a different "
                    f"error, so the label's stated REASON for its exclusivity is not "
                    f"what code does: {refused}")
            except AttributeError as walked:
                # The un-stubbed `__new__` instance has no collaborators, so a refusal
                # that is GONE is observed as the arm body being entered. Named, not
                # swallowed.
                raise AssertionError(
                    f"mode={arm!r} walked into the arm body instead of refusing "
                    f"`scope={refused_word!r}` — the drop-guard no longer refuses it, "
                    f"so the label's stated REASON is false: {walked}") from walked
            except Exception as other:
                # The class is CLOSED here rather than enumerated: a refusal re-spelled as
                # `TypeError` (a defensible spelling for a bad-argument combination) used to
                # leave this block as a bare traceback — red, but naming no assertion.
                raise AssertionError(
                    f"mode={arm!r} raised {type(other).__name__} instead of the guard's "
                    f"`ValueError` for `scope={refused_word!r}`, so nothing here can be "
                    f"attributed to the label's stated reason: {other}") from other
            else:
                raise AssertionError(
                    f"mode={arm!r} SERVED `scope={refused_word!r}` instead of refusing "
                    f"it, so the label's stated REASON for its exclusivity is false")


def test_an_explicit_current_says_which_read_it_forced(monkeypatch):
    """The advertised `default` is a CHOICE, so naming it must not be silent.

    ⛔ `#15563` review, P1, measured end to end through the live door:

        omitted          -> scope forwarded: None      | scopeNote: "`scope` was not given …"
        explicit current -> scope forwarded: current   | scopeNote: None

    `current` is the served schema's `default` (pinned in
    `test_the_deprecated_synonym_still_works_and_is_labelled`), so a client that
    MATERIALISES the advertised default sends the explicit word — and the explicit word
    SUPPRESSES the ENDED route while an omission keeps it (the LIVE commitments
    population still routes: `#15583` review, P1). Two spellings of "the
    default" are therefore two different reads, and the reviewed cut said nothing about
    the difference on the reply: condition 1's silence ("omitting it must never be wrong
    silently"), one spelling over.

    ⛔ The line is NOT `SCOPE_OMITTED_LINE`: that one begins "`scope` was not given",
    which is FALSE for this caller — a wrong cause is worse than no note, the rule that
    keeps the notice from claiming the ended population was read.
    """
    from tortoise.state_intent import SCOPE_CURRENT_LINE, SCOPE_OMITTED_LINE

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    question = "has anything we relied on been withdrawn"

    forced = ms.tortoise_search_knowledge(query=question, scope="current")
    assert calls[0]["scope"] == "current", (
        f"the door did not forward the explicit word: {calls[0]['scope']!r}")
    note = _note_of(forced)
    assert note, (
        f"an explicit `scope='current'` on a history-shaped question carried no notice "
        f"({forced!r}) — the caller who materialised the advertised default is never "
        f"told the router did not run")
    assert note != SCOPE_OMITTED_LINE, (
        f"the explicit word reused the omission's line, which says `scope` was not "
        f"given: {note!r}")
    assert note == SCOPE_CURRENT_LINE, f"the notice is not the approved one line: {note!r}"
    assert "not given" not in note, (
        f"the notice claims `scope` was not given, which is false for this caller: {note!r}")
    assert "\n" not in note, f"the notice is not ONE line: {note!r}"
    assert "'all'" in note and "'history'" in note, (
        f"the notice does not name the words that fix it: {note!r}")
    assert "omit `query`" in note, (
        f"the notice offers `history` without saying it cannot carry a query, so it "
        f"prescribes a call the door refuses: {note!r}")

    # The omitted spelling keeps its OWN line, so the two reads are named differently.
    assert _note_of(ms.tortoise_search_knowledge(query=question)) == SCOPE_OMITTED_LINE, (
        "the omission stopped carrying its own notice")
    # …and an ordinary content query carries neither, on either spelling.
    for spelling in (None, "current"):
        assert _note_of(ms.tortoise_search_knowledge(
            query="launch event", **({} if spelling is None else {"scope": spelling}))) is None, (
            f"an ordinary content query carried the history notice (scope={spelling!r})")


def test_a_non_string_mode_is_funnelled_not_raised(monkeypatch):
    """A `mode` this door cannot NAME must not crash the tool body.

    ⛔ `#15563` review, P2, measured: the arm lookup needs the SDK's own normalisation,
    `(mode or "hybrid").strip().lower()` — which the SDK runs INSIDE `_safe`, where a
    non-str `mode` becomes an error payload, and the door ran OUTSIDE it, so `mode=5`
    raised `AttributeError` out of the tool body. Only an in-process caller can reach it
    (the served schema types `mode` as a string), which is exactly why it must not be
    the one shape that escapes `_safe`.

    The stub reproduces the SDK's own first line, so the failure lands where the real
    one would: inside `_safe`, funnelled into `_SafeError`.
    """
    from tortoise import mcp_server as ms_mod

    calls: list[dict] = []

    class _StubSdk:
        def search_knowledge(self, query, mode, **kwargs):
            calls.append({"query": query, "mode": mode, **kwargs})
            (mode or "hybrid").strip().lower()   # the SDK's own expression
            return []

    class _HttpMode:
        def get(self):
            return "http"

    monkeypatch.setattr(ms_mod, "_get_org_sdk", lambda: _StubSdk())
    monkeypatch.setattr(ms_mod, "_transport_mode", _HttpMode())

    payload = ms_mod.tortoise_search_knowledge(query="launch event", mode=5)
    assert calls, (
        "the door neither forwarded nor answered the call — it died in its own "
        "normalisation, which is the crash this test pins")
    assert isinstance(payload, ms_mod._SafeError) and payload.get("error"), (
        f"a non-string `mode` was not answered with a funnelled error payload: {payload!r}")

    # ⛔ No `scope` guard may fire on a mode this door cannot name: the arm's own
    # sentence is the honest answer, and `_scope_applies` reads False here.
    # ⛔ A FALSY NON-STR IS `hybrid` TO THE SDK (`(mode or "hybrid")`), so it ROUTES and
    # must carry the notice — a plain `isinstance(mode, str)` guard dropped it, which is
    # condition 1's silence for a spelling the SDK accepts (#15583 review, P2 — measured:
    # `mode=0` came back with no note while the reviewed head carried one).
    for falsy in (0, False, []):
        calls.clear()
        payload = ms_mod.tortoise_search_knowledge(
            query="has anything we relied on been withdrawn", mode=falsy)
        assert calls, f"mode={falsy!r} never reached the SDK"
        assert _note_of(payload) is not None, (
            f"mode={falsy!r} is read as `hybrid` by the SDK (it routes the ended rows) "
            f"but carried no notice — the caller is never told the word exists")

    sentinel = ms_mod.tortoise_search_knowledge(query="what ended", mode=5,
                                               scope="history")
    assert "ENUMERATION of the ended records" not in str(sentinel), (
        f"the `scope` guard fired for a mode it could not name, so the caller is told "
        f"about a population on an arm that may not exist: {sentinel!r}")


def test_the_conflict_guard_does_not_pre_empt_the_arms_sentence(monkeypatch):
    """A refusal must not send the caller to a call the SAME arm refuses.

    ⛔ `#15563` review, P2, measured: `mode="sessions", include_retracted=True,
    <a conflicting scope>` was answered with "Pass `scope='all'` for both" — and
    `scope='all'` is REFUSED on `sessions`. Its sibling a few lines up (the
    `history`+`query` refusal) was arm-gated for exactly this reason; this one was not.
    The arm's own "cannot be applied on mode" sentence speaks instead, and it names the
    mode.

    ⛔ The conflict value is `history`, deliberately: `current` is the advertised default
    and is no longer a conflict at all (#15563 review, P1 — see
    `test_the_deprecated_synonym_still_works_and_is_labelled`), so probing with it would
    make this test pass for the WRONG reason — it reddened no line when the arm gate was
    removed (measured by mutation).
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    payload = ms.tortoise_search_knowledge(mode="sessions", include_retracted=True,
                                           scope=SCOPE_HISTORY)
    assert "conflicting populations" not in str(payload), (
        f"the door pre-empted the arm's sentence with a remedy that arm refuses: "
        f"{payload!r}")
    assert calls, "the door neither refused nor forwarded the call"

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._search_sessions = lambda *a, **kw: pytest.fail(
        "a call refused by the arm guard still ran its read")
    with pytest.raises(ValueError) as refused:
        sdk.search_knowledge(None, mode="sessions", include_retracted=True,
                             scope=SCOPE_HISTORY)
    assert "cannot be applied on mode" in str(refused.value), (
        f"the SDK answered with something other than the arm's sentence: {refused.value}")
    assert "mode='sessions'" in str(refused.value), (
        f"the arm's sentence does not name the mode the caller passed: {refused.value}")
    assert "conflicting populations" not in str(refused.value), (
        f"the scope-level conflict sentence pre-empted the arm's: {refused.value}")


def test_an_explicit_current_suppresses_the_ended_population_only(monkeypatch):
    """`current` is `the live graph` — and the COMMITMENTS population IS live.

    ⛔ `#15583` review, P1, measured: `suppress_ended_route` sat on the router's OUTER
    gate, so an explicit `scope='current'` (the served schema's advertised `default`)
    also suppressed the COMMITMENTS arm — `enumerate_live_commitments`, a LIVE
    population — and answered a commitment question with relevance rows, silently.
    `main` served it for both spellings, and the served help only promises that the
    word stops a HISTORY-shaped question being routed.

    The sink is the observable: the family report is written at the ROUTING DECISION
    (not at the serve site), so it proves the router ran for a commitments question
    even under suppression — and proves it does NOT report a "missed route" for an
    ended question the caller asked it not to route (that would name a cause that is
    not the reason; the door's `SCOPE_CURRENT_LINE` is what tells that caller).
    """
    import contextlib

    from tortoise import state_intent
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import COMMITMENTS, ENDED, StateQuestion

    def _recognise(text):
        if "committed" in text:
            return StateQuestion(COMMITMENTS, "committed_to", "committed to")
        return StateQuestion(ENDED, None, "ended")

    monkeypatch.setattr(state_intent, "detect_state_question", _recognise)
    sdk = TortoiseSDK.__new__(TortoiseSDK)

    commitments_q = "what are we committed to"
    ended_q = "has anything we relied on been withdrawn"

    def _report(question, suppress):
        sink: dict = {}
        # No store here: what this test measures is the ROUTING DECISION, which happens
        # before the read, so a downstream failure is expected and irrelevant.
        with contextlib.suppress(Exception):
            sdk._tortoise_fts_query(query=question, entity_type="point",
                                    suppress_ended_route=suppress,
                                    _state_question_out=sink)
        return sink.get("state_question")

    routed_live = _report(commitments_q, suppress=True)
    assert routed_live and routed_live.get("population") == COMMITMENTS, (
        f"an explicit `scope='current'` suppressed the LIVE commitments population, so "
        f"a commitment question was answered by the relevance read with nothing said: "
        f"{routed_live!r}")
    assert routed_live.get("reason") == "family", (
        f"`entity_type='point'` has no commitment arm, so the family report is the "
        f"honest one: {routed_live!r}")

    suppressed = _report(ended_q, suppress=True)
    assert suppressed is None, (
        f"an ENDED question the caller asked not to route was reported as a MISSED "
        f"route, naming a cause that is not the reason (the caller chose `current`): "
        f"{suppressed!r}")

    # The pairing is the falsifier: unsuppressed, the same question DOES report — so an
    # empty sink above means the ended arm was skipped, not that the sink is broken.
    assert _report(ended_q, suppress=False).get("routed") is True, (
        "the ended route no longer reports when it runs, so the assertion above "
        "cannot distinguish `suppressed` from `not wired`")


def test_a_ranking_knob_beside_history_names_the_word_the_caller_used():
    """A refusal must word itself with the spelling the CALLER sent.

    ⛔ `#15583` review, P1, measured through the live door:
    `tortoise_search_knowledge(scope="history", min_confidence=0.5)` answered
    "ended_scope is a STATE enumeration … drop ended_scope" — an internal parameter the
    door does not declare and the caller never used. Reproduced for `threshold`,
    `order_by`, `relationship_filter` and `traversal_path`: the shared sentence had been
    written for `query` and left the other five knobs on the internal wording, which is
    the exact defect `history_with_query_refusal` was added to remove.

    ⛔ The door carries NO second knob list on purpose (the list has one home,
    `_retrieval_knobs`) — so the SDK renders the shared sentence and the door funnels it.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY, history_with_knobs_refusal

    sdk = TortoiseSDK.__new__(TortoiseSDK)

    for knobs in ({"min_confidence": 0.5},
                  {"threshold": 0.3},
                  {"order_by": "confidence"},
                  {"relationship_filter": "supports"},
                  {"traversal_path": "a->b"},
                  {"threshold": 0.3, "order_by": "confidence"}):
        with pytest.raises(ValueError) as refused:
            sdk.search_knowledge(None, mode="hybrid", scope=SCOPE_HISTORY, **knobs)
        message = str(refused.value)
        assert message == history_with_knobs_refusal(sorted(knobs)), (
            f"the refusal for {sorted(knobs)} is not the shared sentence: {message!r}")
        assert "scope='history'" in message, (
            f"the refusal does not name the word the caller passed: {message!r}")
        assert "ended_scope" not in message, (
            f"the refusal names the SDK's internal parameter instead of the caller's "
            f"word: {message!r}")
        for name in knobs:
            assert f"`{name}=`" in message, (
                f"the refusal does not name the knob that could not apply: {message!r}")

    # A caller who used the INTERNAL spelling still gets the internal wording — that is
    # the sentence that is theirs, and it must not be replaced by the `scope` one.
    with pytest.raises(ValueError) as internal:
        sdk.search_knowledge(None, mode="hybrid", ended_scope=True,
                             min_confidence=0.5)
    assert "ended_scope" in str(internal.value), (
        f"a caller who passed `ended_scope=` lost the sentence that names it: "
        f"{internal.value}")


def test_suppression_does_not_hide_a_family_decline(monkeypatch):
    """`scope='current'` cannot give an Event an ended arm, so that cause is still true.

    ⛔ `#15583` review, P2, measured: with `suppress_ended_route` the family decline was
    skipped along with the serve — and for `entity_type='event'` the door's note is gated
    on the same family table, so NOTHING was reported: silence where the unsuppressed
    read gives an actionable decline (`entity_type='point'`). The decline is reported
    under suppression now; the SILENCE is reserved for a question the caller's own word
    refused.
    """
    import contextlib

    from tortoise import state_intent
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import ENDED, StateQuestion

    monkeypatch.setattr(state_intent, "detect_state_question",
                        lambda q: StateQuestion(ENDED, None, "ended"))
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    question = "has anything we relied on been withdrawn"

    def _report(entity_type, suppress):
        sink: dict = {}
        with contextlib.suppress(Exception):
            sdk._tortoise_fts_query(query=question, entity_type=entity_type,
                                    suppress_ended_route=suppress,
                                    _state_question_out=sink)
        return sink.get("state_question")

    declined = _report("event", suppress=True)
    assert declined and declined.get("reason") == "family", (
        f"an Event question under an explicit `current` reported nothing, so the caller "
        f"cannot tell 'nothing ended' from 'this family has no ended arm': {declined!r}")
    assert declined.get("hint"), "the decline carries no remedy"

    assert _report("point", suppress=True) is None, (
        "a SERVED family still reported a decline under suppression — the caller named "
        "the live graph, so there is nothing to report")


def test_the_insight_arm_honours_a_named_current(monkeypatch):
    """`current` must reach the INNER search of the arms that run one.

    ⛔ `#15583` review, P1, measured through the live door: `mode='issue_insight'` with
    `scope="current"` returned `data_points: [{"kind": "Claim", "content": "…withdrawn…"}]`
    — an ended row offered as PRIOR KNOWLEDGE — because `_issue_insight` runs a hybrid
    search of its own, the state router fired there, and the stage's relevance gate is
    token overlap, not a currency filter. The served help says "`current` = the live
    graph only", so a caller who names the word to force a live read was served the
    population they asked to exclude, silently: the wrong-population class this whole
    parameter removes.
    """
    import contextlib

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_CURRENT

    class _Rows:
        def __init__(self):
            self.result_set = [[1]]

    class _Graph:
        def query(self, *a, **kw):
            return _Rows()

    class _Proj:
        g = _Graph()

    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._get_proj = lambda: _Proj()

    def _inner_flag(scope):
        got: dict = {}
        sdk._tortoise_fts_query = lambda *a, **kw: got.update(kw) or []
        # Downstream ranking needs a candidate shape this stub does not provide: what
        # this test measures is whether the flag REACHES the inner read.
        with contextlib.suppress(Exception):
            sdk._issue_insight("has anything we relied on been withdrawn",
                               suppress_ended_route=scope)
        return got.get("suppress_ended_route")

    assert _inner_flag(True) is True, (
        "an explicit `scope='current'` did not reach `_issue_insight`'s inner search, "
        "so the state router still ran there and an ENDED row could be served as prior "
        "knowledge")
    assert _inner_flag(False) is False, (
        "an OMITTED `scope` suppressed the insight arm's inner route, which is the "
        "default read's behaviour")

    # …and the DOOR path forwards the word (the seam above `_issue_insight`).
    seen: dict = {}

    def _record(*a, **kw):
        seen.update(kw)
        return {}

    sdk._issue_insight = _record
    sdk.search_knowledge("has anything we relied on been withdrawn",
                         mode="issue_insight")
    assert seen.get("suppress_ended_route") is False, (
        f"an omitted `scope` reached the insight arm as "
        f"{seen.get('suppress_ended_route')!r}")
    seen.clear()
    sdk.search_knowledge("has anything we relied on been withdrawn",
                         mode="issue_insight", scope=SCOPE_CURRENT)
    assert seen.get("suppress_ended_route") is True, (
        f"a named `scope='current'` reached the insight arm as "
        f"{seen.get('suppress_ended_route')!r}, so its inner read routes the ended "
        f"population")


def test_the_entry_points_arm_honours_a_named_current():
    """`current` must reach BOTH stages of entity resolution.

    ⛔ `#15583` review, P1, measured: `mode='entry_points'` + `scope="current"` still
    ran the state router through the arm's embedding fallback, so a history-shaped
    query was answered from the ENDED population — whose rows carry no `scores`, so
    `max_rrf` was 0 and the caller received an authoritative EMPTY page (the
    wrong-EMPTY class: nothing said the read had been routed). And the arm's string
    stage had NO currency filter at all, so a NAMED `current` could hand back a
    RETRACTED claim as an entity match, contradicting the served help's "the live
    graph only". Both stages now read the word; an OMITTED one keeps today's read.
    """
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_CURRENT

    class _Rows:
        def __init__(self):
            self.result_set = []

    class _Graph:
        def __init__(self):
            self.cypher: list[str] = []

        def query(self, cypher, **kw):
            self.cypher.append(cypher)
            return _Rows()

    class _Proj:
        def __init__(self):
            self.g = _Graph()

    sdk = TortoiseSDK.__new__(TortoiseSDK)

    def _probe(**kwargs):
        proj = _Proj()
        sdk._get_proj = lambda: proj
        fallback: dict = {}
        sdk._tortoise_fts_query = lambda *a, **kw: fallback.update(kw) or []
        sdk._suggest_entry_points("has anything we relied on been withdrawn", **kwargs)
        return proj.g.cypher, fallback

    named, fallback = _probe(live_only=True)
    assert any("n.status" in c for c in named), (
        f"a NAMED `current` left the string stage without the shared currency "
        f"predicate, so a retracted claim still matched by name: {named!r}")
    assert fallback.get("suppress_ended_route") is True, (
        f"a NAMED `current` did not suppress the fallback's ended route, so a "
        f"history-shaped query returns an authoritative EMPTY page: {fallback!r}")

    default, fallback = _probe(live_only=False)
    assert not any("n.status" in c for c in default), (
        f"an OMITTED `scope` gained a currency filter the default read never had — "
        f"owner condition 1 is that an uninformed caller gets today's behaviour: "
        f"{default!r}")
    assert fallback.get("suppress_ended_route") is False, (
        f"an OMITTED `scope` suppressed the fallback's route: {fallback!r}")

    # …and the DOOR path forwards the word.
    seen: dict = {}
    sdk._suggest_entry_points = lambda *a, **kw: seen.update(kw) or []
    sdk.search_knowledge("has anything we relied on been withdrawn",
                         mode="entry_points")
    assert seen.get("live_only") is False, (
        f"an omitted `scope` reached the entry_points arm as {seen.get('live_only')!r}")
    seen.clear()
    sdk.search_knowledge("has anything we relied on been withdrawn",
                         mode="entry_points", scope=SCOPE_CURRENT)
    assert seen.get("live_only") is True, (
        f"a named `scope='current'` reached the entry_points arm as "
        f"{seen.get('live_only')!r}, so both of its stages read the default")


def test_a_non_string_entity_type_does_not_escape_the_door(monkeypatch):
    """A value the schema types as a string must not crash the tool body.

    ⛔ `#15583` review, P2, measured: the `history`-family gate is
    `entity_type in ended.FAMILIES`, evaluated OUTSIDE `_safe` — and `in` on a DICT
    hashes its operand, so `entity_type=['point']` raised
    `TypeError: unhashable type: 'list'` out of the door. `main` funnelled the same call
    through `_safe`, and this is the escape round 2 closed for `mode`. A non-str family
    is served by no arm, so no `scope` guard may fire for it.
    """
    ms, calls = _door_with_a_recording_sdk(monkeypatch)

    for sent in (["point"], {"point": 1}, 5):
        ms.tortoise_search_knowledge(query="launch event", entity_type=sent)
        assert calls, (
            f"entity_type={sent!r} never reached the SDK — the door died in its own "
            f"family lookup, which is the crash this test pins")

    # …and a history-shaped question with an unqueryable family carries no note: there
    # is no population to report, and the SDK's own sentence is the answer.
    ms.tortoise_search_knowledge(query="has anything we relied on been withdrawn",
                                 entity_type=["point"])

    # ⛔ AND WITH A `scope` WORD, WHICH IS THE SHAPE THAT ESCAPED (#15583 review, P2 —
    # measured): the family guards the `scope` code added hash `entity_type` too, so the
    # unhashable value has to be probed BESIDE the word, not only without it.
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    for word in (SCOPE_HISTORY, "current"):
        ms.tortoise_search_knowledge(query="has anything we relied on been withdrawn",
                                     entity_type=["point"], scope=word)

    bare = TortoiseSDK.__new__(TortoiseSDK)
    for word in (SCOPE_HISTORY, None):
        with pytest.raises(ValueError) as refused:
            kwargs = {} if word is None else {"scope": word}
            bare.search_knowledge("has anything we relied on been withdrawn",
                                  mode="hybrid", entity_type=["point"], **kwargs)
        assert "entity_type must be" in str(refused.value), (
            f"a non-string entity_type (scope={word!r}) did not get the arm's own "
            f"actionable sentence — a bare TypeError names nothing: {refused.value}")


def test_the_history_remedies_name_every_constraint_they_need(monkeypatch):
    """A remedy that lands in ANOTHER refusal is a two-hop repair.

    ⛔ `#15583` review, P2, measured: both notes say "`scope='history'` ENUMERATES the
    ended records (omit `query` for it)", but the note also fires on a call carrying a
    RANKING KNOB (`threshold=0.3`, say), and `scope='history'` + that knob is refused
    — so the note's minimal edit landed in the knob sentence. The same shape appears in
    the `query` refusal (whose remedy kept a knob alive) and in the family refusal
    (whose remedy kept a `query` alive). Every remedy now names what else must go.
    """
    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import (
        SCOPE_CURRENT_LINE,
        SCOPE_HISTORY,
        SCOPE_OMITTED_LINE,
        history_with_family_refusal,
        history_with_query_refusal,
    )

    for line in (SCOPE_OMITTED_LINE, SCOPE_CURRENT_LINE):
        assert "ranking knob" in line, (
            f"the notice prescribes `scope='history'` without saying the ranking knobs "
            f"must go too, and that call is refused WITH them: {line!r}")
    assert "ranking knob" in history_with_query_refusal(), (
        f"the `query` refusal keeps a ranking knob alive in its remedy: "
        f"{history_with_query_refusal()!r}")
    # ⛔ AND THE ALIAS, WHEN THE CALLER CARRIED IT (#15583 review, P2 — measured):
    # "keep `scope='history'` and OMIT `query`" lands in the CONFLICT sentence for a
    # caller who also sent `include_retracted=True` — the alias and a named `history`
    # ask for two populations at once — so the remedy must name it too.
    assert "`include_retracted`" in history_with_query_refusal(
        include_retracted=True), (
        f"the `query` refusal's remedy keeps the deprecated alias alive: "
        f"{history_with_query_refusal(include_retracted=True)!r}")
    assert "`include_retracted`" not in history_with_query_refusal(), (
        f"the remedy names an alias a caller who did not send it never carried: "
        f"{history_with_query_refusal()!r}")
    assert "`query` and any ranking knob omitted" in history_with_family_refusal(
        "event", ["point"]), (
        f"the family refusal sends the caller back with their `query` still set, into "
        f"the query refusal: {history_with_family_refusal('event', ['point'])!r}")

    # The KEYSTONE: the note a knob-carrying call receives, and what its own edit does.
    ms, _calls = _door_with_a_recording_sdk(monkeypatch)
    question = "has anything we relied on been withdrawn"
    payload = ms.tortoise_search_knowledge(query=question, threshold=0.3)
    note = _note_of(payload)
    assert note, "the knob-carrying history question carried no notice"
    assert "ranking knob" in note, (
        f"the notice this caller received does not name the knob they must also drop, so "
        f"following it lands in the knob refusal: {note!r}")

    # …and the refusal that a knob-carrying retry meets names THAT knob (no `query` on
    # this call, so the knob sentence is the one a caller sees).
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    with pytest.raises(ValueError) as refused:
        sdk.search_knowledge(None, mode="hybrid", scope=SCOPE_HISTORY, threshold=0.3)
    assert "`threshold=`" in str(refused.value), (
        f"the premise of this test is gone — `scope='history'` now accepts a ranking "
        f"knob, so the note's remedy is fine as it was: {refused.value}")


def test_history_is_not_prescribed_for_a_family_it_cannot_serve(monkeypatch):
    """`scope='history'` is refused for `event`/`operator`/`source` — so do not offer it.

    ⛔ `#15583` review, P2, measured: both `scope`Notes name `scope='history'` as the
    enumeration way out, and `history_with_query_refusal` offers "keep
    `scope='history'`, omit `query`" — but `enumerate_ended` refuses a family with no
    lifecycle, and the router gates on the same table. For `entity_type='event'` the
    door therefore prescribed calls the read rejects: the two-hop repair this feature
    exists to remove. Both sentences are now gated on `ended.FAMILIES` — the table the
    router itself reads — and the read's own family sentence speaks instead.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_HISTORY

    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    question = "has anything we relied on been withdrawn"

    for spelling in (None, "current"):
        extra = {} if spelling is None else {"scope": spelling}
        payload = ms.tortoise_search_knowledge(query=question, entity_type="event",
                                               **extra)
        assert _note_of(payload) is None, (
            f"the notice fired for `entity_type='event'` (scope={spelling!r}) and its "
            f"prescription — `scope='history'` — is REFUSED for that family: "
            f"{_note_of(payload)!r}")

    # ⛔ AND THE CONFLICT SENTENCE'S SECOND REMEDY IS OFFERED ONLY WHERE IT WORKS
    # (#15583 review, P2 — measured): "drop `include_retracted` and keep the scope you
    # named" sends a caller whose `scope='history'` meets an UNserved family to a call
    # the read refuses. The guard itself must still fire there (dropping it would serve
    # the `all` read silently), so only the wording changes.
    unserved_conflict = ms.tortoise_search_knowledge(
        entity_type="event", scope=SCOPE_HISTORY, include_retracted=True)
    assert "conflicting populations" in str(unserved_conflict), (
        f"the conflict was silently resolved for an unserved family instead of "
        f"refused: {unserved_conflict!r}")
    assert "keep the scope you named" not in str(unserved_conflict), (
        f"the conflict offers a remedy the same call refuses for this family: "
        f"{unserved_conflict!r}")
    served_conflict = ms.tortoise_search_knowledge(
        entity_type="point", scope=SCOPE_HISTORY, include_retracted=True)
    assert "keep the scope you named" in str(served_conflict), (
        f"a served family lost the second remedy that DOES work for it: "
        f"{served_conflict!r}")
    # ⛔ AND ITS QUALIFIER IS PINNED (#15583 review round 7, P3 — measured): the
    # assertion above stopped at the prefix, so reverting the clause that makes the
    # remedy WORK on a `history` call carrying a `query` stayed GREEN — an unpinned
    # claim beside a pinned one, which is the defect the literal label pin exists for.
    assert "(with `query` and any ranking knob removed)" in str(served_conflict), (
        f"the remedy stops at 'keep the scope you named' without naming what must go "
        f"with it, so it sends the caller to a call the same read refuses: "
        f"{served_conflict!r}")

    refused = ms.tortoise_search_knowledge(query=question, entity_type="event",
                                           scope=SCOPE_HISTORY)
    assert "ENUMERATION of the ended records" not in str(refused), (
        f"the shared `history`+`query` sentence fired for a family the ended read does "
        f"not serve, so its remedy is a call that read rejects: {refused!r}")
    assert calls, "the door neither refused nor forwarded the call"

    # ⛔ ONE LAYER DOWN (#15583 review, P2 — measured): the SDK's own family refusal
    # used to begin "ended_scope answers for the knowledge kinds that have a lifecycle",
    # naming a parameter this door does not declare — the same class the ranking-knob
    # sentence was given for. It now renders the shared `scope` sentence, and it does so
    # BEFORE the store is opened (a caller who must fix `entity_type` should not wait on
    # a read that cannot answer). A served family keeps the dedicated `history`+`query`
    # sentence.
    from tortoise.ended import FAMILIES, enumerate_ended  # noqa: F401  (documents the home)
    from tortoise.state_intent import history_with_family_refusal

    class _ReachedTheStore(Exception):
        pass

    def _explode():
        raise _ReachedTheStore()

    bare = TortoiseSDK.__new__(TortoiseSDK)
    bare._get_proj = _explode

    with pytest.raises(ValueError) as unserved_family:
        bare.search_knowledge(question, mode="hybrid", scope=SCOPE_HISTORY,
                              entity_type="event")
    assert str(unserved_family.value) == history_with_family_refusal(
        "event", FAMILIES), (
        f"the family refusal is not the shared `scope` sentence: "
        f"{unserved_family.value}")
    assert "ended_scope" not in str(unserved_family.value), (
        f"the family refusal names the SDK's internal parameter instead of the "
        f"caller's word: {unserved_family.value}")
    with pytest.raises(ValueError) as served_family:
        bare.search_knowledge(question, mode="hybrid", scope=SCOPE_HISTORY,
                              entity_type="point")
    assert "ENUMERATION of the ended records" in str(served_family.value), (
        f"a family the ended read DOES serve lost the shared sentence: "
        f"{served_family.value}")


def test_neither_note_fires_beside_the_deprecated_alias(monkeypatch):
    """A note that describes the WRONG read is worse than no note.

    ⛔ `#15583` review, P1, measured: `include_retracted=True` floors the read to `all`
    (`sdk.py` rewrites `scope_word` to `SCOPE_ALL`), so on that path BOTH notes are
    false — the omitted one tells a caller already holding both populations to pass
    `scope='all'`, and the explicit one ("`scope='current'` names the LIVE graph") is a
    lie about a read that carried the ended rows too. The note is therefore suppressed
    on any call that carries the deprecated flag, and the read that makes the silence
    correct is asserted here, so the suppression cannot outlive the reason.
    """
    ms, calls = _door_with_a_recording_sdk(monkeypatch)
    question = "has anything we relied on been withdrawn"

    for spelling in (None, "current"):
        extra = {} if spelling is None else {"scope": spelling}
        payload = ms.tortoise_search_knowledge(query=question, include_retracted=True,
                                               **extra)
        assert calls[-1]["include_retracted"] is True, (
            f"the deprecated spelling did not reach the SDK (scope={spelling!r})")
        assert _note_of(payload) is None, (
            f"a history-shaped question carrying `include_retracted=True` "
            f"(scope={spelling!r}) carried a note describing a read it does not have: "
            f"{_note_of(payload)!r}")

    # …and the reason: that pair is served as the `all` read, which already routes.
    from tortoise.sdk import TortoiseSDK

    landed: list[dict] = []
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    sdk._tortoise_fts_query = lambda **kw: landed.append(kw) or []
    sdk.search_knowledge(question, mode="hybrid", include_retracted=True,
                         scope="current")
    assert (landed[-1].get("include_terminal") is True
            and not landed[-1].get("ended_scope")), (
        f"the pair no longer resolves to the `all` read (it must be WIDENED, not "
        f"REPLACED by an ended-only enumeration), so the suppressed note is now "
        f"hiding a real silence: {landed[-1]}")


def test_a_materialised_default_is_served_on_the_arms_without_scope():
    """`full_text`/`tag` apply `include_retracted` but NOT `scope`, and `main` served this.

    ⛔ `#15583` review, P2, measured: `_scope_as_guard` was computed AFTER
    `include_retracted` rewrote `scope_word` to `all`, so a materialised
    `scope='current'` was reported as a dropped `scope` on those two arms and the call
    was refused — where `main`'s tuple (`("scope", scope, "current")`) treats the
    advertised default as absent. The arm guard must read the word the CALLER named.
    `history` is still refused there, because serving it would answer as if it applied.

    ⛔ AND THE RULE IS "A VALUE THAT NORMALISES TO `current`", deliberately WIDER than
    `main`'s literal comparison — which refused a padded `" CURRENT "` on these arms.
    The SDK normalises the word before it means anything, so a padded spelling is the
    same population spelled untidily; refusing it would refuse a spelling the SDK's
    own `.strip().lower()` fold — and, on the MCP path, the door's — accepts, while the
    guard's only job is to refuse a population the arm cannot apply. The wider rule is
    asserted here so the comment and the behaviour cannot drift apart.
    """
    import pytest

    from tortoise.sdk import TortoiseSDK
    from tortoise.state_intent import SCOPE_CURRENT, SCOPE_HISTORY

    for mode, stub, extra in (("full_text", "list_knowledge", {}),
                              ("tag", "_query_points_by_tag", {"tag": "launch"})):
        landed: list[tuple] = []
        sdk = TortoiseSDK.__new__(TortoiseSDK)
        setattr(sdk, stub,
                lambda *a, _sink=landed, **kw: _sink.append((a, kw)) or [])
        sdk.search_knowledge(None, mode=mode, include_retracted=True,
                             scope=SCOPE_CURRENT, **extra)
        # …and the same word spelled untidily, which the SDK folds to `current`.
        sdk.search_knowledge(None, mode=mode, include_retracted=True,
                             scope="  CURRENT  ", **extra)
        assert landed, (
            f"mode={mode!r} refused `include_retracted=True` beside the advertised "
            f"default (`scope='current'`) — a call `main` served")

        with pytest.raises(ValueError) as refused:
            sdk.search_knowledge(None, mode=mode, include_retracted=True,
                                 scope=SCOPE_HISTORY, **extra)
        assert "cannot be applied on mode" in str(refused.value), (
            f"mode={mode!r} served a NAMED population `include_retracted` cannot widen: "
            f"{refused.value}")
