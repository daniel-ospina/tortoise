"""#11824 S0 — THE write door for the lifecycle ``status`` word.

Every **knowledge kind** (``:Point``, ``:Object``, ``:Subject``) carries ONE
lifecycle word from a closed set of four — ``draft`` · ``live`` · ``deprecated``
· ``superseded`` — and this module is the one place that decides whether a
caller's value is that word. Design of record:
``docs/plans/2026-11-15-state-lifecycle-and-pipelines.md`` §3 (the four words)
and §3.2 (what is deliberately not a word). Issue of record: #11824.

WHY THIS EXISTS. ``:Point`` and ``:Subject`` had a write-side vocabulary and
``:Object`` had **none** — ``commit_ops`` recorded that as a constraint
(``"The OBJECT family STILL has no write-side vocabulary guard"``), because the
declared words differed per pack and a single shared set would refuse real ones.
The model answers that by moving a pack's own words onto the **position** axis
(its pipeline stages) and closing the **lifecycle** axis at four, so one set is
correct for every knowledge kind. The failure this door prevents is measured:
``tortoise_create_entity`` / ``tortoise_update_entity`` accepted
``status='outdated'``, ``'archived'`` or ``'garbage'`` on an Object, and a
reader's filter set was then the only thing standing between a junk word and a
row that reads as CURRENT (``assembly._RECALL_OBJECT_EXCLUDED_STATUSES``
carried ``outdated`` for exactly that reason — a read-side defence for a write
door that did not validate).

THE FOUR OUTCOMES, IN THIS ORDER (``docs/ax/ax-principles.md`` §1–§2, §5; the
shape is copied from ``tortoise/validity.py::read_caller_end`` /
``validate_validity_precision``, which apply the same ruling to the window end):

1. **a different spelling of a legal word** — case, surrounding whitespace
   (``'LIVE'``, ``' Live '``). The intent is unambiguous and only the form is
   off, so it is normalised and the write proceeds, **silently**. A receipt for
   a re-spelling asks the caller to re-express something we already understood
   (AX §1).
2. **a declared synonym** — ``archived`` or ``retracted``: both mean *ended, and
   nothing replaced it*, which is exactly ``deprecated``. The word is stored as
   ``deprecated``, the write proceeds, **silently** (AX §1: a synonym supplies no
   meaning we did not already have, so there is nothing to echo).
3. **``outdated``** — REFUSED. It says *ended* without saying whether anything
   replaced it, so it names one of two different lifecycle words. AX §2:
   **never pick a meaning for the caller** — the refusal names both, and both
   repairs are writable.
4. **a position word written as a status** — ``in_progress``, ``completed``,
   ``active``, ``paused``. REFUSED, with a **per-word** repair, because each
   names a different place in the pipeline (§4 of the design): position lives on
   the stage axis, never on the lifecycle one.
5. **anything else** — REFUSED, third part naming the four words.

**The admission test (AX §5)** is what makes this admissible: every refusal
above has a *writable* third part — the caller recovers by resubmitting a legal
word, by choosing between two named ones, or by advancing a stage. No row
refuses where the fix cannot be written, and no row refuses on a spelling.

**The counting device** is ``validity.END_WRITE_OUTCOMES``' own shape: a
process-local dict with one key per outcome. ``normalised`` and ``refused`` are
**different counts**, never one label (AX §2: the reported state must not
flatten different failures into one label) — a silent normalisation is a
successful write and a refusal is not, so a single "invalid status" counter
could never answer *"is the vocabulary too narrow?"* (which shows up as the same
refusal recurring) or *"how many calls arrive in the wrong spelling?"* (which
shows up as normalisations). Read it with
``dict(STATUS_WRITE_OUTCOMES)``.

⛔ **AN ``:Event`` NOW CARRIES THIS VOCABULARY TOO** — the reversal of #13100
(#15147, owner ruling 2026-12-03). The paragraph that used to sit here said the
opposite (*"an ``:Event`` has no lifecycle (design §8 — #11825)"*); that decision
was reversed because a **deliberation is one record whose pre-open, open,
concluded and called-off states must read through the same id**. The four words
were already enough — no new word was minted — and what the reversal adds is the
``(endedAt, outcome, word)`` state table below, which is the decision half of
this same door. ``tests/test_15147_decision_state_table.py`` pins every row of
it, and the two ``OVERRIDES`` lines live on #15147 and on #13100.

Operational node kinds (``:PipelineStage``, ``:Batch``) still keep their own
vocabularies: this module is imported only by the knowledge-kind write doors.
"""
from __future__ import annotations

import logging

_logger = logging.getLogger(__name__)

#: THE lifecycle vocabulary — one closed write set for every knowledge kind.
#: Order is the design's §3 table order (promotion order), and it is what the
#: refusals render, so a caller reads the same list everywhere.
LIFECYCLE_STATUS_VALUES: tuple[str, ...] = (
    "draft", "live", "deprecated", "superseded",
)

LIFECYCLE_STATUS_SET: frozenset[str] = frozenset(LIFECYCLE_STATUS_VALUES)

#: DECLARED SYNONYMS — a legal intent under another spelling, stored as the
#: canonical word. Both mean *ended, and nothing replaced it* (design §3.1's
#: verb table: retire / withdraw / retract / reject / abandon / drop all land on
#: ``deprecated``). ``archived`` additionally carried the *"do not show me this"*
#: collision the model removes (§3.2): hiding is a reader's filter, so the ending
#: is what the record keeps.
#:
#: ⚠️ One-way, and the direction is the point: a caller may WRITE ``archived``
#: or ``retracted``; nothing reads them back as distinct words. Stored rows keep
#: whatever they hold (no backfill, #11824 §1), which is why the families' READ
#: sets still name the legacy words as deltas — a read vocabulary answers "which
#: STORED states are dead", a write vocabulary answers "which words may be
#: minted", and the net stays wider than the door (#2977).
LIFECYCLE_STATUS_SYNONYMS: dict[str, str] = {
    "archived": "deprecated",
    "retracted": "deprecated",
}

#: THE TWO ENDINGS, and the only two words in the closed set that ``status``
#: cannot come back from. Design §3's table says so for both: ``deprecated`` —
#: *"Final"*, and ``superseded`` — *"Final, with one measured exception: an
#: Object/Subject un-supersede is admitted when the write clears every
#: lifecycle carrier (``sdk.py:49564-49591``, #12786)"*, and that exception is
#: a property of a **verb** that writes the carriers. Anything that writes the
#: word WITHOUT a verb — a pack-declared ``folds[]`` target writing raw Cypher
#: (``projection/entities.py``'s ``SET o.status = $status``) — can therefore
#: never clear it.
#:
#: This constant exists so the ending question has ONE home. The fold validator
#: (``status_folds.validate_status_decl``, #11927) is its first consumer; a
#: second caller that re-spelled ``{"deprecated", "superseded"}`` would be a
#: second answer free to disagree with this one, which is the class of drift
#: ``docs/ONTOLOGY.md`` §4.7's window discussion keeps re-recording.
LIFECYCLE_ENDING_WORDS: frozenset[str] = frozenset({"deprecated", "superseded"})

#: The retired word that named an ENDING without saying which one. It is not a
#: word a writer may mint (``read_caller_status`` refuses it — design §3.2), but
#: a stored row may still carry it and every reader treats it as ended, so
#: anything that MINTS a status word has to treat it as an ending too.
RETIRED_STATUS_WORD: str = "outdated"


def is_lifecycle_ending(word: object) -> bool:
    """Is ``word`` an ENDING — under any spelling the write door maps to one?

    Three shapes, and each is already a decision elsewhere, so this function is
    a *reader* of them rather than a fourth list:

    * the two words of :data:`LIFECYCLE_ENDING_WORDS`;
    * a DECLARED SYNONYM of one (:data:`LIFECYCLE_STATUS_SYNONYMS` —
      ``archived`` / ``retracted`` both mean ``deprecated``), because a raw write
      of a synonym lands on a row every reader treats as ended;
    * :data:`RETIRED_STATUS_WORD` (``outdated``), which names one of the two
      endings and is refused at the write door for exactly that reason — a row
      carrying it is read as ended, so minting it is minting an ending.

    Case and surrounding whitespace are normalised, the same way the write door
    normalises them: ``' Deprecated '`` is the word, not a different one.
    """
    if not isinstance(word, str):
        return False
    normalised = word.strip().lower()
    if normalised in LIFECYCLE_ENDING_WORDS:
        return True
    if normalised in LIFECYCLE_STATUS_SYNONYMS:
        return True
    return normalised == RETIRED_STATUS_WORD

#: A **position** word is a stage, not a lifecycle state (design §3.2). Each
#: carries its OWN repair, because each names a different place in the pipeline:
#: the refusal is only performable if it says which place (§4.1 — the slot is
#: what carries the meaning, so a word that names a slot needs the stage named
#: for it, and a word that is only ever a slot name says so).
_POSITION_WORD_REPAIRS: dict[str, str] = {
    "in_progress": (
        "`in_progress` is a POSITION, not a lifecycle word — advance the work "
        "instead: `advance_stage(<id>, <pipelineKey>, <the stage in the "
        "`active` slot>)`. The CORE work-item pipeline spells that stage "
        "`in_progress`; a pack declares its own spelling (`packs/venture` "
        "declares `in-progress`), so pass the id YOUR pipeline declares — a "
        "literal from another pipeline parks as an unknown stage. The `status` "
        "field keeps one of the four lifecycle words, and a thing in progress "
        "is still `live`."
    ),
    "completed": (
        "`completed` is a POSITION, not a lifecycle word — advance the work "
        "instead: `advance_stage(<id>, <pipelineKey>, 'done')`, the `terminal` "
        "stage whose outcome is `completed`. An achievement or a finish is "
        "never written as a lifecycle ending, because a terminal stage can be "
        "reopened (`advance_stage(..., reopen=True)`) while a lifecycle word "
        "cannot."
    ),
    "paused": (
        "`paused` is an INTERRUPTION, not a lifecycle word — advance the work "
        "instead: `advance_stage(<id>, <pipelineKey>, <the stage in the "
        "`suspended` slot>)`. A paused thing has not ended, so its `status` "
        "stays `live`."
    ),
    "active": (
        "`active` is a SLOT (`entry` / `active` / `suspended` / `terminal`) "
        "before it is anything else, so on its own it does not say which stage "
        "you mean — name that stage and advance it: "
        "`advance_stage(<id>, <pipelineKey>, <stageId>)`. Some pipelines DO "
        "declare a stage whose id is `active` (`packs/venture` declares it in "
        "three), and there the word is the stage to pass; what it never is, is "
        "a `status`. The `status` field keeps one of the four lifecycle words, "
        "and a thing being worked on is `live`."
    ),
}

#: The retired word that used to be a lifecycle state and now names a CHOICE
#: between two of the four (design §3.2: *"the past name of the Point 'no longer
#: counts' mechanism"*). Refused, never normalised — see ``read_caller_status``.
_OUTDATED_REPAIR = (
    f"`{RETIRED_STATUS_WORD}` is retired and names TWO different lifecycle "
    "words — it says "
    "the record ENDED without saying whether anything replaced it. Resubmit as "
    "`deprecated` (nothing replaced it — `archived` is its synonym) or "
    "`superseded` (name the successor in `supersededBy`; a Point names it with "
    "`supersede_point`)."
)

#: The forms the field accepts, quoted into EVERY refusal — a refusal that does
#: not name the repair manufactures a retry loop (§7 trap 2 of the validity
#: door's ledger; the same rule, the same reason).
_ACCEPTED_FORMS = (
    "every knowledge kind accepts `draft`, `live`, `deprecated` (and its "
    "synonyms `archived` / `retracted`, which are stored as `deprecated`) and "
    "`superseded` — and the same word in another case, or with surrounding "
    "whitespace, is accepted"
)

#: THE MEASUREMENT (#11824 S0, AX §2). One key per OUTCOME, because a silent
#: normalisation and a refusal are different facts:
#:
#: * ``normalised`` counts a write the door UNDERSTOOD and stored as the
#:   canonical word — a re-spelling (``'LIVE'``) or a synonym (``archived``).
#:   The write succeeded; nothing is reported to the caller.
#: * ``refused`` counts a write the door declined, with the repair named.
#:
#: A single counter would have made the two indistinguishable, which is exactly
#: what AX §2 forbids. Process-local (the ``caplog`` line carries the value for
#: anything durable); read it with ``dict(STATUS_WRITE_OUTCOMES)``.
STATUS_WRITE_OUTCOMES: dict[str, int] = {"normalised": 0, "refused": 0}


def _render(value: object) -> str:
    """``repr(value)`` that CANNOT escape as its own exception (#12906 P3).

    A refusal interpolates the refused value, and for a non-``str`` that is the
    CALLER'S ``__repr__``. A caller whose ``__repr__`` raises would otherwise turn
    the promised ``ValueError`` into its own exception class — measured on the
    guard this door replaces (``RuntimeError: repr-boom``). The contract is "refuse
    with ``ValueError``", so the rendering is contained here, once.
    """
    try:
        return repr(value)
    except Exception:
        return f"<{_render_type(value)} whose repr() raised>"


def _render_type(value: object) -> str:
    """``type(value).__name__`` that CANNOT escape as its own exception.

    The sibling of :func:`_render` on the CLASS-NAME axis, and it needed a pin of
    its own (#12910): a caller can hand in a value whose METACLASS raises from
    ``__name__`` — ``class _BoomInt(metaclass=_BoomMeta)`` with
    ``int`` semantics is a perfectly good ``status`` payload — and the
    shape arm's ``{type(value).__name__}`` then replaced the promised
    ``ValueError`` with the metaclass's own ``RuntimeError`` (MEASURED:
    ``RuntimeError: name-boom`` out of this module). Same rule, same containment:
    the exception CLASS is the refusal's contract, so no caller-controlled
    lookup runs unguarded on the way to the message.
    """
    try:
        name = type(value).__name__
    except Exception:
        return "<unreadable class name>"
    # ⛔ The READ surviving is not enough. A `__name__` property may ANSWER with
    # something that is not a `str`, and the f-string in `_refusal` then renders
    # it with the CALLER's own `__format__` — the same escape, one step later
    # (measured on the sibling helper in `sdk.py`: `RuntimeError: fmt-boom`).
    # Rendering the unreadable answer as the same placeholder keeps the message
    # a plain `str` on every path.
    return name if type(name) is str else "<unreadable class name>"


def _refusal(value: object, fault: str, repair: str, *,
             count: bool = True) -> ValueError:
    """Count, log and describe ONE refused caller status (#11824 S0).

    Three parts, in this order (AX rule 2): that it refused, exactly what
    failed, and exactly what to do about it. Returned (not raised) so the
    caller's ``raise ... from None`` keeps the caller-facing traceback free of
    this module's internals — the same device ``validity._end_refusal`` uses.

    ``count=False`` is for a caller ASKING the question rather than ATTEMPTING
    a write (``status_refusal_reason``): nothing was declined, so nothing may
    land in ``STATUS_WRITE_OUTCOMES`` — a validator that asked about 200 items
    of a rejected bundle would otherwise dominate a counter whose stated
    purpose is *"is the vocabulary too narrow?"*.
    """
    if count:
        STATUS_WRITE_OUTCOMES["refused"] += 1
    message = (
        f"status {_render(value)} was refused: {fault}. {repair} "
        f"({_ACCEPTED_FORMS}; ONTOLOGY §3 of #11824's model.)"
    )
    _logger.warning("status refused at the write door: %s", message)
    return ValueError(message)


def read_caller_status(value: object, *, kind: str = "",
                       count: bool = True) -> str:
    """Read a caller's ``status`` for INTENT on the way in — THE one home.

    ``kind`` only shapes the message (``":Point"``, ``":Object"``, ``":Subject"``)
    — the vocabulary is the same for every knowledge kind, which is the whole
    point of the model. Returns the word TO STORE. Raises ``ValueError`` (three
    parts) for anything the door refuses.

    The order of the arms is the ruling's order, and each arm's reporting is
    decided by what it does to the MEANING (§1):

    * whitespace/case around a declared word, or a declared synonym → the meaning
      is unchanged, so the write proceeds **silently**;
    * ``outdated`` → the meaning is ambiguous *between two declared words*, so it
      is refused and both are named (never picked, §2);
    * a position word → the meaning belongs to ANOTHER AXIS, so it is refused
      with the stage named (§3.2, §4);
    * anything else → refused with the vocabulary named.

    ⛔ A NON-STRING IS REFUSED, not coerced. ``status=['live']`` used to be
    STORED on an ``:Object`` (it is not a dead word, so the read families
    treated the row as current), and coercing it here would mint a word the
    caller never wrote. The refusal names the vocabulary, which is a performable
    third part.

    ⛔ THE SPELLING DECISION READS THE CONTENT, NEVER THE CALLER'S METHODS.
    ``isinstance(x, str)`` is not the boundary — a STR SUBCLASS keeps the
    caller's ``__str__``/``strip``/``lower``/``__eq__``, so ``token =
    value.strip().lower()`` would let it forge a word the caller never wrote
    (#12896, #12906). The gate is therefore ``issubclass(type(value), str)`` (an
    object can claim ``__class__ = str``, which ``isinstance`` believes and which
    makes ``str.__str__`` raise), and the content is read with ``str.__str__``,
    which cannot consult an override. Everything after that operates on a PLAIN
    ``str``, so no later comparison can be lied to either.
    """
    if not issubclass(type(value), str):
        raise _refusal(
            value,
            f"a status must be a plain string, and {_render_type(value)} is "
            f"not one",
            "Pass the word itself, as a string.",
            count=count,
        ) from None
    token = str.__str__(value).strip().lower()
    if token in LIFECYCLE_STATUS_SET:
        # A re-spelling of a legal word: same meaning, stored canonically,
        # reported to nobody (AX §1). Counted, because the ratio of
        # re-spellings to clean writes is the measurement that says whether
        # callers are guessing at the vocabulary.
        if token != str.__str__(value) and count:
            STATUS_WRITE_OUTCOMES["normalised"] += 1
        return token
    synonym = LIFECYCLE_STATUS_SYNONYMS.get(token)
    if synonym is not None:
        # A declared synonym: the meaning is one we already have, so the store
        # gets the canonical word and the caller gets no receipt (AX §1).
        if count:
            STATUS_WRITE_OUTCOMES["normalised"] += 1
        return synonym
    if token == "outdated":
        raise _refusal(
            value,
            "it says the record ended but not whether anything replaced it, so "
            "it does not name a lifecycle word",
            _OUTDATED_REPAIR,
            count=count,
        ) from None
    position = _POSITION_WORD_REPAIRS.get(token)
    if position is not None:
        raise _refusal(
            value,
            "it is a position word written as a status, and position and "
            "lifecycle are different fields",
            position,
            count=count,
        ) from None
    raise _refusal(
        value,
        f"it is not a lifecycle word for {kind or 'any knowledge kind'}",
        "Pass a lifecycle word.",
        count=count,
    ) from None


def status_refusal_reason(value: object, *, kind: str = "") -> str | None:
    """``read_caller_status`` as a QUESTION: the repair text, or ``None``.

    For a door that has to report a refusal it did not raise — the ingest bundle
    validator (``sdk._validate_bundle``) refuses an item at PHASE 1 so a bad
    status cannot abort step 3 after the point writes committed (#7925's
    partial-mutation class). It must ask exactly the question the writer asks,
    so it calls this rather than re-spelling the vocabulary; ``None`` means the
    writer would accept the value.

    ⛔ IT DOES NOT COUNT. ``read_caller_status`` increments
    ``STATUS_WRITE_OUTCOMES``, but a bundle validation STORES nothing and
    DECLINES nothing — it only asks. ``count=False`` keeps the measurement
    device honest: a rejected 200-item bundle would otherwise flood a counter
    documented as *"how many writes the door declined"*.
    """
    try:
        read_caller_status(value, kind=kind, count=False)
    except ValueError as exc:
        return str(exc)
    return None


# ═════════════════════════════════════════════════════════════════════════
# THE DECISION STATE TABLE (#15147 S3) — the second half of this write door
# ═════════════════════════════════════════════════════════════════════════
#
# A decision is an EVENT with a lifecycle, and its state is decided by THREE
# fields — ``endedAt``, ``outcome`` and the lifecycle ``status`` word — never by
# the word alone. The authoritative table is
# ``docs/plans/2026-12-03-decision-process-and-options.md`` §1:
#
#   planned, not opened        endedAt absent, outcome absent,  draft
#   open                       endedAt absent, outcome absent,  live
#   concluded                  endedAt set,    outcome present, live | superseded
#   called off                 endedAt set,    outcome absent,  deprecated
#   replaced before concluding endedAt set,    outcome absent,  superseded
#
# ⛔ THE TABLE IS THE AUTHORITY. This module does not classify an unlisted
# combination into the nearest row — it REFUSES it, because a silent
# classification is how a called-off decision becomes indistinguishable from an
# open one. The two consequences the issue names are read straight off the
# table: a finished ``live`` decision MUST carry an outcome, and a
# ``deprecated`` record NEVER does.
#
# WHY THE FIELDS AND NOT THE WORD: the word cannot tell a concluded decision
# from an open one — both read ``live``. "Was a menu weighed?" is answered by
# the OUTCOME slot (note §1), which is why the reads below key on the fields.

#: The event kind whose lifecycle the table governs. The table is the DECISION
#: state model, not a rule for every dated fact: a meeting with ``endedAt`` set
#: and no outcome is an ordinary finished occurrence, not a malformed decision,
#: and refusing it would be the over-rejection class this repo's guards keep
#: recording. Spelling is compared case- and whitespace-insensitively and a
#: namespaced form is tolerated (``core:decision``), because a pack-namespaced
#: kind is the same intent.
DECISION_EVENT_KIND: str = "decision"

#: The literal ``outcome`` value meaning *concluded without choosing anything*.
#: A VALUE, not an absence (note §1) — and it is what makes a ``none`` outcome
#: distinguishable from a decision that has not concluded yet.
DECISION_OUTCOME_NONE: str = "none"

#: The ``draft`` word, named here so the table reads as the design note does
#: rather than through a positional index into the vocabulary tuple.
DRAFT_STATUS_WORD: str = "draft"


def names_a_decision(event_kind: object) -> bool:
    """Is ``event_kind`` the DECISION kind (any spelling / namespace)?

    ONE reader, because the table's scope must not be re-spelled at the four
    write doors: a door whose test disagreed by a case or a namespace prefix
    would enforce the table on a subset of the decisions — the "a door list is
    not a boundary" class the gates around this one already record.
    """
    if not isinstance(event_kind, str):
        return False
    token = event_kind.strip().lower()
    if token == DECISION_EVENT_KIND:
        return True
    # A namespaced kind (`core:decision`, `pkg:x:decision`) — the segment after
    # the LAST colon is the local name a pack declares.
    return token.rsplit(":", 1)[-1] == DECISION_EVENT_KIND


def _outcome_present(outcome: object) -> bool:
    """Is an outcome RECORDED? Absence is ``None``/missing, never ``""``.

    ``""`` is refused by :func:`decision_state_violation` (the empty-value arm),
    so "present or absent" never has to be decided for it here.
    """
    return outcome is not None


def ended_fields_state(ended_at: object, outcome: object) -> str:
    """The FIELD-ONLY state name — the note's reads, without the word.

    * ``planned-or-open`` — ``endedAt`` absent;
    * ``concluded`` — ``endedAt`` set AND an outcome recorded;
    * ``ended-without-outcome`` — ``endedAt`` set with no outcome (called off,
      or replaced before it concluded).

    ⛔ These are the reads the model defines (note §1), and they exist so no
    reader has to test the WORD to know whether a decision finished — the word
    cannot tell a concluded decision from an open one (both are ``live``).
    """
    if ended_at in (None, ""):
        return "planned-or-open"
    return "concluded" if _outcome_present(outcome) else "ended-without-outcome"


def is_decision_finished(ended_at: object) -> bool:
    """Finished = ``endedAt`` is SET. The model's own definition (note §1).

    Not the word: a ``live`` decision may be open OR concluded.
    """
    return ended_at not in (None, "")


def is_decision_concluded(ended_at: object, outcome: object) -> bool:
    """Concluded = finished AND an outcome recorded. "We decided something"."""
    return is_decision_finished(ended_at) and _outcome_present(outcome)


def decision_state_violation(ended_at: object, outcome: object,
                             word: object) -> str | None:
    """The table as a PREDICATE: ``None`` when legal, else the fault sentence.

    Pure and read-only, so the same rule answers a write door, a validator and
    a test — there is no second spelling of the table anywhere.

    ## The six legal rows, plus one undecided shape

    ``(word, endedAt, outcome)``:

      ``draft``       absent  absent   planned, not opened
      ``live``        absent  absent   open
      ``live``        set     present  concluded
      ``superseded``  set     present  concluded, then replaced
      ``deprecated``  set     absent   called off
      ``superseded``  set     absent   replaced before concluding

    ⛔ **An UNDECLARED word is legal only when NOTHING is declared.** A legacy
    decision Event carrying no ``status``, no ``endedAt`` and no outcome asserts
    no lifecycle state and is accepted — the reversal GRANTS a lifecycle, it does
    not impose one on records written before it. The moment either FIELD is
    declared the word must be declared too and must match its row; otherwise a
    record could be concluded with no word, and every reader that keys on the
    word (the supersession readers above all) would serve it as current.
    ``(None, absent, absent)`` is that one accepted shape.

    A word OUTSIDE the four is not this function's to diagnose —
    :func:`read_caller_status` owns that refusal, with the per-word repair — but
    it is refused here too rather than silently accepted, so the table cannot be
    defeated by a door that skipped the vocabulary read.
    """
    has_end = is_decision_finished(ended_at)
    has_out = _outcome_present(outcome)
    if isinstance(outcome, str) and outcome == "":
        return (
            "`outcome` is present but EMPTY, which is neither an option id nor "
            f"the literal `{DECISION_OUTCOME_NONE}` — an empty value reads as "
            "absent to one reader and as a value to another")
    if word is None:
        if not has_end and not has_out:
            return None
        return (
            "the record declares `endedAt`/`outcome` but no lifecycle word, so "
            "nothing says whether it concluded, was called off or was replaced "
            "— declare the word its row names")
    if not isinstance(word, str) or word not in LIFECYCLE_STATUS_SET:
        return (
            f"`{_render(word)}` is not one of the four lifecycle words "
            f"({', '.join('`' + w + '`' for w in LIFECYCLE_STATUS_VALUES)})")
    # ── the table, row by row ─────────────────────────────────────────────
    if word == DRAFT_STATUS_WORD:
        if has_end or has_out:
            return (
                "`draft` means planned and NOT OPENED, so it cannot carry an "
                "`endedAt` or an `outcome` — a decision that ran is `live`")
        return None
    if word == "live":
        if has_end and not has_out:
            return (
                "a FINISHED `live` decision must record an outcome — the "
                "selected option's id, or the literal "
                f"`{DECISION_OUTCOME_NONE}` if nothing was chosen. A decision "
                "that ended without an outcome is `deprecated` (called off) or "
                "`superseded` (replaced)")
        if not has_end and has_out:
            return (
                "an outcome is recorded but `endedAt` is absent, so the record "
                "claims to have concluded without saying when — set `endedAt`")
        return None
    # From here the word is one of the two ENDINGS.
    if not has_end:
        return (
            f"`{word}` is a FINAL word, so `endedAt` must be set — an ending "
            "without an end time reads as a live record with a dead word")
    if word == "deprecated":
        if has_out:
            return (
                "a `deprecated` decision is one that was called off, so it "
                "NEVER carries an outcome — drop the outcome, or record the "
                "decision as concluded (`live`) instead")
        return None
    # `superseded` — legal both ways: concluded-then-replaced (outcome present)
    # and replaced-before-concluding (outcome absent). Both rows set `endedAt`.
    return None


def read_decision_state(*, ended_at: object, outcome: object, word: object,
                        door: str) -> None:
    """Refuse an illegal ``(endedAt, outcome, word)`` triple — the write door.

    Three parts, in this order (AX rule 2): that it refused, exactly what
    failed, and exactly what to do. The REPAIR is the table itself, because
    every legal tuple is writable — so the caller always has somewhere to go,
    which is what makes the refusal admissible under AX §5.

    ``word`` is the word that WOULD be stored (already normalised through
    :func:`read_caller_status`), so a declared synonym is judged as the word it
    becomes — ``archived`` is ``deprecated`` and is held to that row.

    ``door`` names the surface, per ``docs/ax/ax-principles.md`` (#10183).
    """
    fault = decision_state_violation(ended_at, outcome, word)
    if fault is None:
        return
    STATUS_WRITE_OUTCOMES["refused"] += 1
    message = (
        f"decision state refused at `{door}`: {fault}. The legal states are "
        "exactly these five, decided by ALL THREE of `status`, `endedAt` and "
        "`outcome`: (1) planned, not opened = no `endedAt`, no `outcome`, "
        f"`status='{DRAFT_STATUS_WORD}'`; (2) open = no `endedAt`, no "
        "`outcome`, `status='live'`; (3) concluded = `endedAt` set, an outcome "
        f"(an option id or the literal `'{DECISION_OUTCOME_NONE}'`), "
        "`status='live'`; (4) called off = `endedAt` set, NO outcome, "
        "`status='deprecated'`; (5) replaced = `endedAt` set, `status="
        "'superseded'` (with an outcome if it had concluded). Any other "
        "combination has no row, so it is refused rather than classified. "
        "(#15147 S3; docs/plans/2026-12-03-decision-process-and-options.md §1.)"
    )
    _logger.warning("decision state refused at the write door: %s", message)
    raise ValueError(message)
