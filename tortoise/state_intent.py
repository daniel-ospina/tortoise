"""Which STATE population does this question ask about? (#13557, #13558).

WHY THIS MODULE EXISTS
----------------------
The capstone (#13038) measured two questions that the product could answer and
no question could reach:

* *"What are we currently committed to?"* — `search('current commitments',
  object)` returned **0 rows**, while `search('launch event', object)` returned
  the plan. The plan is live and carries its stage; it is unreachable from the
  question because the word "commitment" does not occur in its text (#13557).
* *"Has anything we relied on been withdrawn?"* — the ended read
  (`search(None, ended_scope=True)`) returned the ended records, but it only
  answered when called with **no text at all**, so the sentence a customer
  actually says never became that call; the default scope answered the question
  with two unrelated rows at score 0.0 (#13558).

Both failures are the same shape: **the answer is a state population, and the
question is text**. A text read can only answer a question about words. These
two questions are about the state of the graph — which records still stand, and
which have ended — so every word in them is a *selector of a population*, not a
term to rank rows by. Nothing in the text of "what are we committed to"
distinguishes the launch plan from the pricing decision; the fact that the plan
is a `core:plan` carrying a non-terminal stage does.

So this module is the missing **edge**, and it is deliberately the whole of it:
a deterministic, bounded, offline mapping from a QUESTION SHAPE to one of the
state populations the read path already owns —
:data:`COMMITMENTS` (``tortoise/commitments.py``) and :data:`ENDED`
(``tortoise/ended.py``). It decides nothing else.

WHAT IT DOES *NOT* DO
---------------------
- **It does not mint a vocabulary.** The populations are selected by the SAME
  determinants every other reader uses: the commitment kinds of ONTOLOGY §5
  (``strategy``/``plan``/``goal``/``target``) and the shared currency predicate
  (``live._terminal_expression`` / ``_terminal_excluded``). No status word, no
  slot literal and no visibility field is declared here, and nothing here can
  change what "current" or "ended" MEANS — it only chooses which of the two the
  question is about.
- **It does not label a fact.** Nothing in a row's content is ever classified:
  the cue table below maps *question shapes* ("has anything … been withdrawn"),
  never a noun-to-state assignment, so a note that says "we withdrew the claim"
  is still a note (#13128's rule: a phrase is not a kind).
- **It does not answer.** It returns a population name; the two modules above
  answer from the graph. There is no model call, no IO, no graph handle here —
  it is a pure function of the query string, so the routing table is testable
  offline and the read path pays two linear regex scans.
- **It does not decide the family.** ``point``/``object``/``subject`` all carry
  a lifecycle; an ``event`` has none (design §8). Whether a population exists
  for the caller's ``entity_type`` is the caller's question (the read path
  checks it against each population's own declared families), because a
  population answered for a family that has no ending is the false claim
  ``ended.py`` refuses.

WHY A QUESTION SHAPE AND NOT A KEYWORD
--------------------------------------
A keyword match alone would hijack ordinary content searches: ``search('the
meeting was cancelled')`` is a lookup for a note, not a request for the ended
population. So an ending population is selected by *question shapes* — most of
them AGGREGATIVE (a wh-word or an "anything/which" quantifier carrying an ending
word), which is exactly the shape a customer uses when they do not know which
record they are asking about — and ⛔ NOT by a keyword, nor by "a word near a
wh-word", nor by "an ending copula anywhere in the sentence".

⛔ TWO NON-AGGREGATIVE SHAPES ARE ADMITTED, and #14033 is why. This paragraph used
to say a state question is *only* aggregative, and the list below then measured
what that claim cost: two of the most obvious ways a customer asks about state
fell through to the relevance read and were served as a confident answer to a
different question. They are ``is_predicate`` (`is the onboarding flow retired?`
— a yes/no question about ONE record the caller NAMES, whose PREDICATE is the
ending; the ended population is SERVED, so the named record's row carries its
``status`` when it lands on the page) and
``list_what`` (`list what we retired` — an imperative whose `what we <verb>`
CLAUSE asks for a SET). So "names a record" is no longer by itself a refusal:
`is the X retired?` routes because the participle is the question's predicate,
while `onboarding flow retired` (no predicate to ask about) and `show me the
retired onboarding flow` (an imperative naming ONE record) keep the text read
they always had.

⛔ AND THE WORD MUST BE THE ENDED-STATE FORM: ``ended``, not ``end``;
``withdrawn``, not ``withdraw``. The first cut matched the bare verbs and the bare
noun, and review measured what that costs: ``what is the end date of the
contract``, ``what front end framework do we use`` and ``what happens if I
withdraw consent`` all returned the whole ended population instead of matching
rows, and ``commitments due this week`` returned every live commitment with the
caller's own constraint dropped. A cue is therefore (a) a shape that ASKS FOR A
SET and (b) a word that names a state already reached. Both halves are pinned in
``tests/test_13557_13558_reachable_reads.py`` — the negative controls are the
measured misroutes, not invented ones.

DELIBERATE BOUNDARY — "what was planned and never happened?"
-----------------------------------------------------------
That is a plan-versus-occurrence question, and it is NOT routed here. The ended
population answers "what ended, and how"; it cannot answer "did it happen",
because a plan whose terminal stage is ``held``/``completed`` ended AND happened.
Answering the never-happened question with the ended population would return
occurrences as misses — a wrong answer that looks right, which is worse than the
0 rows it replaces. The occurrence test is ``planned_occurrence.
OCCURRENCE_EVENT_KINDS`` (#13128) and the question keeps its own issue.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

# ── the populations a question may select ───────────────────────────────────
#: The live commitment-state population — every record still standing whose KIND
#: is a commitment kind, with the stage it stands on (``tortoise/commitments.py``).
COMMITMENTS = "commitments"
#: The ended population — every record the shared currency predicate treats as
#: ended, with how each ended (``tortoise/ended.py``).
ENDED = "ended"

#: The closed set, mapped to the module that ANSWERS each population — the
#: population's one home. Declared as data so the docstring above, the detector,
#: the read path and the routing test cannot drift apart.
POPULATIONS: dict[str, str] = {
    # the live commitments — kind + stage
    COMMITMENTS: "tortoise.commitments",
    # the ended records and how each ended
    ENDED: "tortoise.ended",
}

# ── `scope=` — the caller-named population (owner decision 2026-12-07, #4282) ─
#: Which population the SEARCH DOOR answers from, named by the caller in one
#: word. This is the capability the router used to guess at: the router stays as
#: a SAFETY NET (a history-shaped question whose caller never heard of `scope=`
#: still reaches the ended population), but the word is the CONTRACT — which is
#: what lets the served description shed the worked phrasings (#15521).
#:
#: ``SCOPE_CURRENT`` is what an OMITTED word means: EXACTLY the read an existing
#: caller gets, in which the state router still fires on a history-shaped question
#: because that was the shipped behaviour of the default call (#13557/#13558).
#: It is not a behaviour change; it is the same silence made sayable in one line
#: (:data:`SCOPE_OMITTED_LINE`). ⛔ Passed EXPLICITLY, ``current`` means what the
#: served help advertises — the LIVE graph, no routing of the ENDED population — so a
#: caller who names the word to force a live read gets one. That distinction is why the
#: read path takes ``None`` for "not given" rather than defaulting the word in the
#: signature. ⛔ IT IS THE **ENDED** ROUTE ONLY (#15583 review, P1 — measured): the
#: router serves TWO populations and the COMMITMENTS one is LIVE, so a commitment
#: question still routes under this word — the word names the LIVE graph, and that
#: population IS live.
SCOPE_CURRENT = "current"
#: The ended population — every record the shared currency predicate treats as
#: ended, with how each ended. The population :data:`ENDED` names. ⛔ It is an
#: EVOLUTION/enumeration read, so it cannot carry a `query` — see
#: :func:`history_with_query_refusal`.
SCOPE_HISTORY = "history"
#: Both, mixed: the live read widened to INCLUDE the ended rows. This is what
#: the door's own ``include_retracted=True`` has always forwarded as, and it is
#: the value that answers a TEXT question across both populations.
SCOPE_ALL = "all"
#: The closed set, in the order a refusal names it. ONE home: the served schema's
#: `enum` is read from here, so the advertised set and the accepted set cannot
#: drift apart.
SCOPES: tuple[str, ...] = (SCOPE_CURRENT, SCOPE_HISTORY, SCOPE_ALL)

#: The one line a reply carries when a history-shaped question was answered and
#: the caller never named a `scope=` (owner decision 2026-12-07, condition 1:
#: "omitting it must never be wrong silently").
#:
#: ⛔ IT NAMES THE WORD, because naming the word is the whole point: the caller
#: learns the explicit spelling from the reply that used the implicit one, which
#: is the only place they are certain to read. ONE line, not a paragraph — the
#: router's eight-hundred-token how-to is what #15521 removed from the surface,
#: and re-introducing it here would hand it straight back.
#:
#: ⛔ AND IT OFFERS ONLY WHAT WILL WORK (#15563 review, P1). The note fires on a
#: call that CARRIES a query, and `scope='history'` refuses a query (it is an
#: enumeration) — so the first cut's remedy was a call the door then refused,
#: which is worse than no note. `all` is the value that answers a text question
#: across both populations, so that is what the note prescribes.
SCOPE_OMITTED_LINE = (
    f"`scope` was not given and this looks like a history question: "
    f"`scope='{SCOPE_ALL}'` searches both populations, and "
    f"`scope='{SCOPE_HISTORY}'` ENUMERATES the ended records (omit `query` and any "
    f"ranking knob for it).")

#: The one line a reply carries when a history-shaped question was answered with an
#: EXPLICIT ``scope='current'`` — the same silence, closed for the other spelling.
#:
#: ⛔ IT EXISTS BECAUSE THE SERVED SCHEMA ADVERTISES `current` AS THE `default`
#: (#15563 review, P1 — measured). `current` is the schema's `default: "current"`, so a
#: client that MATERIALISES the advertised default sends the EXPLICIT word — and an
#: explicit ``current`` suppresses the ENDED route (#15583 review, P1: the LIVE
#: commitments population still routes), while an omission keeps it. Two
#: spellings of "the default" therefore get two different reads, and the first cut said
#: nothing about the difference on the reply: measured through the live door,
#: ``omitted -> scopeNote: "`scope` was not given …"`` against
#: ``explicit current -> scopeNote: None``. That is condition 1's silence
#: ("omitting it must never be wrong silently") reintroduced one spelling over.
#:
#: ⛔ NOT :data:`SCOPE_OMITTED_LINE`. That line BEGINS "`scope` was not given", which is
#: FALSE for this caller — and a wrong cause is worse than no note, the same rule that
#: keeps the notice from claiming the ended population was read. This line names the
#: word the caller forced, so the reply says which read they are holding.
SCOPE_CURRENT_LINE = (
    # ⛔ IT DOES NOT SAY **WHY** (#15583 review, P2 — measured): the note also fires on a
    # call carrying a ranking knob, and a knob keeps the read un-routed whatever the
    # caller named — so "was not routed" as a CAUSE would be false there. What is
    # certain is the read: naming this word means the ended records are not served.
    f"`scope='{SCOPE_CURRENT}'` names the LIVE graph, so a history-shaped question "
    f"is NOT served from the ended records: "
    f"`scope='{SCOPE_ALL}'` searches both populations, and "
    f"`scope='{SCOPE_HISTORY}'` ENUMERATES the ended records (omit `query` and any "
    f"ranking knob for it).")

#: `include_retracted` is this door's OLD spelling of ``scope='all'``. It stays
#: served for a deprecation window so an existing call keeps its read, and the
#: schema help says both things (that it works, and that it is the old spelling)
#: — an unlabelled second spelling is the overlap that costs an agent accuracy
#: (owner decision 2026-12-07, condition 2).
#:
#: ⛔ This constant IS the served label (`tool_registry` reads it) — one home, so
#: the deprecation note and the value it names cannot drift.
#:
#: ⛔ IT IS SCOPED TO THE ARM WHERE THE REPLACEMENT EXISTS (#15583 review, P2 —
#: measured). "prefer `scope=`" was FALSE on the two enumeration arms: `full_text` and
#: `tag` APPLY `include_retracted` and REFUSE `scope=`, so the label sent a caller to a
#: call the same tool rejects. A label has to say where the synonym is a synonym.
#:
#: ⛔ AND "REFUSE `scope=`" WAS ITSELF TOO BROAD (#15583 review round 3, P2 —
#: measured). Those arms refuse `scope='all'` and `scope='history'`, but they SERVE
#: `scope='current'` — the schema's advertised `default`, which an arm without
#: `scope` already answers (see `search_knowledge`'s `_scope_as_guard`, which is
#: cleared for exactly that word) and which `main` served. So the reason clause names
#: the two values it actually refuses, because a caller who materialises the
#: advertised default must not read this sentence as "my call will error".
INCLUDE_RETRACTED_IS_DEPRECATED_ALIAS = (
    f"DEPRECATED spelling of `scope='{SCOPE_ALL}'` in `mode='hybrid'` — same read "
    f"there; on the enumeration arms (`full_text`/`tag`) it is the ONLY ended-rows "
    f"switch, because those arms refuse `scope='{SCOPE_ALL}'` and "
    f"`scope='{SCOPE_HISTORY}'` (the advertised default `scope='{SCOPE_CURRENT}'` is "
    f"served there and reads the live graph). Kept for a deprecation window.")


def history_with_query_refusal(include_retracted: bool = False) -> str:
    """The three-part refusal for ``scope='history'`` carried with a `query`.

    ⛔ THE REFUSAL IS THE HONEST ANSWER, not a defect (#15563 review, P1 measured
    the alternative). `history` maps to the SDK's ``ended_scope``, which is a STATE
    ENUMERATION: it answers "what ended, and how" from the records' own state, so
    there is no text leg to rank a query with. Serving the query anyway would be
    the #15429 accepted-and-dropped class — a plausible page for a question that
    was never asked — and answering relevance-rows-with-ended-included instead
    would silently answer a DIFFERENT question. So it refuses, and the third part
    names the value that does what the caller wanted.

    ⛔ ONE home, so the door and the SDK cannot word it differently. Without it the
    caller met the SDK's internal `ended_scope` sentence, which names a parameter
    this door does not expose and never mentions `scope`.

    ⛔ AND THE ENUMERATION REMEDY NAMES A KNOB AND AN ALIAS THAT MAY BE IN THE WAY
    (#15583 review, P2 — measured): "keep `scope='history'` and OMIT `query`" is
    refused for a caller who ALSO carries a ranking knob, and for a caller who also
    carried the deprecated `include_retracted=True` it lands in the conflict sentence
    (that alias and a named `history` ask for two populations at once). Following a
    remedy must not lead to another refusal THIS FAMILY CAN SEE: `offset` is outside it
    (no `hybrid` read applies one) and is covered by the arm guard's own message, which
    names where it IS applied.
    """
    # ⛔ NAMES WHAT ELSE IS IN THE WAY, not only `query` (#15583 review, P2 — measured):
    # a caller who also carries the alias is sent to the conflict sentence by the
    # "keep `history`" remedy, i.e. into a second refusal.
    drop = ("OMIT `query`, any ranking knob and `include_retracted`"
            if include_retracted else "OMIT `query` and any ranking knob")
    return (
        f"`scope='{SCOPE_HISTORY}'` was refused: it is an ENUMERATION of the "
        f"ended records, so it cannot apply a text `query` — there is no "
        f"relevance leg over that population. To search text across both "
        f"populations pass `scope='{SCOPE_ALL}'`; to page the ended records "
        f"themselves, keep `scope='{SCOPE_HISTORY}'` and {drop} (that read "
        f"is not ranked; narrow with `entity_type=`/`kind=`, bound with `limit=`).")


def history_with_family_refusal(entity_type: object,
                                families: Iterable[str]) -> str:
    """The three-part refusal for ``scope='history'`` on a family it does not serve.

    ⛔ IT NAMES THE WORD THE CALLER PASSED (#15583 review, P2 — measured). The read's
    own sentence begins "ended_scope answers for the knowledge kinds that have a
    lifecycle …", and `scope='history'` puts that parameter on a surface that does not
    expose it — the same defect the ranking-knob sentence was given for, left live on
    the family axis.

    ``families`` is an ARGUMENT rather than an import: this module is stdlib-only on
    purpose (``tortoise.ended`` is the one home of that table, and importing it here
    would put a read module on this module's import path for a sentence).
    """
    return (
        f"`scope='{SCOPE_HISTORY}'` was refused: the ended population exists only for "
        f"the knowledge kinds that have a lifecycle "
        f"({', '.join(sorted(families))}) — not {entity_type!r}. An Event's ending is "
        f"the DECISION lifecycle's (`endedAt`/`status`), and an Operator, a Source or a "
        f"Document (which IS a Source) has no ending here at all. Pass one of those "
        f"`entity_type=` values "
        f"(with `query` and any ranking knob omitted — that population is "
        f"enumerated, not searched), or ask a relevance question with "
        f"`scope='{SCOPE_ALL}'`.")


def history_with_knobs_refusal(applied: list[str]) -> str:
    """The three-part refusal for ``scope='history'`` carried with a RANKING knob.

    ⛔ IT NAMES THE WORD THE CALLER PASSED (#15583 review, P1 — measured). The SDK's
    ``ended_scope`` sentence was the only one for this case, and `scope='history'` puts
    that parameter on a surface that does not expose it: a caller who sent
    ``scope='history'`` + ``min_confidence=0.5`` was told to "drop ended_scope", a word
    they never used. The door carries no `scope`-level guard for these knobs on
    purpose: the list of retrieval knobs has ONE home (the SDK's ``_retrieval_knobs``),
    and a second list at the door is the #2901 defect this codebase refuses.

    ⛔ SEPARATE FROM :func:`history_with_query_refusal`, because the remedy differs. A
    `query` beside `history` has a text answer (`scope='all'` searches both); a ranking
    knob has NO meaning over an enumeration — that population is not ranked — so the
    only fixes are to drop the knob or ask a relevance question.

    ONE home, so the SDK — the only site that can see the knob list — cannot word it
    differently from anything else.
    """
    names = ", ".join(f"`{name}=`" for name in applied)
    one = len(applied) == 1
    return (
        f"`scope='{SCOPE_HISTORY}'` was refused: it is an ENUMERATION of the ended "
        f"records, so it cannot apply {names} — that population is not ranked. Drop "
        f"{'that knob' if one else 'those knobs'} and keep "
        f"`scope='{SCOPE_HISTORY}'` (narrow with `entity_type=`/`kind=`, bound with "
        f"`limit=`), or ask a text question with `scope='{SCOPE_ALL}'`.")


def include_retracted_conflict_refusal(value: object,
                                       history_served: bool = True) -> str:
    """The three-part refusal for ``include_retracted=True`` beside a scope it contradicts.

    `include_retracted` is the deprecated spelling of ``scope='all'``, so naming a
    DIFFERENT population beside it asks for two things at once. Picking one silently
    is the wrong-answer class the arm guard refuses elsewhere (#15563 review, P2:
    only the `history` pair was refused, and `current` was silently overridden to
    `all`).

    ⛔ IT DOES NOT FIRE FOR ``current`` (#15563 review, P1 — measured). ``current`` is
    the schema's advertised ``default``, so a client that MATERIALISES that default
    named nothing of its own — and `main` served the pair as ``all``. Refusing it broke
    a call that worked, against owner decision condition 2, so the advertised default
    is resolved as it always was and this sentence is reserved for a value no client
    can restate by materialising a default.
    ⛔ ITS SECOND REMEDY IS OFFERED ONLY WHERE IT WORKS (#15583 review, P2 —
    measured). "drop `include_retracted` and keep the scope you named" sends a caller
    whose `scope='history'` meets an unserved family (`event`/`operator`/`source`) to a
    call `enumerate_ended` refuses — the two-hop repair this whole family of sentences
    exists to remove. The guard itself must still fire there (dropping it would serve
    the `all` read silently), so the fix is the WORDING: one remedy, which always works.
    """
    # ⛔ AND THE SECOND REMEDY NAMES EVERYTHING IT NEEDS (#15583 review, P2 — measured):
    # `scope='history'` beside a RANKING KNOB is refused, so "keep the scope you named"
    # alone lands the caller in that sentence — the same two-hop its sibling sentences
    # were given their clause for.
    keep = (", or drop `include_retracted` and keep the scope you named (with `query` "
            "and any ranking knob removed)" if history_served else ".")
    return (
        f"conflicting populations: `include_retracted=True` is the deprecated "
        f"spelling of `scope='{SCOPE_ALL}'`, but `scope={value!r}` names a "
        f"different one. Pass `scope='{SCOPE_ALL}'` for both{keep}")


def unknown_scope_refusal(value: object) -> str:
    """The three-part refusal for a `scope=` outside :data:`SCOPES` (#10183 Rule 2).

    ONE home, so the SDK arm guard and the MCP door cannot word it differently —
    a caller who sees a different sentence depending on which door they reached
    cannot tell a different RULE from a different wording.
    """
    return (
        f"`scope` was refused: {value!r} is not a population this read can "
        f"answer from. Valid values: "
        f"{', '.join(repr(s) for s in SCOPES)} "
        f"(`{SCOPE_CURRENT}` = the live graph; "
        f"`{SCOPE_HISTORY}` = the ended records, enumerated; "
        f"`{SCOPE_ALL}` = both). Pass one of those, or omit `scope` for the "
        f"default read.")

# ── the cue table ───────────────────────────────────────────────────────────
#: The ENDING words of the model, as a spelling family — every member in its
#: **ENDED-STATE** form (a past participle). The bare verbs ("end", "withdraw",
#: "retract", "cancel") are how English talks about dates, boundaries and
#: actions, and matching them was the first cut's measured P0.
#:
#: The set is ``live.TERMINAL_EXCLUDED_STATUSES`` as a customer says it
#: (``retracted``, ``superseded``, ``archived``, ``deprecated``) plus the
#: plain-English endings for one with no single status word (``withdrawn``,
#: ``retired``, ``abandoned``, ``cancelled``, ``ended``). ⛔ It is a *detector*
#: vocabulary, never a state vocabulary: nothing here is written to a row or
#: compared with one — the population itself is selected by the predicate
#: (``ended.py``). ``tests/test_13557_13558_reachable_reads.py`` holds it to
#: ``live.TERMINAL_EXCLUDED_STATUSES`` so the two cannot drift.
#:
#: ⛔ THE FOLD THE SHAPES SEE RUNS THROUGH THIS, and it exists so the regexes do
#: not have to know about typography. It is deliberately CATEGORY-based rather
#: than a list: enumerating "the dashes" is how 19 of Unicode's 26 ``Pd`` code
#: points were missed (the table below names only 7 of the 26), and the soft hyphen
#: is not one of them — U+00AD is category ``Cf`` and folds to a SPACE under the
#: format rule below, not to ``-``. Each of these silently turned a routable state
#: question into `0 rows`. Rules, in order:
#:
#: * ``Pd`` (any dash or hyphen) -> ``-``. A dash is punctuation the shapes keep:
#:   `-` is a member of the head-noun token class, and `committed_to`'s terminator depends on the
#:   character still being there (folding it to a SPACE was a measured P0).
#: * the quote set -> ``'`` (U+2018/2019/201A/201B, U+02BC, U+FF07);
#: * ``Cf`` (zero-width/format characters) -> a SPACE, ⛔ not dropped: dropping
#:   JOINS the characters either side, so `plan` + U+00AD + `not` became one token
#:   starting with `plan`, bypassing every negation arm at once (measured across
#:   all 170 `Cf` code points). A space keeps `all<U+00AD>hands` routable and
#:   `plan<U+00AD>not` refusable.
#:
#: The ASCII fast path keeps the common case free: the table handles the usual
#: suspects and the per-character category pass only runs when the result is
#: still non-ASCII. NFC/lowercasing happen at the call site, after this.
_TYPOGRAPHIC_FOLD = {
    0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'",
    0x02BC: "'", 0xFF07: "'",
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-",
    0x2015: "-", 0x2212: "-", 0xFF0D: "-",
}


def _fold_typography(text: str) -> str:
    """Fold typographic punctuation; turn zero-width characters into spaces."""
    folded = text.translate(_TYPOGRAPHIC_FOLD)
    if folded.isascii():
        return folded
    out: list[str] = []
    for ch in folded:
        if ch > "\x7f":
            category = unicodedata.category(ch)
            if category == "Pd":
                out.append("-")
                continue
            if category == "Cf":
                # ⛔ A SPACE, NOT DROPPED. Dropping joins the characters either
                # side, so `plan` + U+00AD + `not` became the single token
                # `plannot` — which starts with `plan`, not `not`, so EVERY
                # negation arm was bypassed at once and the polarity-INVERTED
                # population was served (measured across all 170 `Cf` code
                # points, review cycle 9). A space keeps `all<U+00AD>hands`
                # routable as two words and keeps `plan<U+00AD>not` refusable.
                out.append(" ")
                continue
        out.append(ch)
    return "".join(out)


_ENDING_WORDS = (
    r"withdrawn"
    r"|retracted"
    r"|superseded"
    r"|deprecated"
    r"|retired"
    r"|abandoned"
    r"|archived"
    r"|cancell?ed"
    r"|ended"
)

#: One word of the subject NP.
#: ⛔ A hyphen or an apostrophe is an ordinary spelling INSIDE a head noun
#: (`company's`, `all-hands`, `e-mail`), not a clause boundary — a `[a-z0-9]+` run
#: refuses those spellings and answers `0 rows`, because the relevance read
#: excludes terminal statuses.
#:
#: ⛔ AND THE CLASS IS EVERY APOSTROPHE AND EVERY LETTER, not the ASCII ones: the
#: smart apostrophe in `company’s` (U+2019 — what macOS/iOS/Word produce when prose
#: is pasted into a search box) and an accented head noun (`naïve`, `café`) are the
#: same ordinary spellings the paragraph above is about, and an ASCII-only
#: `[a-z0-9'-]*` answered `0 rows` for each (measured, PR #14491 review P2) — the
#: #14033 fallthrough, in the spelling a real caller is most likely to send.
#: Admitting the full letter class costs nothing here because
#: `detect_state_question` LOWERCASES and whitespace-collapses the query before any
#: shape is tried, so no case-folding assumption is smuggled in.
#:
#: ⛔ THE TYPOGRAPHIC VARIANTS ARE FOLDED AT THE BOUNDARY, NOT ENUMERATED HERE. A
#: character class that lists every spelling of an apostrophe and a hyphen is a
#: losing game — the U+2010..U+2014 dashes and a decomposed (NFD) accent each
#: answered `0 rows` while U+2019 and the ASCII forms routed (review cycle 3, P2).
#: `detect_state_question` now TRANSLATES those code points and NFC-normalises
#: before any shape is tried (⛔ NFC, not NFKC — a compatibility fold breaks
#: fractions), so the fold is the single place that knows about typography. ⛔ EVERY
#: dash folds to `-`, separators included (`_TYPOGRAPHIC_FOLD`:
#: 0x2010..0x2015, 0x2212, 0xFF0D -> `-`) — not to a space, and the distinction
#: matters: a space-fold breaks `committed_to`'s appositive terminator, and a `-`
#: that stays a JOINER is what let a dash re-attach a stop word to the head noun
#: (the `_NP_DASH_BOUNDARY` note below). The `’` member is a redundant safety net,
#: kept because it costs nothing and because the guarded token class below still
#: admits it.

#: What a ``is_predicate`` subject NP's word run may NOT cross. A word run alone
#: admits a relative clause whose own finite verb then reads as the question's
#: predicate, and there are TWO spellings of that clause:
#:
#: * with an OVERT marker — `is the report that legal archived`, `is the ticket
#:   which support cancelled`, `is the doc where we archived it`;
#: * with NO marker at all — a zero relative, which is the same clause with the
#:   relativiser elided: `is the plan the team abandoned`, `is the data we
#:   retired`, `is the claim finance retracted`, `is the ticket they deprecated`.
#:   Measured on the marker-only guard: all four routed, i.e. the guard closed one
#:   spelling and left the other open.
#:
#: A clause can be neither the head noun nor a word inside it, so the run stops
#: at a relativiser AND at the subject a zero relative puts where the head noun's
#: own modifier would be — a determiner, a pronoun, or an indefinite/quantified
#: subject (`is the plan anyone abandoned`, `is the ticket both teams cancelled`).
#:
#: ⛔ AND IT STOPS AT A PREDICATE MODIFIER, which is a DIFFERENT failure from the
#: clause one: the words between the head noun and the ending can only modify the
#: PREDICATE, and each of the three classes below changes what the question asks.
#: Measured before this guard (PR #14491 review, P1/P2) — every row routed:
#:
#: * NEGATION (`not`, `never`, `neither`, `nor`, `longer`, the contracted
#:   auxiliaries matched as the SUFFIX `…n't`, and the approximatives
#:   `hardly`/`barely`/`scarcely`/`rarely`) — `is the plan not
#:   cancelled` was answered with the population of CANCELLED records, the
#:   polarity-INVERTED answer, which is the #14033 defect class exactly. `no`
#:   is left in the run by the residual below (it is an ordinary noun modifier),
#:   so the `no longer` spelling is stopped by its own token rather than by `no`.
#:   ⛔ AND THE APPROXIMATIVE NEGATORS (`hardly`, `barely`, `scarcely`, `far from`,
#:   `anything but`) stop ONLY WHERE THEY MODIFY THE ENDING: they leaked `is the
#:   plan hardly cancelled` to the same polarity-INVERTED population (P1), but they
#:   are also ordinary ADJECTIVE modifiers inside the NP, so a flat stop word
#:   would refuse `is the barely visible notice archived` — a real state question.
#:   The guard's POSITION is the whole point, and it costs no recall;
#: * FUTURITY / INTENT (`to`, and the PROGRESSIVE `being`) —
#:   `is the v2 api to be retired` asks about something that has NOT ended, and
#:   the ended population can only answer it with records that have;
#:   `is the report being archived` is an action in flight, which the population
#:   cannot represent at all. ⛔ THE INFINITIVE IS STOPPED BY THE FRAME
#:   `to|going|about|due|scheduled (to) be`, and the FRAME is the load-bearing
#:   part: measured, dropping it (with `being` left in the list) routes all six
#:   pinned futurity rows, while a bare `be` alternative routes nothing it alone
#:   can reach — every infinitive that survives to this tail anchor carries the
#:   marker in front of it. So the frame is what does the work and `be` is
#:   deliberately NOT a separate stop word: as a slot-2 token it is
#:   un-falsifiable (nothing reaches it that the frame does not already stop).
#:   ⛔ An `is the be all plan archived` argument does NOT pay for it — that
#:   spelling sits in the HEAD slot, where `_NP_STOP` never applies at all (see
#:   the note below), so citing it confuses the two slots. The words are kept
#:   INSIDE the frame because
#:   `due`/`going` are ordinary head-noun modifiers in the second slot:
#:   `is the annual due diligence report archived` and `is the current going
#:   concern note archived` still route;
#: * DISJUNCTION (`or`) — `is the ticket still open or cancelled` asks about two
#:   states at once, and one population cannot answer both.
#:
#: ⛔ NO RECALL IS LOST IN THE AFFIRMATIVE-MODIFIER CLASS, and that is measured
#: rather than assumed: `is the claim already archived`, `is the ticket still
#: archived` and `is the report already withdrawn` still route, and adding
#: `yet|still|already` as well would close the same class while refusing those
#: three — so this is the narrower list. ⛔ AND THE COST IS STATED, because a
#: linker word is also an ordinary NOUN: `is the do while loop deprecated` and
#: `is the before after comparison archived` keep the relevance read now. They are
#: rare spellings and the alternative is a polarity-inverted answer to a negation,
#: so the trade is taken here rather than hidden; the FRAME words (`to|due|
#: scheduled|going|about` introducing `be`) and the `of`-complement apply only in
#: their frame, which is why `is the go to market plan archived` and
#: `is the list of open tickets archived` still route
#: (``STOP_WORDS_KEEP_THIS_RECALL``).
#: ⛔ IT APPLIES FROM THE SECOND WORD ON, never to the head noun: `it` and `us`
#: are ordinary head nouns in this product's own vocabulary (`is our IT platform
#: retired`, `is the US footprint archived`), and the head-noun slot is not a
#: place a zero relative's subject can stand.
#:
#: ⛔ THE RESIDUALS ARE STATED, NOT HIDDEN, and there are THIRTEEN — the fourteen
#: bullets below minus the last, which declares itself CLOSED and is kept only as a
#: record of a cost this branch removed. Count the bullets, not this sentence: it has been
#: stale at every round, including the round that added two bullets above the old
#: numbering and left every cross-reference behind. The numbers used by
#: ``tests/test_14033_state_cue_gap.py`` are the BULLET ORDINALS.
#:
#: * a zero relative whose subject is a BARE NOUN (`is the claim finance
#:   retracted`) is lexically identical to a two-word head noun plus a predicate
#:   (`is the onboarding flow retired?`), so no word list separates them without
#:   becoming the noun→route assignment #13128 refuses;
#: * `all|some|any|no` are left in the run on purpose — each is also an ordinary
#:   noun MODIFIER, and the cost is visible only in a non-head slot where it
#:   really does the modifying: `is the onboarding all hands meeting cancelled`
#:   routes at this head and refuses once `all` is a stop word. (A head-slot
#:   example would prove nothing: the stop never applies to word one.);
#: * so are the NUMERALS, for the same reason and in the same slot — the modifier
#:   use is `is the onboarding two day workshop cancelled` (which refuses once a
#:   numeral is a stop word), and the clause-subject spelling it keeps is
#:   `is the report one team archived`;
#: * AND THE SUBJECT NEED NOT NAME A RECORD AT ALL: a yes/no question about a
#:   TIME SPAN — `is the quarter ended`, `is the deadline ended`, `is the sprint
#:   ended` — routes, and the ended population answers a calendar question with
#:   our ended records. No word list separates `quarter` from a record name
#:   without becoming the same noun→route assignment, so this is disclosed rather
#:   than closed; the tail anchor still refuses the windowed spellings
#:   (`is the quarter ended in Q3`);
#: * THE PRESENT-PERFECT YES/NO SPELLING OF THE SAME QUESTION DOES NOT ROUTE:
#:   `has the onboarding flow been retired?` and `has our pricing decision been
#:   withdrawn` keep the relevance read, because ``existence`` requires an
#:   existential quantifier after the auxiliary (`has ANYTHING … been retired`).
#:   That is #14033's own defect class in one more spelling, stated here rather
#:   than left to be rediscovered;
#: * SO DOES AN IMPERATIVE THAT IS NOT `list`: `show me what we retired`,
#:   `show what we retired` and `tell me what we retired` keep the relevance read
#:   — ``list_what`` is anchored on `^list\s+`, although the discriminator this
#:   module states is the `what we <verb>` CLAUSE and not the imperative mood. The
#:   anchor is the narrower claim and the prose is wider than the code: this bullet
#:   is the record of that.
#: * AND A HEAD NOUN JOINED BY `or` IS REFUSED — `is the sales or marketing plan
#:   archived` keeps the relevance read. A coordinator INSIDE the NP is lexically
#:   identical to the disjunctive PREDICATE the `or` stop exists to close
#:   (`is the plan live or already cancelled`), and the precision contract says a
#:   shape that could go either way does not fire. The cost is not new either:
#:   `is_predicate` did not exist on the base module, which refused the same
#:   string. It is disclosed here so a later round does not present it as a find.
#: * AND THE APPROXIMATIVE NEGATORS ARE CLOSED ONLY ACROSS ONE CLOSED-CLASS
#:   WORD. The arm below is positional (see its note): the negator stops the run
#:   only when the ENDING follows it, optionally across an auxiliary or a
#:   negation-flavoured adverbial (`been|ever|yet`). So `is the plan hardly
#:   cancelled`, `… hardly been cancelled`, `… hardly ever cancelled` and
#:   `… hardly-ever cancelled` all REFUSE — but once TWO words intervene,
#:   `is the plan hardly at all cancelled` ROUTES TO THE ENDED POPULATION, i.e.
#:   the question is answered with the records that ARE cancelled. ⛔ THAT IS THE
#:   POLARITY-INVERTED ANSWER, NOT A SAFE MISS — do not read this residual as
#:   "the caller keeps the relevance read". Widening the window is NOT the fix:
#:   it refuses `is the old barely visible notice archived` and `is the service
#:   hardly used archived`, real state questions whose negator modifies a noun.
#:   The trade is therefore taken and stated — the guard needs the negator
#:   adjacent to the predicate.
#: * AND THE NEGATOR LIST IS NOT THE WHOLE LANGUAGE. It is the closed class this
#:   module stops, not a complete negation grammar: MULTI-WORD negators outside
#:   it route with inverted polarity — `is the plan by no means cancelled`, `is
#:   the plan nowhere near cancelled`, `is the plan in no way archived`, `is the
#:   plan nothing like cancelled` all reach the CANCELLED/ENDED population. So
#:   does a modal (`is the plan will be cancelled`) — `will` is deliberately NOT
#:   a stop word because it is an ordinary noun modifier in this product's
#:   vocabulary (`estate will probate`). Chasing the rest of English's negation
#:   is the unbounded word-list shape #13128 refuses, so this is disclosed rather
#:   than closed;
#: * AND `is_predicate` REQUIRES A DETERMINER after the copula, so a yes/no
#:   question whose subject is a BARE NOUN, a bare PLURAL, or a PROPER-NOUN
#:   possessive is refused — `is pricing retired`, `are endpoints deprecated`,
#:   `is Acme's plan archived`, `is Dan's plan retired` all answer `None` (the
#:   relevance read, which excludes terminal statuses: `0 rows`, this module's
#:   own defect class). ⛔ The proper-noun case is the sharpest, because the head-noun token class
#:   was widened FOR possessive head nouns and `is the company's policy archived`
#:   routes — only the determiner stands in the way of `is Acme's plan archived`.
#:   It is disclosed rather than widened because the determiner is what keeps the
#:   shape to a NAMED record: admitting any bare word also admits `is it retired`
#:   and `is he cancelled`, which are boolean questions about something that is
#:   not a record at all, and that precision trade needs its own measurement
#:   rather than being taken inside a cue-gap fix (PR #14491 review cycle 8).
#: * THE CONTRACTED WH-COPULA IS NOT IN A SHAPE: `what's been withdrawn` and
#:   `whats ended` answer `None` while `what has been withdrawn` and `what ended`
#:   route. `is_predicate` handles `n't`, but no shape handles `what's`; this is
#:   the same defect class as the present-perfect bullet above and is stated for
#:   the same reason;
#: * AND A THIRD-PARTY SUBJECT IS REFUSED by the `do_support` shape, which is
#:   restricted to `we|i`: `what did legal archive`, `what has legal archived` and
#:   `which claims did legal retract` all answer `None`. Widening it admits any
#:   noun phrase as the actor, which is the trade the `we|i` restriction exists to
#:   refuse, so this is disclosed rather than closed;
#: * AND AN ATTRIBUTIVE ENDING WORD IN THE **HEAD** SLOT IS REFUSED by the
#:   head-noun guard: `is the deprecated api migration guide archived`,
#:   `is the retired employees list archived` and
#:   `is the superseded-policy document archived` answer `None`. They routed to
#:   `ended` before the guard, which was a REGRESSION against `main` — a content
#:   lookup served the ended population. A safe miss is the deliberate trade;
#: * A DASH-JOINED COMPOUND WHOSE SEGMENT IS A STOP WORD **ROUTES** — this was a
#:   disclosed recall cost (#14) and it is now CLOSED, so it is recorded here rather than
#:   left in the residual list. The first cut of the guard refused a dash on the stop
#:   word ALONE, which gave back `is the state-of-the-art model retired`, `… the
#:   all-or-nothing plan archived`, `… the everything-or-nothing plan archived`, `… the
#:   do-it-yourself plan archived`, `… the once-in-a-lifetime plan archived` and `… the
#:   take-it-or-leave-it plan archived` (all `None`, i.e. `0 rows`). The guard is now
#:   predicate-anchored, so all six route — together with `not-for-profit` — while the
#:   hole the old disclosure used to justify the cost stays shut: `is the
#:   plan—not—really cancelled`, `…—not actually cancelled` and `…—never really archived`
#:   are still refused, because the adverbs live INSIDE `_NP_DASH_AUX`. Pinned as
#:   `DASH_JOINED_COMPOUND_FORMERLY_REFUSED` / `DASH_JOINED_NEGATION_REFUSED` in
#:   `tests/test_14033_state_cue_gap.py`. ⛔ WHAT STILL KEEPS THE RELEVANCE READ is the
#:   half whose tail IS predicate-shaped, where the guard cannot tell the compound from
#:   the predicate — `is the list-of-retired-services view archived` (the `of`-complement
#:   arm), `is the going-to-be-cancelled plan archived` and `is the
#:   about-to-be-archived list archived` (the futurity frame) — a SAFE MISS, pinned as
#:   `DASH_JOINED_COMPOUND_STILL_REFUSED`. ⛔ AND THE OTHER REMAINING EDGE is an adverb
#:   OUTSIDE the closed list (`is the plan—only partly cancelled` routes): `_NP_DASH_AUX`
#:   is a deliberate closed list — widening it to the token class would swallow
#:   `not-for-profit` — so the rest of the adverb space is a residual, not a closed class.
#:   ⛔ THE r9 PIN MOVED WITH THIS, not after it: the test
#:   `test_a_stop_word_compound_is_the_stated_cost_of_the_guarded_token` asserted the
#:   opposite of this paragraph and was left RED at `1f9dfd0452`; it is now
#:   `test_the_dash_guard_splits_only_a_predicate_shaped_tail`.

_NP_STOP_BODY = (
    r"(?:that|which|who|whom|whose|where|when"
    r"|the|a|an|this|these|those|our|your|their|its|my"
    r"|we|us|i|they|them|he|she|you|it"
    r"|anyone|anybody|someone|somebody|everyone|everybody|nobody"
    r"|whoever|whatever|whichever|such"
    # predicate modifiers — negation, futurity/intent, disjunction (see the note
    # above: each one changes what the question asks, and a negated predicate is
    # answered with the polarity-INVERTED population)
    # ⛔ `no` IS NOT A STOP WORD, and the dash-joined `no—longer` needs no arm of its own:
    # `longer` catches the spaced spelling at the next token, and the token guard in
    # `_NP_WORD_GUARDED` refuses the joined one (measured: reverting a `no[\s-]+longer`
    # alternative left the suite green, i.e. it was an INERT arm — the guard was already
    # doing the work).
    r"|not|never|neither|nor|longer"
    # ⛔ AND THE APPROXIMATIVE NEGATORS, BUT ONLY IN THE PREDICATE SLOT. Measured
    # (PR #14491 review, P1): `is the plan hardly cancelled`, `… barely
    # cancelled`, `… scarcely archived`, `… far from cancelled` and `… anything
    # but cancelled` all routed and were served the population of CANCELLED
    # records — the polarity-INVERTED answer this whole list exists to stop.
    # ⛔ THEY ARE NOT FLAT STOP WORDS, and flattening them would have been the
    # wrong fix: each is ALSO an ordinary ADJECTIVE modifier INSIDE the NP
    # (`is the barely visible notice archived`, `is the hardly noticeable change
    # archived`, `is the scarcely used endpoint retired` — all route
    # correctly and are real state questions), so a plain stop word buys the
    # negated spellings by refusing the unnegated ones too (the in-RUN and
    # negator-plus-adjective spellings pinned in `STOP_WORDS_KEEP_THIS_RECALL`,
    # which is the table that reds if this guard is flattened). The lookahead stops
    # the negator only where the ENDING follows it, optionally across an AUXILIARY
    # (`… hardly cancelled`, `… hardly been cancelled`), and leaves it in the run
    # everywhere else — including where the next word is an ADJECTIVE
    # (`is the service hardly used archived`), which a generic one-word window
    # refused and which is a real state question. That distinction is why the
    # intervening class is CLOSED rather than open-ended (PR #14491 review P1).
    rf"|(?:(?:hardly|barely|scarcely|rarely)(?:-ever)?|far[\s-]+from|anything[\s-]+but)"
    rf"(?=[\s-]+(?:(?:been|ever|yet)[\s-]+)?(?:{_ENDING_WORDS}))"
    # `being` is the PROGRESSIVE and is a separate token from the infinitive
    # frame below, because no frame marker sits in front of it:
    # `is the plan being cancelled`, `is the report still being archived`.
    r"|being"
    # ⛔ FUTURITY/INTENT is a FRAME, not a word list: `to|going|about|due|scheduled`
    # are ordinary noun modifiers elsewhere (`is the go to market plan archived`,
    # `is the past due invoice archived`, `is the point to point integration
    # archived`) and refusing them cost that recall, so they stop the run only
    # where they introduce the predicate (`… to be retired`, `… due to be
    # cancelled`).
    r"|(?:to|going|about|due|scheduled)[\s-]+(?:to[\s-]+)?be\b"
    r"|or"
    # ⛔ AND AT A CLAUSE LINKER / ADJUNCT MARKER, which is the same defect one
    # grammar step further out: the ending there is inside an ADJUNCT, so the
    # question's predicate is something else entirely and the run drops it —
    # `is the data safe once archived`, `is the report still accurate once
    # archived`, and `is the policy unless bookings were cancelled` (whose own
    # finite verb `were` sat inside the run). Measured on the head that already
    # carried the negation/futurity/disjunction list: all three still routed.
    # ⛔ THE CONTRACTION IS A SUFFIX, not a token, and the SUFFIX IS NOT ASCII:
    # `_NP_STOP` is a negative lookahead evaluated at a TOKEN START, so a bare
    # `n't` alternative stopped only the literal word — `is the plan isn't
    # cancelled`, `is the report wasn't archived` and `is the ticket hasn't been
    # archived` all routed and were served the polarity-INVERTED population.
    # ⛔ AND THE SMART-APOSTROPHE SPELLING IS THE SAME HOLE: the head-noun token class admits
    # U+2019 (see its own note), so an ASCII-only contraction arm let the token
    # `isn’t` through as an ordinary NP word and `is the plan isn’t cancelled`
    # still answered with the CANCELLED records (measured, PR #14491 review). The
    # class is therefore `…n` + EITHER apostrophe + `t`.
    rf"|[^\W_]*n['’-]t"
    # ⛔ THE SIXTH TAB IS THE SAME CLASS AS THE POSITIONAL ARM ABOVE — kept here
    # only for its RECALL argument, because the flat-stop-word alternative keeps
    # being proposed and it is measurably wrong: each negator is also an ordinary
    # modifier INSIDE the NP, and `_NP_STOP` applies from slot 2 on, so a flat word
    # refuses `is the old barely visible notice archived`, `is the legacy scarcely
    # used endpoint retired`, `is the current hardly used service archived` and
    # `is the service hardly used archived` — real state questions the relevance
    # read answers `0 rows`. The in-slot spellings that made the flat cut look free
    # (`is the barely visible notice archived`) only pass because the negator lands
    # in the HEAD-noun slot, where the stop never applies. ⛔ `will` is NOT part of
    # this class and is a residual, not a stop word (`estate will probate`) — see
    # residual #9.
    r"|unless|once|if|before|after|until|while|because|although|though"
    r"|as|since|whenever|whereas|whether"
    r"|each|every|both|either|another|several|many|most|few|none"
    # ⛔ AND AT AN `of`-COMPLEMENT WHOSE HEAD IS THE ENDING WORD (`is the list of
    # retired services archived`): the question is about the LIST, and the ending
    # modifies the complement, so the head noun is not the thing that ended.
    rf"|of[\s-]+(?:{_ENDING_WORDS}))"
)

#: The lookahead itself — the NEGATIVE assertion `_NP_STOP` is at a TOKEN START.
_NP_STOP = rf"(?!(?:{_NP_STOP_BODY})\b)"

#: ⛔ THE HYPHEN INSIDE A HEAD NOUN IS A JOINER **OR** A SEPARATOR, and the two are
#: lexically identical — which is why the plain token class is not usable in this shape.
#: Measured (PR #14491 review, P1): after the boundary fold turns every dash into `-`,
#: `is the plan—not cancelled`, `…—being archived`, `…—to be retired`,
#: `…—hardly cancelled`, `…—never/—or/—which/—once …` all answered `ended/is_predicate`
#: — the polarity-INVERTED population, i.e. a WRONG ANSWER rather than the safe miss the
#: old shape returned — because `-` joined the two into ONE head noun and `_NP_STOP`
#: never saw `not`. Measured across all four separator codepoints
#: (U+2012/U+2013/U+2014/U+2212), 12 of 13 stop arms leaked.
#: ⛔ A BARE STOP WORD IS NOT ENOUGH, and the first cut of this guard made exactly that
#: mistake (measured, PR #14491 review, P2): refusing the dash on the stop word alone
#: also refused the compounds whose head noun merely CONTAINS one — `is the
#: off-the-shelf plan archived`, `… state-of-the-art pipeline retired`, `… all-or-nothing
#: deal cancelled`, `… either-or choice archived`, `… run-of-the-mill endpoint
#: deprecated` all went `ended` -> **`None`**, i.e. a silent `0 rows` (the relevance
#: read excludes terminal statuses). Those spellings are this repo's own vocabulary
#: (`all-or-nothing` 61× across `docs/`+`tortoise/`, and the wider `or-nothing` family 69×), and the shape's own claim — a
#: hyphen inside a head noun is an ordinary spelling — is only true if the guard is
#: grammatical. So the dash is a BOUNDARY only where what follows it is unambiguously
#: the PREDICATE: a stop word inside a short frame that ENDS on the ending word.
#: `-the shelf` and `-or nothing` therefore JOIN; `-not cancelled`, `-being archived`,
#: `-to be retired`, `-which was archived`, `-hardly cancelled`, `-of retired services`
#: still REFUSE. ⚠️ The copulas are load-bearing in `_NP_DASH_AUX`: without `was|were|
#: is|are|had|has` the `-which was archived` spelling leaks (measured).
#: ⛔ AND THE TWO "OBVIOUS" FIXES ARE BOTH WRONG TOO, for the reason that matters:
#: folding separators to a SPACE breaks the APPOSITIVE the fold exists for — the dash is
#: `committed_to`'s terminator, so `what are we currently committed to — pricing, …`
#: stops routing (1 failed in `test_13557_13558_reachable_reads.py`) — and dropping `-`
#: from the token class gives up every hyphenated head noun (`all-hands`).
_NP_DASH_AUX = (
    r"(?:been|be|being|ever|yet|still|already|was|were|is|are|had|has|will"
    # ⛔ THE ADVERBS ARE LOAD-BEARING, and they are why an unconditional negator
    # boundary is NOT the fix: `is the plan—not—really cancelled` and
    # `…—not actually cancelled` sit one adverb away from the ending, so a negator
    # arm that insists on the immediate tail admits them back into the CANCELLED/ENDED
    # population (measured). The list stays CLOSED and the remainder of the adverb
    # space is a disclosed residual — widening it to `{_NP_WORD_GUARDED}` would also swallow
    # `not-for-profit`, a real head noun (`-not` + `for` is not aux, so it joins).
    r"|really|actually|truly|certainly|definitely|probably|possibly|currently"
    r"|now|just|even|also|still|quite|simply|fully|completely|entirely|totally)"
)
_NP_DASH_FRAME = rf"(?:[\s-]+{_NP_DASH_AUX})*[\s-]+(?:{_ENDING_WORDS})"
_NP_DASH_BOUNDARY = (
    rf"(?!(?:"
    # negation / disjunction / progressive / clause linkers / relative pronouns
    rf"(?:not|never|neither|nor|or|being|once|unless|if|before|after"
    rf"|until|while|because|although|though|as|since|whenever|whereas|whether"
    rf"|which|who|whom|whose|that|when|where|longer)"
    rf"{_NP_DASH_FRAME}"
    # futurity/intent frame
    rf"|(?:to|going|about|due|scheduled)[\s-]+(?:to[\s-]+)?be"
    # `of`-complement whose head is the ending word
    rf"|of[\s-]+(?:{_ENDING_WORDS})"
    # approximative negators
    rf"|(?:hardly|barely|scarcely|rarely)(?:-ever)?{_NP_DASH_FRAME}"
    rf"|(?:far[\s-]+from|anything[\s-]+but){_NP_DASH_FRAME}"
    # contracted auxiliaries — a suffix, not a token
    rf"|[^\W_]*n['’-]t"
    rf")\b)"
)
_NP_WORD_GUARDED = rf"[^\W_](?:(?:-{_NP_DASH_BOUNDARY})|[^\W_]|['’])*"

#: ⛔ THE COMPOUND WHITELIST FOR `is_predicate` — a CLOSED vocabulary, and the
#: reason it exists is that the grammatical guard above kept MOVING THE HOLE rather
#: than closing it. Every round widened the frame, and the same wrong-answer class
#: came back one word further out: `—not—really cancelled` was closed, then
#: `—not officially cancelled` routed; `—which—was archived` was closed, then
#: `—anyone abandoned`, `—both teams cancelled` and `—we retired` routed. Measured on
#: this head before the change below: 810/810 dash-joined NEGATOR + one non-AUX word,
#: and 1701/1701 dash-joined CLAUSE SUBJECT, all reaching the polarity-INVERTED or
#: wrong population, while the SPACED twin of each refused. A precision guard that can
#: be defeated by any word outside a closed adverb list is not a guard.
#:
#: So the rule is inverted for this shape: a dash-joined TOKEN is admitted only when
#: the WHOLE space-delimited token is one of these registered compounds. Anything else
#: — `plan—not`, `plan—anyone`, `ticket—both`, `states—which` — declines the shape and
#: keeps the relevance read. That makes the leak class STRUCTURALLY unreachable rather
#: than patched, and the failure direction is the safe one: an unregistered compound is
#: a MISS (`0 rows`), never a wrong answer. The three spellings the table already pins
#: as refusals (`list-of-retired-services`, `going-to-be-cancelled`,
#: `about-to-be-archived`) are deliberately NOT registered — they stay refused.
#:
#: ⛔ THE MATCH IS ON THE FULL TOKEN, which is what keeps this from re-opening: an
#: registered compound with a negator glued on (`all-hands—not`) is a DIFFERENT token
#: and is refused. ⛔ AND IT IS VOCABULARY, NOT TYPOGRAPHY: the dash FOLD in
#: `_fold_typography` already normalises every `Pd` to `-`, so `all—hands` (em dash)
#: reaches this set as `all-hands` and routes — which is exactly the spelling the
#: routing table pins.
_DASH_COMPOUND_TOKENS: frozenset[str] = frozenset({
    "all-hands",
    "go-to-market",
    "point-to-point",
    "all-in-one",
    "made-to-order",
    "up-to-date",
    "day-to-day",
    "self-service",
    "e-mail",
    "state-of-the-art",
    "all-or-nothing",
    "everything-or-nothing",
    "do-it-yourself",
    "once-in-a-lifetime",
    "take-it-or-leave-it",
    "not-for-profit",
    "love-of-my-life",
    "once-a-year",
    "off-the-shelf",
    "either-or",
    "run-of-the-mill",
    "terms-of-service",
    "end-of-life",
})


def _admits_dash_joined_tokens(t: str) -> bool:
    """Whether every dash-joined token in `t` is a registered compound.

    `is_predicate`'s subject NP admits `-` inside a head noun (`company's`, `all-hands`),
    and that spelling is what lets a dash WELD a negator or a clause subject onto the head
    noun so no token-start stop can see it. The guarded token class alone cannot close
    that: `-officially` and `-anyone` are ordinary words, so a frame built from auxiliaries
    refuses them only until the next word. This predicate is the closed-vocabulary backstop
    — one space-delimited token at a time, matched WHOLE.
    """
    return all(
        tok in _DASH_COMPOUND_TOKENS
        for tok in t.split()
        if "-" in tok
    )

#: …and the BASE forms of the same words, which is what do-support selects
#: ("what did we retire"). A closed list with NO ``end``: "what did we end up
#: doing" is not an ending question.
_ENDING_BASE = (
    r"withdraw"
    r"|retract"
    r"|supersede"
    r"|deprecate"
    r"|retire"
    r"|abandon"
    r"|archive"
    r"|cancel"
)

#: ENDING-question shapes. ⛔ EVERY SHAPE IS ANCHORED, and that is the lesson of
#: three review rounds. A lexical approximation of "the ending is the question's
#: predicate" leaks: the first cut matched bare words ("what is the end date"),
#: the second matched a wh-word near a participle ("what is our abandoned cart
#: recovery rate", `which archived report has the Q3 numbers`), and the third
#: matched a copula ANYWHERE in the sentence ("what happens when an order is
#: cancelled", `what features are deprecated in v3`) — every one of those is a
#: content question and every one of them was answered with the whole ended
#: population instead of matching rows.
#:
#: The shapes below therefore each fix the grammatical role of the ending word,
#: and none of them matches a word that is merely PRESENT:
#:
#: * ``existence`` — "has anything we relied on BEEN withdrawn",
#:   "have any claims been retracted". An auxiliary plus an existential quantifier
#:   is a question about whether such a record EXISTS; the relative clause between
#:   them is the thing asked about, and it is the only place a window is allowed.
#:   ⛔ THE AUXILIARY IS MANDATORY, and that is the ATTRIBUTIVE discriminator
#:   (round-4 review, P1). An ending word that MODIFIES a following noun is not a
#:   predicate — `have any archived reports been published` and
#:   `do we have any archived reports` are content lookups in which `archived` is
#:   a modifier. With an OPTIONAL auxiliary the participle could sit straight
#:   after the quantifier, where it can only be attributive, and all of those
#:   were answered with the whole ended population. Requiring
#:   `been|already|ever` immediately before the participle is the predicative
#:   test: the participle is then the head of the verb phrase, not a modifier of
#:   the noun that follows the quantifier.
#:   ⛔ AND THE PARTICIPLE MUST END THE QUESTION (round-5 review, P1). This was
#:   the one ending shape with no tail anchor, so a caller's appended CONSTRAINT
#:   was silently dropped: `have any claims been retracted in Q3`, `have any of
#:   our bookings been cancelled by the venue` and `has anything we promised been
#:   withdrawn by legal` all selected the WHOLE ended population and served it as
#:   if the narrowing had been applied. Every other shape is anchored at the tail
#:   for exactly this reason, and the same fix is a window-preserving one — the
#:   middle window is the relative clause and stays.
#: * ``wh_whole_question`` — the WHOLE question is "what (has been) <participle>":
#:   "what ended", "what has been withdrawn". Anchored at both ends, so a trailing
#:   constraint (`what is the archived pricing document`) cannot reach it, and it
#:   refuses a WINDOW too (`what has ended in Q3`). ⛔ The vague adverbs
#:   (`recently`/`lately`) are NOT admitted — they were withdrawn in the same
#:   change that noticed the `tortoise_search` HANDLER DOCSTRING names
#:   `what has ended recently` a RELEVANCE read (§ the adverb bullet below).
#:   ⛔ IT IS THE HANDLER DOCSTRING, NOT THE SERVED DESCRIPTION (#14491 review).
#:   The served tool description is `ToolDefinition.description`
#:   (`tortoise/tool_registry.py:511-522` — its `description=` at `:514-517`) and it
#:   carries no state-routing sentence at all; the sentence that names the adverb
#:   is the handler's docstring in `tortoise/mcp_server.py`. Both cells are
#:   frozen, and the docstring is the one carrying the claim this shape defers to.
#: * ``is_predicate`` — the ending is the PREDICATE of a yes/no question about a
#:   named record: "is the onboarding flow retired?". #14033's measured miss.
#:   ⛔ Tail-anchored (the participle must END the question), the subject NP is
#:   bounded to a determiner plus at most FOUR words, and its word run STOPS at a
#:   relativiser or a clause subject, so a clause cannot smuggle its own finite
#:   verb in:
#:   `is the report archived in S3`, `is the report that legal archived` and
#:   `is the policy when a booking is cancelled` all keep the relevance read.
#:   ⛔ AND THE RESIDUAL IS THE ONE-RECORD LOOKUP ITSELF, stated rather than
#:   discovered: once the scope is derived the read DROPS the query text (it was
#:   APPLIED as the selector, not as a filter), and the ended read is a
#:   FAMILY-WIDE enumeration — the newest ``limit`` rows by ``endedAt``, where
#:   ``limit`` is the CALLER's page: ``tortoise_search``'s default is **10**
#:   (``tortoise/mcp_server.py:5634-5635``; the read's own door,
#:   ``sdk.py:_tortoise_fts_query``, defaults the same at ``:45907``) and the SDK
#:   always asks the enumerator for ``limit + 1`` (``tortoise/sdk.py:47017``) so a
#:   truncated page is PROVEN rather than guessed. (50 is ``enumerate_ended``'s
#:   own default, ``tortoise/ended.py:295-296`` — the SDK never uses it.) So the named
#:   record's ``status`` is served only when that row is on the page, and nothing
#:   in the reply separates "your record has not ended" from "your record is not
#:   on this page": a truncation marker says the population is wider, never that
#:   the named record is in it. The route is still the right one (#14033 asks for
#:   it): the answer is a state population, and the alternative is ``0 rows`` from
#:   a read that excludes terminal statuses.
#: * ``list_what`` — "list what we retired": an imperative whose `what we <verb>`
#:   CLAUSE asks for the SET. Tail-anchored, so `list what we retired last
#:   quarter` is refused rather than served with the narrowing dropped.
#: * ``which_predicate`` — the wh-word's OWN predicate: "which claims were
#:   archived". Anchored at the start and requiring the auxiliary IMMEDIATELY
#:   after the wh-phrase's HEAD NOUN, so `which archived report has the Q3
#:   numbers` (an attributive use) cannot.
#:   ⛔ AND ANCHORED AT THE END (round-4 review, P1), for the same reason: with
#:   nothing required after the participle, `which products have archived
#:   documentation` and `which units are cancelled in the export` fired, and in
#:   both the participle modifies the noun that follows it. Requiring the
#:   participle to END the question admits the wh-word's own predicate ("which
#:   claims were archived") and refuses the attributive use.
#:   ⛔ AND THE WINDOW IS NOT FREE — THE ADJACENCY IS THE GUARD (this lane, on
#:   the round-5 review's open judgement call). Round 4 bounded the window to
#:   30 characters while this paragraph already claimed the auxiliary followed
#:   "immediately"; 30 characters is not "immediately", and a bounded-FREE
#:   window admits a whole clause. Measured on the pre-fix module, all three
#:   routed as ``which_predicate`` and were served the WHOLE ended population
#:   of the family — the caller's head noun, and with it the question, dropped:
#:   `which vendor said our commitments were archived`, `which report says the
#:   product was deprecated`, `which notice confirmed the account was
#:   cancelled`. In each, the ending participle belongs to a SUBORDINATE clause
#:   whose own finite verb (`said`, `says`, `confirmed`) sits where a head
#:   noun's determiner must be — so the shape now requires the head noun to be
#:   ADJACENT to the auxiliary, behind at most a partitive (`of`) and a
#:   determiner, and every word the question turns on is the wh-word's own
#:   subject again.
#: * ``do_support`` — "what did WE <base verb>", "did we retire …". Anchored, and
#:   the base verb must follow the pronoun IMMEDIATELY — a window let
#:   `what do we do when we cancel a subscription` (a how-to question) through.
#:   ⛔ THE AUXILIARY MUST BE the PAST ``did`` (round-5 review, P1), and that is
#:   the same anti-signal the round-4 note above applies to the participle: the
#:   base verb sitting immediately after the pronoun is not enough, because
#:   `do|does` + we + a base ending verb is also the affirmative PRESENT-HABITUAL
#:   form. `do we archive customer emails`, `do we cancel subscriptions
#:   automatically`, `do we archive old reports` and `do we retract statements
#:   when challenged` are policy questions about what we do, and all four were
#:   answered with the whole ended population — on the default SDK, MCP and
#:   hosted `/search` surfaces, none of which can switch the route off. The PAST
#:   auxiliary is what makes the sentence a question about records that ended,
#:   so the shape requires it. The recall this gives up is stated below rather
#:   than discovered: a present-tense set question (`do we ever archive plans`) —
#:   which `ever` makes a FREQUENCY question — keeps the relevance read.
#:
#: ⛔ NOTHING IS SPLIT OFF THE QUERY, and a first cut that did is recorded here
#: because it is the shape a reader would otherwise re-add. It matched each shape
#: against ``text.split(",")[0]`` on the theory that *"an ending asserted in a
#: clause the caller tacked on does not carry the question"*. MEASURED (review
#: P2-5), the split can never REFUSE anything: the three shapes anchored at the
#: end (`wh_whole_question`, and the two noun shapes) are already blocked by any
#: trailing clause whether or not it is split off — `what is the payment terms
#: clause, given the contract was archived` keeps the relevance read with or
#: without it — and the three that are not anchored at the end (`existence`,
#: `which_predicate`, `do_support`) match the whole string exactly as they match
#: its first clause. What it CAN do is ADMIT, and what it admitted was the mirror
#: defect: a CONSTRAINT the caller appended after a comma is silently dropped, so
#: `current commitments, in EMEA` routed while `current commitments in EMEA` did
#: not — precisely what ``_COMMITMENT_SHAPES`` says must never happen.
#:
#: So the WHOLE query is matched. The cost is stated rather than discovered:
#: `what ended, and what replaced it` keeps the relevance read, because only the
#: whole question can be the question.
#:
#: THE POINT IS PRECISION, NOT RECALL — a misroute answers a content question
#: with a population, which is the defect this whole change exists to remove, so
#: where a shape could go either way it does not fire. The phrasings that
#: therefore do NOT reach this read are stated rather than discovered:
#:
#: ⛔ #14033 WIDENED THIS SET, AND THE WIDENING IS THE POINT OF THE ISSUE. It
#: measured that the gap around the shapes was itself the defect: a question
#: that is plainly about state but is not in a shape fell through to the
#: ordinary relevance read, so the caller got a confident answer to a DIFFERENT
#: question and nothing said the state route had not engaged — silence that is
#: indistinguishable from "nothing has ended". TWO of the three measured misses
#: now have a shape below — `is the onboarding flow retired?` (``is_predicate``)
#: and `list what we retired` (``list_what``). The third,
#: `what has ended recently`, deliberately still does NOT, for the reason the
#: bullet below states. The widening stays narrow for the reason the precision
#: rounds established: each new shape fixes the GRAMMATICAL ROLE of the ending
#: word (a predicated participle ending the question, or a `what we <verb>` set
#: clause), never a word that happens to be PRESENT. #14033's four content
#: questions still do not route, and they are pinned as the falsifier in
#: ``tests/test_14033_state_cue_gap.py``:
#: `have any customers cancelled this month`, `which features are deprecated in
#: v3`, `do we archive customer emails`, `which claims were retracted by legal`.
#:
#: * "what has ended recently" / "what ended recently" — a trailing vague
#:   adverb. #14033 names it as a measured miss and it still does NOT route, on
#:   purpose: the `tortoise_search` HANDLER DOCSTRING
#:   (`tortoise/mcp_server.py`, not the served `ToolDefinition.description`)
#:   states that this exact string is a RELEVANCE read, so admitting it here
#:   would leave that documented handler contract WRONG about a phrasing it
#:   names — which is #14033's own acceptance item #3, not a way to satisfy it.
#:   Honouring it needs the docstring re-cut in the SAME change, and the docstring
#:   is a frozen baseline cell — it is part of the handler's ``co_consts``, so
#:   editing it moves ``served_from`` and the re-cut is owner-gated (#4282).
#:   The adverb would in fact be harmless for the POPULATION — the ended read is
#:   ordered by the row's own ``endedAt`` newest-first, so nothing a caller said
#:   is narrowed away — which is why this is deferred rather than refused: it is
#:   the DOCSTRING that binds, not the population.
#:   `what ended` and `what has been withdrawn` are the route until the re-cut
#:   lands.
#: * "what commitments do we have" / "what are the commitments" — a commitment
#:   noun that does not END the question or is not preceded by a set determiner;
#:   "current commitments", "our commitments" and "what are we committed to" do
#:   route.
#: * "show me the retired onboarding flow" / "list the retired onboarding flow"
#:   — a bare IMPERATIVE naming one record BY NAME, which was measured as a
#:   hijack. ⛔ `list what we retired` used to sit in this bullet and does NOT
#:   anymore (#14033): it routes through ``list_what`` below, and the
#:   discriminator is the `what we <verb>` CLAUSE — a request for the SET — not
#:   the imperative mood. The bare imperative still refuses, and the same frame
#:   with a SET noun (`list our commitments`, `show me all the commitments`) is
#:   the recall the start anchor gives up, named here so it is a decision and
#:   not a gap.
#: * "do we ever archive plans" / "do we archive customer emails" — the
#:   PRESENT-habitual frame, which `do_support` refuses on purpose (round-5
#:   review, P1): it asks what we do, not which records ended.
#: * "have any claims been retracted in Q3" / "has anything been withdrawn by
#:   legal" — an appended CONSTRAINT, refused by the tail anchor of every shape
#:   that has one, so the caller keeps the relevance read instead of having the
#:   narrowing dropped. ⛔ ``do_support`` HAS NO TAIL ANCHOR (it is prefix-anchored
#:   on `did we <verb>`, and `what did we archive last quarter` is a pinned
#:   SELECTED row), so a window there is not refused: the population is served
#:   newest-first and the caller reads each row's own ``endedAt``. That is a
#:   stated boundary, not a claim that every shape refuses a window.
#:   ⛔ AND WHERE THE SHAPE IS TAIL-ANCHORED THE TAIL ADMITS NO TOKEN AT ALL — a
#:   VAGUE ADVERB INCLUDED (`what has ended recently`, `list what we retired last
#:   quarter`). The adverb is deferred on the CONTRACT, not on precision:
#:   "recently" names no boundary, so it would narrow nothing away — but the
#:   `tortoise_search` handler docstring names that exact string a RELEVANCE
#:   read, so admitting it here needs the docstring re-cut in the SAME change
#:   (owner-gated, #4282). See the adverb bullet above.
#: * "which of our withdrawn claims affected pricing" — #14033's own fourth table
#:   row, and it KEEPS the relevance read on purpose: ``withdrawn`` there
#:   MODIFIES ``claims``, which is the same attributive slot as the pinned
#:   `which archived report has the Q3 numbers`. A modifier is not the question's
#:   predicate, and reading it as one is the round-2/4/5 hijack class. The
#:   caller reaches the population the stated way instead — the unqualified
#:   `which claims were withdrawn`. ⛔ NOT by passing ``ended_scope=True``: that
#:   parameter is declared only on the PRIVATE ``_tortoise_fts_query``, and no
#:   public door FORWARDS it (#13558). What the two doors DO with it differs,
#:   which is why the flat "no surface accepts it" is wrong about the SDK door:
#:   ``search_knowledge`` declares ``**filters``, so the keyword BINDS there — and
#:   since #15429 the ``hybrid`` arm REFUSES a bound filter it cannot apply, so
#:   that arm is no longer silent. The ``full_text`` arm is the ONE remaining silent
#:   path: it DOES forward ``**filters`` into ``list_knowledge``, where
#:   ``_property_filter_clause`` reinterprets it as an ``n.ended_scope`` property
#:   filter and the arm answers ZERO ROWS (the same measurement
#:   `EXTRACTOR-V4-ARCHITECTURE.md` §13.8 Q2 records). ⛔ An earlier cut of this note
#:   said the ``hybrid`` arm DROPS it and serves the default population; that stopped
#:   being true when the #15429 guard landed, and it is corrected here rather than
#:   left to misdescribe the door. ⛔ The MCP door is the ONE
#:   that fails LOUDLY, which is the reverse of the earlier reading here:
#:   `mcp_server.py::tortoise_search` declares no such parameter AND FastMCP
#:   builds its tool schema with `additionalProperties: False` (the `fastmcp`
#:   version `uv.lock` pins), so an undeclared keyword is REJECTED before the
#:   handler runs — measured on this tree,
#:   `FunctionTool.from_function(tortoise_search).run({"query":…, "ended_scope": True})`
#:   raises `ValidationError: … Unexpected keyword argument` rather than dropping it.
#:   (An earlier cut of this note cited `fastmcp.utilities.func_metadata.arg_model` and
#:   pydantic's `extra="ignore"`; that module does not exist in fastmcp 3.x, so the
#:   measurement it recorded was never reproducible here.) So the THREE paths over
#:   those two doors fail DIFFERENTLY and only ONE silently: `search_knowledge`'s
#:   `hybrid` arm REFUSES the keyword (#15429's guard), its `full_text` arm serves
#:   zero rows, and the MCP tool raises. ⚠️ That last half is true of BOTH MCP doors and
#:   the LIVE one is `tortoise_search_knowledge` (#14780 review, finding 6): its
#:   declaration carries `include_retracted`, not `ended_scope`/`include_terminal`,
#:   and its schema is `additionalProperties: False` too, so a caller who followed the
#:   served note's advertised escape hatch was refused rather than served. The
#:   silencer that DOES exist on it is `include_retracted=True`, which forwards as
#:   `include_terminal` and so skips the router — the sentence the served note used to
#:   get wrong. ⚠️ The MCP half is no longer prose a reader has
#:   to trust: `tests/test_14033_state_cue_gap.py::test_the_mcp_door_refuses_an_undeclared_ended_scope_keyword`
#:   measures it against the built tool ON THE LIVE DOOR, so a FastMCP release that reverts to
#:   permissive keyword handling reds there instead of leaving this note stale. The
#:   question router above is what makes the ended population reachable from every
#:   door WITHOUT the flag.
_ENDING_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # "has anything we relied on been withdrawn?" / "have any claims been retired?"
    # An EXISTENCE question about an ending: the auxiliary + quantifier is the
    # subject of the question, and the relative clause in between is the thing
    # asked about. ⛔ The PARTICIPLE must then END the question, so an appended
    # constraint is refused instead of dropped (round-5 review, P1).
    ("existence", re.compile(
        rf"\b(?:has|have|had)\s+(?:any|anything|someone|something|everything|anyone)"
        rf"\b[^?]{{0,60}}?\b(?:been|already|ever)\s+(?:{_ENDING_WORDS})\b"
        rf"(?=\s*(?:[?.!]|$))")),
    # "what ended" / "what has been withdrawn" / "what was retracted" — the WHOLE
    # question, anchored at both ends, so a trailing constraint ("what is the
    # archived pricing document") and a wh-word in a subordinate clause cannot
    # reach it.
    # ⛔ AND THE TAIL ADMITS NO TRAILING TOKEN AT ALL (#14033). A vague adverb
    # would be harmless for the POPULATION — `recently` names no BOUNDARY, which
    # is the whole of the argument and not the ordering: `endedAt` is coalesced
    # over five time properties with no fallback, and FalkorDB sorts NULL FIRST
    # under that `DESC` (`analyze.py:1049-1050` records the ASC half), so a row
    # carrying none leads the page rather than trailing it — but the
    # `tortoise_search` HANDLER DOCSTRING names `what has ended recently` as a
    # RELEVANCE read, so a route here would leave that documented contract WRONG
    # about a phrasing it names. (⛔ Not the served description: that is
    # `ToolDefinition.description` in `tortoise/tool_registry.py` and it carries
    # no state-routing sentence — #14491 review.) The docstring is a frozen
    # baseline cell (its `co_consts` feed `served_from`; an owner-gated re-cut,
    # #4282), so the two move together or not at all; this shape keeps its tail
    # anchor until then (`what has ended in Q3` and `what was retired this
    # quarter` are narrowings and refuse on the same anchor).
    ("wh_whole_question", re.compile(
        rf"^what\s+(?:(?:is|are|was|were|has|have|had)\s+)?(?:been\s+)?"
        rf"(?:{_ENDING_WORDS})\s*[?.!]*$")),
    # "which claims were archived?" / "which of our endpoints is deprecated?" /
    # "which commitments were withdrawn?" — the wh-word's own predicate.
    # ⛔ THE HEAD NOUN IS ADJACENT TO THE AUXILIARY. The window used to be a free
    # 30 characters, which admits a subordinate clause: `which vendor said our
    # commitments were archived`, `which report says the product was deprecated`
    # and `which notice confirmed the account was cancelled` all routed and were
    # answered with the whole ended population. A head noun cannot be followed
    # by its own finite verb before the auxiliary, so the NP is bounded to an
    # optional partitive + determiner + ONE head noun — the same grammatical-role
    # anchor `do_support` and `committed_to` use, not a wider vocabulary.
    # The recall this gives up is stated rather than discovered: a MODIFIED head
    # noun (`which customer claims were archived`, `which older endpoints are
    # deprecated`) keeps the relevance read, because a modifier is the same slot
    # the subordinate clause occupies and the shape does not fire where it could
    # go either way.
    ("which_predicate", re.compile(
        rf"^which\s+(?:of\s+)?"
        rf"(?:(?:our|the|all|your|their|its|my|these|those)\s+)?"
        rf"[a-z]+\s+"                      # the wh-phrase's HEAD noun
        rf"(?:is|are|was|were|has|have|had)\s+"
        rf"(?:been\s+)?(?:{_ENDING_WORDS})\s*[?.!]*$")),
    # "what did we archive last quarter" / "did we retire the onboarding flow".
    # ⛔ THE BASE VERB MUST FOLLOW THE PRONOUN IMMEDIATELY. A window let a
    # subordinate clause through: `what do we do when we cancel a subscription`
    # is a how-to question, and the earlier cut served it the ended population.
    # ⛔ AND THE AUXILIARY IS `did` — the PAST form (round-5 review, P1). `do`
    # and `does` turn the same words into the present-habitual POLICY frame
    # (`do we archive customer emails`), which is a content question about what
    # we do, and every one of those was answered with the whole ended population.
    ("do_support", re.compile(
        rf"^(?:what\s+)?did\s+(?:we|i)\s+(?:{_ENDING_BASE})\b")),
    # "is the onboarding flow retired?" / "is our pricing decision withdrawn"
    # (#14033). A YES/NO question whose PREDICATE is the ending is a state
    # QUESTION — the predicate, not the mood, is what makes it one.
    # ⛔ The participle ENDS the question, which is the same tail anchor every
    # tail-anchored shape uses: `is the report archived in S3` keeps the relevance
    # read, because `in S3` is a narrowing and the ending is not the whole
    # predicate. And the subject NP is BOUNDED (a determiner plus at most FOUR
    # words) with a word run that STOPS at a relative-clause marker, so a clause
    # cannot smuggle its own finite verb in — `is the report that legal archived`,
    # `is the payment terms clause given the contract was archived` and
    # `is the policy when a booking is cancelled` all refuse. The tail anchor, the
    # NP bound, the NP stop and the start anchor are each pinned by a falsifier
    # that reaches it in `tests/test_14033_state_cue_gap.py`; the `what is …` row
    # of `NOT_SELECTED` cannot exercise any of them, because the start anchor
    # (`^(?:is|are|was|were)`) never reaches it.
    # ⛔ AND THE SUBJECT RUN STOPS AT A PREDICATE MODIFIER (PR #14491 review,
    # P1/P2): a `not`/`never` in the run INVERTS the question — `is the plan not
    # cancelled` was served the CANCELLED records — and a futurity (`to be
    # retired`) or a disjunction (`… open or cancelled`) marker asks about a state
    # the ended population cannot represent. All three classes are pinned in
    # `tests/test_14033_state_cue_gap.py`, and the affirmative temporal modifiers
    # (`already`, `still`) stay in the run so their spellings still route.
    # ⛔ THE COPULA IS THE WHOLE be-PARADIGM, not `is` alone: `was the onboarding
    # flow retired?`, `are our endpoints deprecated` and `were the claims
    # retracted` are the same question in another tense/number, and refusing them
    # costs the very fallthrough this shape exists to remove — the relevance read
    # EXCLUDES terminal statuses, so a refused state question answers `0 rows`.
    # The determiner set is the closed one (`these`/`those` included: a yes/no
    # question about ONE named record can use either), and the token class
    # survives `company's` / `all-hands` — a hyphen or an apostrophe inside a
    # head noun is an ordinary spelling, not a clause boundary.
    ("is_predicate", re.compile(
        rf"^(?:is|are|was|were)\s+"
        rf"(?:the|our|your|their|its|my|this|that|these|those)\s+"
        # ⛔ THE HEAD SLOT IS GUARDED TOO. `_NP_STOP` starts at the SECOND
        # word, so without this an ATTRIBUTIVE ending word in the head slot
        # routes a content lookup to the ended population — measured on the
        # previous cut: `is the deprecated api migration guide archived`,
        # `is the retired employees list archived` and
        # `is the superseded-policy document archived` all returned `ended`,
        # where `origin/main` correctly keeps the relevance read. That is the
        # wrong-answer class this module exists to remove, and it was a
        # REGRESSION against main rather than a pre-existing gap. With the guard
        # they are a safe miss (`None`, i.e. the read that says it did not
        # understand) instead of a confident wrong population.
        rf"(?!(?:{_ENDING_WORDS})\b){_NP_WORD_GUARDED}"   # the question's HEAD noun
        rf"(?:\s+{_NP_STOP}{_NP_WORD_GUARDED}){{0,3}}"
        rf"\s+(?:{_ENDING_WORDS})\s*[?.!]*$")),

    # "list what we retired" / "list what we archived" (#14033). An IMPERATIVE,
    # which the `scoped_noun`/`show me` boundary refuses — and the discriminator
    # is the `what we <verb>` clause, not the imperative: `show me the retired
    # onboarding flow` and `list our commitments` ask for records BY NAME and
    # keep the relevance read (both are pinned), while "list WHAT we retired"
    # asks for a SET. ⛔ The participle ends the question, so an appended window
    # (`list what we retired last quarter`) is refused rather than dropped.
    ("list_what", re.compile(
        # ⛔ `withdrew` joins the alternation because this slot is the PAST
        # tense: `_ENDING_WORDS` is the PARTICIPLE family and does not contain
        # it, so `list what we withdrew` fell through to the relevance read.
        rf"^list\s+(?:out\s+)?what\s+(?:we|i)\s+(?:withdrew|{_ENDING_WORDS})"
        rf"\s*[?.!]*$")),
)

#: COMMITMENT-question shapes. The issue's own wording — *a commitment is a KIND,
#: not a phrase* — so the cue is a shape that ASKS FOR THE SET, and the population
#: is then read by kind. Two rules make that a syntactic claim rather than a
#: lexical one (review round 2 measured the difference):
#:
#: * the noun is PLURAL — "our commitment to privacy" and "the current commitment
#:   level" are fact lookups, and the set-question is the plural one;
#: * the noun ENDS the question (or is followed only by punctuation), so a caller
#:   who added a CONSTRAINT ("commitments due this week", "current commitments in
#:   EMEA") keeps the relevance read instead of having that constraint silently
#:   dropped by a population it cannot apply.
#:
#: ⛔ NOT THE BARE NOUN, and not "what … commitments": `commitments due this week`,
#: `commitment letter template` and `what commitments did the vendor make in the
#: SLA` were all measured as hijacks (the last one answered with OUR commitments,
#: a wrong answer that looks right). The verb phrase is anchored to "what
#: are/have we|our …" for the same reason — `how much have we committed to the
#: SOC2 audit` is a scalar question, not a request for the population.
#:
#: ⛔ AND THE NOUN SHAPES ARE ANCHORED AT THE START OF THE QUESTION (round-5
#: review, P2). Ending at the noun was only half the rule: with no subject guard,
#: a noun phrase inside somebody else's clause matched and the caller's actual
#: subject was thrown away — `what did the vendor say about our commitments`,
#: `what did legal advise about our commitments` and `what are the risks to our
#: commitments` were answered with OUR commitments (none of those is a question
#: this population can answer), and `the board discussed current commitments` is
#: a STATEMENT, not a request for a set. The shapes therefore admit the noun
#: phrase only as the WHOLE request — optionally introduced by the wh-word's own
#: copula ("what are our commitments") — which is the same start anchor
#: `which_predicate` and `do_support` already use. The recall given up is stated
#: below rather than discovered: an imperative (`list our commitments`, `show me
#: all the commitments`) keeps the relevance read, because the measured hijack
#: `show me the retired onboarding flow` is the same imperative frame asking for
#: ONE record.
#:
#: ⛔ TWO MORE RULES ON THE SET-QUESTION, both round-4 review (P1), and both are
#: the SAME class the paragraph above records — one word different:
#:
#: * the PRONOUN and the VERB are adjacent apart from ADVERBS. A free window let
#:   an intervening noun become the subject, so `what are our competitors
#:   committed to` and `what are our vendors committed to` were answered with OUR
#:   commitments. Adverbs still pass (`we currently committed`), because an
#:   adverb cannot be the subject.
#: * a PREPOSITIONAL TAIL is a CONSTRAINT, not the idiom. `committed to in EMEA`
#:   and `committed to the SOC2 audit` narrow the request, and the population
#:   cannot apply a narrowing — so they keep the relevance read rather than
#:   having it dropped in silence. The pinned Q1 spelling (`committed to —
#:   pricing, …`) is an APPOSITIVE elaboration, and `committed to and has
#:   anything been withdrawn` is a COMPOUND question, so the tail is admitted
#:   when what follows the verb is punctuation, a conjunction, or the end of the
#:   question — and refused when it is a content word. That is stated as an
#:   allow-list rather than a preposition list because `to` belongs to the idiom
#:   itself: a deny-list of prepositions would have refused the compound question
#:   on its `to and` (measured — this was the first cut's regression).
_COMMITMENT_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # "what are we (currently) committed to" / "what have we committed to"
    ("committed_to", re.compile(
        r"\bwhat\b[^?]{0,16}?\b(?:are|have|had)\s+(?:we|our)\b"
        r"(?:\s+(?:[a-z]+ly|still|also|now|ever)){0,2}\s+"
        r"\bcommitt(?:ed|ing)\b"
        r"\s*(?:to\b)?"
        # ⛔ `—`/`–` are UNREACHABLE here: the boundary fold rewrites every separator dash
        # to `-` before any shape matches, so listing them was dead weight that read as
        # coverage. The `-` member is the one that actually carries the fold's appositive.
        r"(?=\s*(?:[\-,.;:!?]|and\b|or\b|but\b|so\b|yet\b|nor\b|$))")),
    # "current commitments" / "live commitments" / "what are the live commitments"
    ("scoped_noun", re.compile(
        r"^(?:what\s+(?:are|is)\s+)?(?:the\s+)?"
        r"(?:current|live|active|open|outstanding)\s+commitments\s*[?.!]*$")),
    # "our commitments" / "all the commitments" / "what are our commitments"
    ("determined_noun", re.compile(
        r"^(?:what\s+(?:are|is)\s+)?(?:our|all)\b(?:\s+the)?\s+commitments\s*[?.!]*$")),
)


#: ⛔ WHICH PHRASINGS ROUTE — #14033's acceptance item 3, and it is SERVED text.
#:
#: The issue measured that the gap around the cue table was itself the defect: a
#: question that is plainly ABOUT state but is not in a shape is answered by the
#: ordinary relevance read, and nothing on any surface said so — so a customer
#: asking a reasonable question got silence or unrelated rows and could not tell
#: a declined state question from "nothing has ended". The recall half landed in
#: #14491 (two new shapes); this constant is the PREDICTABILITY half, and it is
#: read by a caller who has no access to this module.
#:
#: ⛔ IT IS NOT SERVED FROM THE TOOL DESCRIPTION ANY MORE (#15521). It WAS, and
#: ``FastMCPAdapter`` made that work (an explicit ``ToolDefinition.description``
#: OVERRIDES the handler's docstring, so prose added to a handler ``__doc__``
#: reaches NO caller). But a tool description is read on EVERY call and this note
#: is how-to, not selection: measured 2026-12-08, the note was 832 of the live
#: door's 1,019 description tokens, and the door alone was -770 of the 28-tool
#: surface's 5,256 description tokens. The guidance now lives in
#: :data:`ROUTING_DOC`, which the shipped ``how-to-use-tortoise`` skill links to,
#: and the description carries :data:`ROUTING_POINTER` — the two facts a caller
#: cannot afford to get wrong (which wordings route, and that an empty reply is
#: not evidence).
#:
#: ⛔ AND THE ROWS ARE STILL A CONTRACT, NOT PROSE: ``tests/test_14033_state_cue_gap.py``
#: parses the two headed sections below and asserts each row's stated routing
#: against :func:`detect_state_question` on the real detector — a row that goes
#: stale reds instead of quietly misleading a caller. It also asserts this text is
#: the one :data:`ROUTING_DOC` publishes, so the doc cannot drift from the contract.
#: So a phrasing added here must be a phrasing whose behaviour the module actually
#: has; the parsers are the format this constant has to keep (a row is
#: `` \u0060<question>\u0060 `` under one of the two headings, one per line).
#:
#: ⛔ KEPT SHORT ON PURPOSE (#14203): the pairing of a phrasing with its status
#: carries the whole argument, and the reasoning lives in this module's prose,
#: which costs a caller nothing. ⚠️ Its LENGTH is no longer pinned — it left the
#: description (#15521), so what a test pins now is that :data:`ROUTING_DOC` publishes
#: it verbatim and that the DESCRIPTION stays inside its 250-token budget. Adding rows
#: here costs a reader of the page, not every caller of the tool.
ROUTING_NOTE = """\
\u26d4 WHICH STATE QUESTIONS ROUTE, so you can predict it (#14033). An ENDING question
is answered from the ended records only when the ending word IS the question's own
PREDICATE \u2014 not one merely near a wh-word, nor one that only MODIFIES a noun. The four rows below are the common spellings; the same rule also
routes an unqualified `which <records> were <ending word>` question (e.g. `which
claims were withdrawn`) when the records are named by ONE plain lowercase ASCII
word, optionally behind one of 9 fixed determiners (`our` `the` `all` `your` `their`
`its` `my` `these` `those`), or `of` and one, and nothing else \u2014 so
`which all-hands meetings were cancelled` and `which caf\u00e9 plans were archived`
keep the relevance read. And it has to be a PLAIN question: a call carrying a retrieval
knob at a value other than its default (`min_confidence`, `threshold`, `order_by`,
`relationship_filter`, `traversal_path`) keeps the read it
asked for \u2014 un-routed and un-reported, and so does `include_retracted=True`
\u2014 a DEPRECATED spelling of `scope='all'` that still forwards as `include_terminal`.
A `scope=` other than the default likewise keeps the read you asked for, and
NAMING the default (`scope='current'`) stops the ended route \u2014 the word is a
CHOICE, not a no-op, and the schema advertises it as the `default`, so a client that
materialises that default holds a live-only read \u2014 unless it ALSO sets
`include_retracted=True`, whose `all` read above wins. The read's
other knobs (`fusion_*`, `time_aware`, \u2026) are SDK-only: naming one here is
REFUSED, as are `ended_scope=` and `include_terminal=`, which are parameters of the
SDK's own read.

  ROUTES \u2014 rows from the ended population (in `mode='hybrid'`), each carrying how it ended:
    `has anything we relied on been withdrawn`
    `what ended`
    `is the onboarding flow retired?`
    `list what we retired`

  DOES NOT ROUTE \u2014 you get relevance rows, and only the rows differ:
    `what has ended recently`  (trailing adverb; ask `what ended`)
    `which of our withdrawn claims affected pricing`
        (the ending word MODIFIES `claims`; ask `which claims were withdrawn`)

\u26d4 SO A STATE QUESTION THAT DOES NOT ROUTE BEHAVES EXACTLY LIKE A NORMAL
SEARCH. No second attempt, no fallback: the matched rows may be empty or unrelated
 \u2014 an EMPTY ANSWER HERE IS NOT EVIDENCE THAT NOTHING HAS ENDED. \u26d4 A PARAMETER DOES FORCE IT, in `mode='hybrid'`: `scope='history'` ENUMERATES the ended records
(omit `query` and any ranking knob, and use `entity_type='point'|'object'|'subject'`), and `scope='all'` searches both populations. ⛔ A ROUTED READ IS NOT ANNOUNCED IN THE
ROWS either \u2014 the ROWS carry no such label; the reply may also carry the one-line `scope` NOTICE
that the `scope` help describes. It is NOT reported on every surface: the report rides the
HOSTED `GET /v1/search` response body \u2014 a SELF-HOST `/v1/search` runs the
same ended read and answers with the rows alone, unreported \u2014 and the SDK's
caller-owned state-question sink (a private keyword argument, so it is reachable
from the SDK and not from this tool). The
report's keys, exactly: `{routed, population, cue}` on every payload \u2014 `cue` is the
wording that was SEEN and selected the population: the matched question on a
ROUTED read AND on a `reason: family` decline (a shape did fire there, so the
question is what selected the population), and the ending word only on a
`reason: shape` decline (where none applied, and it may be one that only
MODIFIES a noun), so its presence is NOT proof that the route fired \u2014 plus
`{shape}` on a routed read (the shape that fired), or `{reason, hint}` on a declined one
(`reason` is a closed token: `shape` when no shape applied, `family` when a shape
fired but the requested entity_type or `kind` filter has no arm for that
population; `hint` is the
remedy). Branch on `routed`, never on the presence of `shape`. So: this MCP tool cannot
report the distinction, the hosted route can.
"""

#: Where the guidance :data:`ROUTING_NOTE` holds is PUBLISHED — repo-relative, because
#: that is what a test can resolve inside the tree. The shipped
#: ``how-to-use-tortoise`` skill links to this path, and the live door's
#: description names its absolute form (:data:`ROUTING_URL`) in
#: :data:`ROUTING_POINTER`; ``tests/test_14033_state_cue_gap.py`` asserts all four
#: still agree, so a moved page cannot leave a dangling pointer on the surface a
#: caller reads.
ROUTING_DOC = "docs/ax/state-question-routing.md"

#: The ABSOLUTE address of :data:`ROUTING_DOC` — the same URL the shipped
#: ``how-to-use-tortoise`` skill links in its search section (the one headed "The
#: full rule"), so the surface a caller reads and the skill an agent loads name ONE
#: address, not two spellings of it.
#:
#: ⛔ ABSOLUTE, NOT REPO-RELATIVE (#15563 review P2). The reader of a tool description
#: is an MCP caller: they have no checkout to resolve a repo-relative path against, they
#: may not have the skill installed, and `docs/` does not ship in the wheel
#: (`pyproject.toml`'s package-data carries one `docs/` file). A pointer only the
#: already-informed can resolve turns the deleted how-to into a dead end rather than a
#: shorter description. The pin below asserts this URL is IN the description, so losing
#: resolvability reds instead of quietly reverting to a bare path.
ROUTING_URL = f"https://github.com/daniel-ospina/tortoise/blob/main/{ROUTING_DOC}"

#: The served half (#15521). TWO FACTS, both of which change what a caller does,
#: and nothing else: which wordings are answered from the ended population, and
#: that a declined one looks exactly like a normal search — so an EMPTY reply is
#: not evidence that nothing has ended. Everything else (the shapes, the nine
#: determiners, the report keys) is prose a caller reads once and pays for on
#: every call, so it lives in :data:`ROUTING_DOC`.
#:
#: ⛔ It ships the URL for the reason above, and it is a URL rather than "the skill" by
#: name because an address is checkable end to end: the test reads the file the URL
#: names and asserts the served skill carries the identical URL, so a moved or renamed
#: page reds here instead of leaving a caller with an unexplained warning.
ROUTING_POINTER = (
    f"\u26d4 `scope=` names the population: `{SCOPE_CURRENT}` = live only, "
    f"`{SCOPE_HISTORY}` = ended records ENUMERATED (no `query`), "
    f"`{SCOPE_ALL}` = both. Omitted, `mode='hybrid'` still routes a history "
    f"question to the ended population \u2014 wordings: {ROUTING_URL}; other "
    "phrasings get relevance rows: an EMPTY reply is NOT evidence nothing ended."
)


#: What a caller is told when a state CUE was seen and no shape applied. ONE
#: string, owned here, so the read path, the served description and the routing
#: test cannot describe the boundary differently — the drift #14033 is about.
#:
#: ⛔ THE FIRST CLAUSE SAYS WHAT WAS SEEN, NOT WHAT THE QUESTION IS. An attributive
#: row (`which archived report has the Q3 numbers`) carries an ending CUE while the
#: question's predicate is `has the Q3 numbers`, and the served ``ROUTING_NOTE``
#: files that phrasing under DOES NOT ROUTE. So the hint reports the cue and the
#: last sentence is the branch that tells such a caller the relevance read is the
#: right one — a notice that told them the population is what they wanted would be
#: a wrong answer with a citation.
MISSED_ROUTE_HINT = (
    "a strong ENDING cue was seen in this question, but no state-question shape "
    "applied to it, so it was answered by the RELEVANCE read \u2014 an empty or "
    "unrelated reply here is NOT evidence that nothing has ended. If the ENDING is "
    "what you are asking about, ask it as a whole question (\"what ended\", \"is "
    "<record> retired?\", \"list what we retired\") or as an unqualified set "
    "(\"which <records> were withdrawn\"); every row of the ended population "
    "carries its own ending fields \u2014 status, successorId/successorName, "
    "stage+outcome, endedAt, and isClosed/outdated for a record ended on those "
    "flags with status untouched \u2014 so read them together. If a QUALIFIER is "
    "what you are asking about (\"in v3\", \"by "
    "legal\", \"in Q3\"), this relevance read is the right one and the population "
    "cannot apply it."
)

#: The FAMILY arm needs its own sentence: there a shape DID apply and the remedy
#: is NOT "ask the whole question" — the caller already did, and it would be
#: refused again for the same family.
MISSED_ROUTE_FAMILY_HINT = (
    "this IS a state question, but the ended population has no arm for this "
    "entity_type: this family is enumerated elsewhere (an Event's lifecycle is read by the decision reads), "
    "so the relevance read answered instead. Re-read it with a family that has "
    "one (entity_type='point', 'object' or 'subject'); every row of the ended "
    "population carries its own ending fields \u2014 status, "
    "successorId/successorName, stage+outcome, endedAt, and isClosed/outdated "
    "for a record ended on those flags with status untouched \u2014 so read them "
    "together."
)

#: The FAMILY arm of the COMMITMENTS population needs its own sentence too: the
#: refusal there is the read's ``entity_type``, not the family's lifecycle \u2014 the
#: commitment kinds ARE Object kinds (ONTOLOGY \u00a75) \u2014 so the remedy is
#: ``entity_type='object'``, not "pick a family with a lifecycle".
#:
#: \u26d4 ``entity_type`` IS NOT THE ONLY AXIS THAT REFUSES THIS POPULATION, so this
#: sentence is only true of the axis it names (#14780 review, cycle 3 finding 3).
#: The caller's ``kind`` filter narrows the enumeration too, and a `kind` that is
#: not a commitment kind empties it on the arm where ``entity_type`` was ALREADY
#: `object` \u2014 so serving this string there asserts a false cause and prescribes a
#: remedy the caller already satisfies (:data:`MISSED_ROUTE_KIND_HINT` is that
#: axis's own sentence, and it is chosen by AXIS, never by population alone).
MISSED_ROUTE_COMMITMENTS_HINT = (
    "this IS a commitment question, but the commitment kinds are OBJECT kinds "
    "(ONTOLOGY \u00a75) and this read's entity_type has no arm for them, so the "
    "RELEVANCE read answered instead \u2014 a point-scoped commitment question already "
    "returns the live claims, so this may be the answer you wanted. For the "
    "commitment population itself, re-read with entity_type='object' AND, if you "
    "passed a `kind` filter, with it omitted or set to one of "
    "strategy/plan/goal/target through the "
    "`tortoise_search_knowledge` tool or the SDK's "
    "`search_knowledge(entity_type='object')`; the hosted `GET /v1/search` "
    "route takes no entity_type, so asking again there returns this same notice. "
    "Every row then carries the kind and the stage it stands on."
)

#: The KIND arm of the same population: the caller's ``kind`` filter excludes
#: every commitment kind, so the refusal is the FILTER's \u2014 and ``entity_type`` is
#: already `object`, which is why :data:`MISSED_ROUTE_COMMITMENTS_HINT` cannot be
#: served here: it would assert a cause that is false and prescribe a re-read
#: that returns a byte-identical payload (#14780 review, cycle 3 finding 3).
MISSED_ROUTE_KIND_HINT = (
    "this IS a commitment question, but none of your `kind` filter's values is a "
    "commitment kind, so the RELEVANCE read answered instead. The commitment "
    "kinds are OBJECT kinds (ONTOLOGY \u00a75) named strategy, plan, goal and "
    "target: re-read with `kind` omitted (or one of those) and "
    "entity_type='object' through the `tortoise_search_knowledge` tool or the "
    "SDK's `search_knowledge(entity_type='object')`. The hosted `GET /v1/search` "
    "route takes neither entity_type nor kind, so it cannot apply this fix \u2014 "
    "asking again there returns the `entity_type` notice instead. Every row then "
    "carries the kind and the stage it stands on."
)

#: The reasons a strong cue can be seen without the population being served.
#: CLOSED, because a caller branches on the value: ``shape`` is no shape applying
#: (an appended constraint, an attributive participle), ``family`` is a shape that
#: DID fire on a population this read has no arm for \u2014 the ended population has
#: no arm for the entity_type (``ended.py``'s own refusal), or the commitment
#: kinds (Object kinds) have no arm for a non-object read, or the caller's
#: ``kind`` filter excludes every commitment kind. \u26d4 THE CAUSES ARE NOT ONE
#: AXIS: the LAST one refuses a read that IS ``object``, which is why the reason
#: is the same token but the HINT is chosen per axis (#14780 review, cycle 3
#: finding 3), and why the set of causes is stated here once rather than
#: re-enumerated beside each string.
MISSED_ROUTE_REASONS = ("shape", "family")

#: The frame a state CUE has to sit in before it counts as one. ⛔ This is the
#: ENDING-SIDE analogue of the shape table's start anchors, not a new vocabulary:
#: the cue words are :data:`_ENDING_WORDS` exactly, and what is added is the
#: minimal evidence that the sentence is a QUESTION or an IMPERATIVE rather than a
#: statement — a wh-word or auxiliary or imperative verb at the front, or a
#: trailing `?`. A statement (`the meeting was cancelled`) therefore carries no
#: cue, which is the property #13558's precision rounds were about: a note about an
#: ending is a note.
_QUESTION_FRAME = re.compile(
    r"^(?:what|which|who|whom|whose|when|where|why|how"
    r"|is|are|was|were|has|have|had|do|does|did"
    r"|can|could|should|would|will|shall|may|might|must"
    r"|list|show|tell|give|name|any|anything)\b")

#: The cue itself — an ENDED-STATE word, the same closed family the shapes use.
_ENDING_CUE = re.compile(rf"\b(?:{_ENDING_WORDS})\b")


def _normalise_query(text: str) -> str:
    """The ONE normalisation, shared by every shape and by the cue signal.

    ⛔ ONE PLACE, because two copies of a normalisation are two chances to
    disagree: a cue read on a raw string would fire on `is the plan` + U+00AD +
    `cancelled` while the shapes, seeing the folded form, declined \u2014 a notice
    for a question the detector does not even read the same way. The order is
    TRANSFORM -> LOWER -> NORMALISE, for the reasons :func:`detect_state_question`
    states at its call site (full-width input, NFD accents and the U+2044 fraction
    are all decided there, not here).
    """
    return " ".join(
        unicodedata.normalize("NFC", _fold_typography(str(text)).lower()).split())


def state_cue(text: str | None) -> str | None:
    """The ENDING cue this QUESTION carries, or ``None`` (#14033).

    This is the SIGNAL half of the detector, and it is deliberately wider than the
    shapes: it answers "did the caller ask about an ending at all", where a shape
    answers "is the asking an anchored one". The two are used for different jobs
    \u2014 a shape selects a population, this decides whether the read owes the
    caller a REPORT that no population was served \u2014 so this must fire on the
    states the shapes refuse, or the notice it feeds could never be emitted.

    \u26d4 IT IS NOT A ROUTER, and using it as one would re-open the whole hijack
    class: `which archived report has the Q3 numbers` and `which features are
    deprecated in v3` both carry the cue, and neither is a question the ended
    population can answer. The cue only ever adds a sentence to a reply; the
    shapes alone decide what the reply's rows are.

    Returns the matched word, so a caller can say WHICH word it saw.
    """
    if not text or not str(text).strip():
        return None
    t = _normalise_query(text)
    m = _ENDING_CUE.search(t)
    if m is None:
        return None
    # the frame: a QUESTION or an IMPERATIVE, never a statement. `t` is already
    # whitespace-collapsed, so `.endswith("?")` is only true when the question mark
    # is the last thing the caller typed.
    if _QUESTION_FRAME.match(t) or t.endswith("?"):
        return m.group(0)
    return None


def missed_route_payload(
        cue: str, reason: str, population: str | None = None, *,
        remedy: str | None = None) -> dict:
    """The report a read owes the caller when it declined to serve the population.

    One shape for every reason, so a caller branches on ``reason`` rather than on
    which fields happen to be present. ``routed`` is always ``False`` here: a read
    that DID route publishes ``routed: True`` through
    :func:`routed_payload`, and keeping the two constructors apart is what stops a
    caller reading a decline as a success.

    ``reason`` must be a member of :data:`MISSED_ROUTE_REASONS` \u2014 an open string
    would let a new arm ship a value no caller was told to expect, which is the
    same "documented term, invented value" defect ``read_status`` exists to prevent.

    ``population`` names the population the DECLINE refused, and only a ``family``
    refusal has one: a shape did not apply for ``shape``, so passing a population
    with it is refused rather than silently ignored. Defaulted to :data:`ENDED`
    because that was the only family refusal when this arm was written; the
    COMMITMENTS refusal passes its own, or a caller would be told the wrong
    population was declined.

    ``remedy`` overrides the default sentence for the ``family`` arm's
    (reason, population) pair.
    The pair is NOT always one cause or one remedy: the commitments population is
    refused on ``entity_type`` AND on ``kind``, and telling a caller to re-read
    with an ``entity_type`` it already passed is a false cause with a no-op fix
    (#14780 review, cycle 3 finding 3). Arms that refuse on a second axis pass
    that axis's own sentence here rather than reusing the first one's. It is
    REFUSED on the ``shape`` arm rather than ignored: that arm has one cause and
    one sentence, so an override there would be a field a caller could pass and
    never see \u2014 the same reason a ``population`` with ``shape`` is refused.
    """
    if reason not in MISSED_ROUTE_REASONS:
        raise ValueError(
            f"unrecorded missed-route reason {reason!r}; the closed set is "
            f"{MISSED_ROUTE_REASONS!r}")
    if reason == "shape":
        if population is not None:
            raise ValueError(
                f"a 'shape' decline refused no population ({population!r}): no "
                f"shape applied, so there was nothing to refuse")
        if remedy is not None:
            raise ValueError(
                f"a 'shape' decline has one cause and one sentence; an override "
                f"({remedy[:40]!r}...) would be silently ignored")
        population, hint = None, MISSED_ROUTE_HINT
    else:
        population = ENDED if population is None else population
        if remedy is not None:
            hint = remedy
        else:
            hint = (MISSED_ROUTE_COMMITMENTS_HINT if population == COMMITMENTS
                    else MISSED_ROUTE_FAMILY_HINT)
    return {
        "routed": False,
        "population": population,
        "reason": reason,
        "cue": cue,
        "hint": hint,
    }


def routed_payload(state_question: StateQuestion) -> dict:
    """The report a read publishes when it DID serve a state population.

    Additive to the decline payload rather than a separate channel: a caller who
    sees ``state_question`` at all has ONE key to branch on (``routed``), and the
    case that must never be silent \u2014 a routed read whose rows a caller might
    mistake for relevance hits — is stated rather than inferred.
    """
    return {
        "routed": True,
        "population": state_question.population,
        "shape": state_question.shape,
        "cue": state_question.cue,
    }


@dataclass(frozen=True)
class StateQuestion:
    """What state population a query asks about.

    ``population``: :data:`COMMITMENTS`, :data:`ENDED`, or ``None`` (no state
    question — the read keeps the relevance path it has always had, byte for
    byte). ``shape``: the cue-table row that matched, for diagnostics and for
    the routing test's table; ``None`` with a ``None`` population.
    ``cue``: the matched text, so a caller can say WHICH words selected the
    population instead of asserting one.
    """
    population: str | None = None
    shape: str | None = None
    cue: str | None = field(default=None)


def detect_state_question(text: str | None) -> StateQuestion:
    """Map a query to the state population it asks about (:data:`POPULATIONS`).

    Deterministic and bounded — one normalisation plus a scan of nine compiled
    patterns (six ending + three commitment), no model call and no IO, so the hot
    read path pays microseconds
    and the mapping is unit-testable offline. A ``None``/empty/whitespace query
    yields ``population=None``: full-scan mode and ``ended_scope`` are safe.

    ``ENDED`` takes precedence over ``COMMITMENTS`` when BOTH tables match the
    same question: the ending is the more specific question, and the ended
    population is the one that states how each record ended — the reverse
    precedence would answer a withdrawal question with everything still standing,
    the exact failure #13558 was filed for.

    ⛔ That precedence is OBSERVABLE, and the test that pins it says how (review
    P2-4): a single-table example cannot falsify it — `which commitments were
    withdrawn` matches only ``which_predicate``, so swapping the two loops moves
    nothing. A COMPOUND question matches both (`what are we committed to and has
    anything been withdrawn` is ``committed_to`` *and* ``existence``), and there
    the ordering decides the answer.

    The whole query is scanned; nothing is split off it (see ``_ENDING_SHAPES``
    for the measured reason the first-clause split was removed).
    """
    if not text or not str(text).strip():
        return StateQuestion()
    # ⛔ ONE NORMALISATION POINT, BEFORE ANY SHAPE MATCHES. The shapes carry
    # hand-written character classes (the head-noun token class admits `'`/`-`), and enumerating
    # every typographic spelling of an apostrophe or a hyphen inside those classes
    # is a losing game: a word processor, an autocorrect or a typesetter emits
    # U+2019 for an apostrophe and U+2010..U+2014 for a hyphen, and a decomposed
    # (NFD) `é` is a different string from the composed one. Measured before this
    # fold, each of these answered `0 rows` — the silent-empty answer the whole
    # shape exists to remove, because the relevance read excludes terminal
    # statuses (PR #14491 review cycle 3, P2):
    #     is the all–hands meeting cancelled     (U+2013)
    #     is the all‑hands meeting cancelled     (U+2011)
    #     is the all‐hands meeting cancelled     (U+2010)
    #     is the café plan archived             (NFD `e` + U+0301)
    # Folding here fixes them all at once, and keeps the regexes readable.
    # ⛔ NFC, NOT NFKC, AND THE DIFFERENCE IS LOAD-BEARING. Compatibility
    # normalisation also expands characters the word-run accepts into sequences
    # that contain a NON-word character — `NFKC("½")` is `1` + U+2044 FRACTION
    # SLASH + `2`, and U+2044 is not `[^\W_]`, so the run breaks and
    # `is the ½ price plan archived` answers `None` (measured, PR #14491 review
    # cycle 5, P1: it routed before the fold). NFC composes the NFD accent that
    # motivated the normalisation in the first place (`cafe` + U+0301 -> `café`)
    # and leaves fractions alone. ⛔ NFC ALSO FORGOES COMPATIBILITY FOLDING
    # (full-width Latin, ligatures) — and that costs NOTHING here, because
    # `[^\W_]` accepts any alphanumeric, so `is the ｐｌａｎ archived` and
    # `is the ﬁle plan archived` route either way (measured on both this head and
    # an NFKC mutant). An earlier cut of this note claimed full-width input
    # "keeps the relevance read"; that was false and is not repeated.
    # ⛔ EVERY DASH FOLDS TO `-`, AND THAT IS DELIBERATE — but it is why the
    # MULTI-WORD stops in `_NP_STOP` accept `[\s-]+` rather than `\s+`. `-` is a
    # member of the UNGUARDED token spelling (the guard below is what adds the boundary), so a dash with no spaces around it JOINS
    # the words either side into ONE token and a stop lookahead anchored at a token
    # start would never see the second word. ⛔ TWO DIFFERENT MECHANISMS COVER THAT,
    # and naming them matters: `is_predicate` runs `_NP_WORD_GUARDED`, which turns a
    # dash into a BOUNDARY exactly where a stop word follows it (`plan—not` refuses
    # while `all-hands` still joins), and the multi-word arms keep `[\s-]+` because
    # the arm itself has to cross the dash (`to—be`, `far—from`, `of—retired`;
    # measured: reverting either widening to `\s+` flips its pinned rows to `ended`).
    # So `no—longer` needs no `no[\s-]+longer` arm at all — `no` is not a stop word,
    # the guard refuses `-longer`, and the flat `longer` arm stops the spaced
    # spelling at the next token.
    # ⛔ FOLDING A SEPARATOR DASH TO A SPACE INSTEAD IS WRONG, and it was
    # measured: `committed_to`'s terminator admits `[—–-,.;:!?]` and depends on
    # the dash still being THERE, so folding it away silently dropped
    # `what are we currently committed to — pricing, …` out of the commitments
    # population into the relevance read (a P0 in review cycle 7, which also
    # red-ed the sibling pin). So the dash survives as punctuation and the STOPS
    # are written to cross it.
    # ⛔ AND THE SET IS THE `Pd` CATEGORY, NOT AN ENUMERATION. Listing
    # U+2010..U+2014 missed 20 of Unicode's 26 `Pd` code points, and the ones real
    # tooling emits are U+2015 (a horizontal bar) and U+FF0D (full-width) — each
    # turned a routable state question into the same silent-empty fallthrough,
    # including the commitments row above for U+2015 (measured, review cycle 8).
    # ⛔ The SOFT HYPHEN U+00AD is NOT a `Pd` — it is `Cf`, and it is the `Cf` rule
    # below that handles it (a list of dashes would have missed it too). So the
    # fold is: every `Pd` -> `-`, the quote set -> `'`, and zero-width FORMAT
    # characters (`Cf`) -> a SPACE (⛔ not dropped — dropping joins the words either
    # side and lets `plan<U+00AD>not` bypass the negation arms). The
    # ASCII fast path keeps the common case free: the explicit table handles the
    # usual suspects, and the per-character category pass runs only when the
    # result is still non-ASCII.
    # ⛔ THE ORDER MATTERS AND IS TRANSFORM -> LOWER -> NORMALISE: normalising LAST
    # means the composed form is what the shapes see, and lowering before the
    # composition means a decomposed accent still composes afterwards. The
    # transform is idempotent on its own output, so a caller that already sent
    # ASCII passes through unchanged.
    t = _normalise_query(text)
    for shape, pattern in _ENDING_SHAPES:
        m = pattern.search(t)
        if m:
            # ⛔ THE DASH-COMPOUND BACKSTOP, and it is checked HERE rather than inside
            # the pattern because it is a property of the WHOLE query, not of the
            # matched span: a dash anywhere in a space-delimited token is a weld
            # attempt unless that token is registered vocabulary. `continue` (not
            # `return`) so a declined `is_predicate` still lets a later shape match
            # — this rule may only ever DECLINE one shape, never suppress the others.
            # ⛔ ONE SHAPE RUNS IT TODAY, AND THAT IS A RECORDED DECISION, NOT A
            # GAP (PR #14780 review, finding 1): the guard is reached only for
            # `is_predicate`. `which_predicate`'s head slot is a plain ASCII class
            # (`[a-z]+` — no `-` IN the class), so it cannot weld today. ⚠️ Do NOT
            # read that as safety: measured on a widened cut (`[a-z][a-z-]*`),
            # `which plans—cancelled were archived` and `which plans—we-cancelled were
            # archived` reach the ended population — the WHOLE population, for a
            # question whose predicate is `archived` — and, before the dash-weld pin
            # was added to the served-note row (`ebf72fe548`), every test stayed
            # green, because the dash-weld sweep sweeps only the `is_predicate` frame
            # (`tests/test_14033_state_cue_gap.py::test_the_dash_weld_class_leaks_nothing_across_the_sweep`
            # builds `is the plan<sep><weld> <ending>`). So the widening that was
            # measured and REJECTED stays rejected, and any future widening of that
            # head slot is only spelling-robust if it ALSO extends this backstop to
            # `which_predicate` — the served note's stated bound is the other half of
            # the same decision (`ROUTING_NOTE`, pinned by
            # `test_the_served_note_discloses_the_head_noun_bound_it_enforces`).
            if shape == "is_predicate" and not _admits_dash_joined_tokens(t):
                continue
            return StateQuestion(ENDED, shape, m.group(0))
    for shape, pattern in _COMMITMENT_SHAPES:
        m = pattern.search(t)
        if m:
            return StateQuestion(COMMITMENTS, shape, m.group(0))
    return StateQuestion()


__all__ = [
    "COMMITMENTS",
    "ENDED",
    "INCLUDE_RETRACTED_IS_DEPRECATED_ALIAS",
    "MISSED_ROUTE_COMMITMENTS_HINT",
    "MISSED_ROUTE_FAMILY_HINT",
    "MISSED_ROUTE_HINT",
    "MISSED_ROUTE_KIND_HINT",
    "MISSED_ROUTE_REASONS",
    "POPULATIONS",
    "ROUTING_DOC",
    "ROUTING_NOTE",
    "ROUTING_POINTER",
    "ROUTING_URL",
    "SCOPES",
    "SCOPE_ALL",
    "SCOPE_CURRENT",
    "SCOPE_CURRENT_LINE",
    "SCOPE_HISTORY",
    "SCOPE_OMITTED_LINE",
    "StateQuestion",
    "detect_state_question",
    "history_with_family_refusal",
    "history_with_knobs_refusal",
    "history_with_query_refusal",
    "include_retracted_conflict_refusal",
    "missed_route_payload",
    "routed_payload",
    "state_cue",
    "unknown_scope_refusal",
]
