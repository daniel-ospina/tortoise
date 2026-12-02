"""Incompatibility that is COMPUTED, not judged — the arithmetic leg (#14924).

The owner ruling on #14924: a NAND is incompatibility under constraints, and one of
its three sources is **quantitative**. *"Fund A takes 60 % of the budget and fund B
takes 70 %"* is not a lexical conflict — the two sentences do not even disagree in
wording. It is a conflict because one budget cannot be spent at 130 %. No sentence
will ever say so, and a model must not be asked to do the sum it could decline.

⛔ Three rules this module exists to keep:

1. **A model never does arithmetic here.** Every number that decides is computed in
   code from typed quantities; the model's role (elsewhere) is to name what the
   quantities are, never to compare them.
2. **Exact, never float.** Percentages and money are ``Fraction``/minor-unit ints —
   the same discipline ``tortoise/money.py`` records (*"amountMinor int … NEVER a
   float"*), because ``0.1 + 0.2 != 0.3`` is how a resource check becomes a
   coin flip.
3. **Abstain is a result.** A unit mismatch, two different periods, a missing
   bound, an unparseable quantity — each returns ``None`` with the reason recorded.
   Silence is the correct output of a check that cannot decide.

Percentages are deliberately NOT a graph value: ``value_normalizer`` classifies
``12%`` as ``not_money_percent`` and drops it, because §4 of the value design has
no percentage value kind. This module holds a percentage privately as a
``Quantity`` and never persists it, so nothing about the money/value contract
changes (that would be a reopen of a recorded decision, not a bug fix).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

__all__ = [
    "SHARE_OF_ONE_WHOLE",
    "ConstraintVerdict",
    "Quantity",
    "check_pair",
    "extract_quantities",
    "period_tokens",
]

#: The implicit constraint id for the tautology of a share: percentages OF THE SAME
#: pool cannot exceed 100. It is not a business rule, so it is not declared.
SHARE_OF_ONE_WHOLE = "implicit:share_of_one_whole"

#: A percentage that is stated as a share of a named pool. The pool noun is
#: captured because two shares are only comparable when they are shares of the
#: SAME thing — "60 % of the budget" and "70 % of the headcount" never add up.
_SHARE = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)?)\s*(?:%|percent\b|per\s?cent\b)"
    r"(?:\s+of\s+(?:the\s+|our\s+|this\s+|that\s+)?"
    r"(?P<pool>[A-Za-z0-9][\w&'\-]*(?:\s+[A-Za-z0-9][\w&'\-]*){0,2}))?",
    re.IGNORECASE)

#: "the whole budget" / "the entire pool" — an EXACT 100 % share, stated in words.
#: A business writes a full draw this way far more often than as "100 %", and the
#: reading is not a guess: "the whole X" is all of X. Anything vaguer ("most of the
#: budget", "a big chunk") is deliberately NOT matched, so the leg abstains.
_WHOLE = re.compile(
    r"\b(?:the\s+)?(?:whole|entire|full|100\s*%\s+of\s+the)\s+"
    r"(?P<pool>[A-Za-z0-9][\w&'\-]*(?:\s+[A-Za-z0-9][\w&'\-]*){0,2})",
    re.IGNORECASE)

#: Closed period vocabulary. Two claims carrying DIFFERENT periods never compete —
#: the Q1/Q2 defect class, which is the most likely way an arithmetic leg
#: manufactures a new false-positive family if it is not a test.
#: ⛔ MONTH NAMES ARE NOT HERE, and that is the fix for #14924 review F10: bare
#: `may` is a MODAL VERB far more often than a month, and `IGNORECASE` with no
#: context guard read "we may take 60 % of the budget" as a May claim, which
#: `_period_ok`'s one-sided-period branch then turned into an abstention — a recall
#: loss in the exact direction this leg exists to fix (the `94 held / 0 written`
#: failure). Months are read by :data:`_CONTEXTUAL_MONTH` instead, which requires
#: something only a date supplies: a year beside the name, or a date preposition
#: before it. `mar`/`sep`/`jan` had the same shape at lower frequency.
_PERIOD = re.compile(
    r"\b(q[1-4]|h[12]|fy\s?\d{2,4}|20\d\d|19\d\d)\b",
    re.IGNORECASE)

#: A month NAME, spelled out for the two context patterns below.
_MONTH_NAMES = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
                r"jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|"
                r"dec(?:ember)?")

#: A month counts as a PERIOD only with date context (#14924 review F10). Two
#: accepted shapes: a year beside the name ("May 2027", "May of 2027") and a date
#: preposition before it ("in May", "during May", "as of May"). "We may allocate
#: 60 %" matches neither, so the hedge cannot become a period mismatch.
_CONTEXTUAL_MONTH = re.compile(
    rf"\b({_MONTH_NAMES})\s+(?:of\s+)?(?:19|20)\d{{2}}\b"
    rf"|\b(?:in|during|throughout|by|for|of)\s+({_MONTH_NAMES})\b",
    re.IGNORECASE)

#: A count unit word → the canonical unit. Closed on purpose: a unit outside this
#: table is not parsed, so "12 widgets of the budget" abstains rather than guesses.
_COUNT_UNITS: dict[str, str] = {
    "seat": "seat", "seats": "seat",
    "hour": "hour", "hours": "hour",
    "fte": "fte", "person": "person", "people": "person",
    "day": "day", "days": "day",
    "slot": "slot", "slots": "slot",
}
_COUNT = re.compile(
    r"\b(?P<num>\d[\d,]*)\s*(?P<unit>" + "|".join(sorted(_COUNT_UNITS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE)

#: Words that carry no information about WHICH pool a share belongs to. Stripped
#: from the captured noun so "the 2027 budget" and "the budget" compare equal
#: while "the budget" and "the headcount" do not.
_POOL_FILLER = frozenset({
    "a", "an", "the", "our", "this", "that", "their", "its", "total", "whole",
    "entire", "same", "full", "of", "and",
})

#: Where a pool name ENDS. The capture takes up to three words so a pool called
#: "2027 budget" is not truncated at the digit, and these stopwords cut it before
#: a trailing clause ("... budget IN Q1", "... budget FOR the fund") can ride
#: along and make two mentions of ONE pool compare unequal.
_POOL_STOP = frozenset({
    "in", "at", "for", "from", "during", "over", "by", "with", "to", "and", "of",
    "per", "across", "this", "next", "last", "each", "every",
})


#: Number words a sentence actually uses for a capacity or a headcount. Kept small
#: and EXACT: a mis-parsed number is a wrong arithmetic result, which is worse than
#: an abstention, so anything outside this table is simply not a quantity here.
_ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
         "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
         "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_WORD_NUM = re.compile(
    r"\b(?:(?P<tens>" + "|".join(_TENS) + r")(?:[\s-](?P<unit>" + "|".join(_ONES) + r"))?"
    r"|(?P<alone>" + "|".join(_ONES) + r"))\b",
    re.IGNORECASE)


def _digitise(text: str) -> str:
    """Rewrite the number WORDS this module understands as digits, once.

    ⛔ This is not a general numeral parser and must not become one. A capacity
    statement written "twenty-five people" is as exact as "25 people"; a statement
    written "a couple of dozen" is not, and stays unparsed so the leg ABSTAINS
    instead of inventing a number. Exact in, exact out, silence otherwise.
    """
    def _repl(m: re.Match[str]) -> str:
        if m.group("alone"):
            return str(_ONES[m.group("alone").lower()])
        total = _TENS[m.group("tens").lower()]
        if m.group("unit"):
            total += _ONES[m.group("unit").lower()]
        return str(total)
    return _WORD_NUM.sub(_repl, text)


@dataclass(frozen=True)
class Quantity:
    """A typed quantity: an exact value, a unit, and the words it came from."""

    value: Fraction
    unit: str
    verbatim: str


@dataclass(frozen=True)
class ConstraintVerdict:
    """What the arithmetic leg decided, and everything a reader needs to check it.

    ``expression`` is COMPUTED here — it is the string a NAND names, and it is the
    reason a model is never asked for the sum.
    """

    kind: str
    constraint_id: str
    expression: str
    terms: tuple[Quantity, ...]
    bound: Fraction
    unit: str
    period: tuple[str, ...] = ()
    #: The pack's own one-line justification. #14978 review NEW-7: the shipped
    #: template tells a pack author this "rides the decision record when the rule
    #: fires", and it did not — `as_record()` had no such key, so the audit's
    #: class (d) reader lost the reason exactly where it is most useful.
    description: str = ""

    def as_record(self) -> dict:
        return {
            "kind": self.kind,
            "constraint": self.constraint_id,
            "expression": self.expression,
            "bound": str(self.bound),
            "unit": self.unit,
            "period": list(self.period),
            "terms": [{"value": str(q.value), "unit": q.unit, "verbatim": q.verbatim}
                      for q in self.terms],
            "description": self.description,
        }


#: A thousands-separated integer (optionally with a decimal tail): `1,234`,
#: `1,234,567`, `1,234.5`. A comma here is a GROUP separator, never a decimal point.
_THOUSANDS = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")

#: The one shape where a comma IS the decimal point: a bare run of digits with one or
#: two digits after it (`60,5`). Three digits after the comma is a GROUP (`1,234`), so
#: the two cannot be confused.
_DECIMAL_COMMA = re.compile(r"^\d+,\d{1,2}$")


def _num(raw: str) -> Fraction | None:
    r"""The exact number a token states, or ``None`` when it is ambiguous.

    ⛔ A THOUSANDS SEPARATOR IS NOT A DECIMAL POINT (#14978 review F2). The first cut
    replaced every ``,`` with ``.``, so ``"1,234 people"`` read as **1.234 people** —
    a silently wrong quantity that moved capacity verdicts in both directions
    (``"2,500 people"`` against a 1,000-seat licence read 2.5 and abstained where it
    should fire). The doctrine two paragraphs up is that a mis-parsed number is worse
    than an abstention, so the ambiguous shapes REFUSE rather than pick a reading:

    * both ``,`` and ``.`` present — the comma can only be a group separator;
    * ``\d{1,3}(,\d{3})+`` — a group separator;
    * ``\d+,\d{1,2}`` — a decimal comma (the European spelling);
    * any other comma (``1,23,4``, ``1,2345``) — ``None``, because both readings are
      defensible and this module does not guess.
    """
    text = raw.strip()
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif _THOUSANDS.match(text):
        text = text.replace(",", "")
    elif _DECIMAL_COMMA.match(text):
        text = text.replace(",", ".")
    elif "," in text:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None


def _fold_pool(raw: str | None) -> str | None:
    """The pool noun, folded to its informative words. ``None`` when unstated."""
    if not raw:
        return None
    words = [w for w in re.split(r"[^A-Za-z0-9&'\-]+", raw.lower()) if w]
    kept: list[str] = []
    for word in words:
        if word in _POOL_STOP:
            break
        if word in _POOL_FILLER or word.isdigit():
            continue
        kept.append(word)
    return " ".join(kept) or None


def extract_quantities(text: str) -> list[Quantity]:
    """Every quantity this module can type EXACTLY, in reading order.

    Money is deliberately absent: ``value_normalizer`` owns that contract and its
    refusals (``not_money_percent``, ``no_minor_unit``, ranges, bare symbols); a
    second money parser here would be a second semantics with its own bug class.
    A caller that needs money calls ``normalize_money`` and converts its
    ``amountMinor``/exponent into a :class:`Quantity` — one owner, no drift.
    """
    out: list[Quantity] = []
    if not isinstance(text, str) or not text.strip():
        return out
    text = _digitise(text)
    for m in _SHARE.finditer(text):
        val = _num(m.group("num"))
        if val is None:
            continue
        pool = _fold_pool(m.group("pool"))
        unit = f"pct:{pool}" if pool else "pct"
        out.append(Quantity(value=val, unit=unit, verbatim=m.group(0).strip()))
    for m in _WHOLE.finditer(text):
        pool = _fold_pool(m.group("pool"))
        if pool:
            out.append(Quantity(value=Fraction(100), unit=f"pct:{pool}",
                                verbatim=m.group(0).strip()))
    for m in _COUNT.finditer(text):
        val = _num(m.group("num"))
        if val is None:
            continue
        out.append(Quantity(value=val, unit=_COUNT_UNITS[m.group("unit").lower()],
                            verbatim=m.group(0).strip()))
    return out


def period_tokens(text: str) -> frozenset[str]:
    """The periods a statement names, folded. Two DIFFERENT sets never compete."""
    if not isinstance(text, str):
        return frozenset()
    tokens = {m.group(1).lower().replace(" ", "") for m in _PERIOD.finditer(text)}
    # A month is dated only by its context (#14924 review F10) — see _CONTEXTUAL_MONTH.
    # Normalised to its THREE-letter form, which is what `_FINE_PERIOD` names, so a
    # full spelling ("January") compares at the same granularity as the bare one.
    for match in _CONTEXTUAL_MONTH.finditer(text):
        name = next(g for g in match.groups() if g)
        tokens.add(name.lower()[:3])
    return frozenset(tokens)


#: The FINER period units. A shared year does not reconcile two different quarters:
#: "60 % in Q1" and "70 % in Q2" of 2027 intersect on the year and are still about
#: different periods. Comparing only the finest granularity each side names is what
#: makes that case abstain instead of adding.
_FINE_PERIOD = re.compile(r"^(q[1-4]|h[12]|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$")


def _period_ok(a: str, b: str, *, aware: bool) -> tuple[bool, tuple[str, ...]]:
    """Whether two statements can be talking about the SAME period.

    * neither side names a period → yes (an unscoped statement is about the thing
      as such);
    * exactly one side names a period → NO. We do not know that the unscoped claim
      is about that period, and reading it as if it were is how a share gets added
      to a share it was never measured against;
    * both name one, at the same granularity, and they do not intersect → NO (the
      Q1/Q2 case, which must never add);
    * both name one and intersect at the finest granularity present → yes.
    """
    pa, pb = period_tokens(a), period_tokens(b)
    if not aware:
        return True, tuple(sorted(pa | pb))
    if not pa and not pb:
        return True, ()
    if bool(pa) != bool(pb):
        return False, tuple(sorted(pa | pb))
    fine_a = {t for t in pa if _FINE_PERIOD.match(t)}
    fine_b = {t for t in pb if _FINE_PERIOD.match(t)}
    if fine_a and fine_b:
        if not (fine_a & fine_b):
            return False, tuple(sorted(pa | pb))
        return True, tuple(sorted(fine_a & fine_b))
    if not (pa & pb):
        return False, tuple(sorted(pa | pb))
    return True, tuple(sorted(pa & pb))


def check_pair(a: str, b: str, *,
               constraints: Sequence[Any] | None = None,
               kinds: Iterable[str] | None = None,
               subjects: Iterable[str] | None = None) -> ConstraintVerdict | None:
    """``ConstraintVerdict`` when the numbers make ``a`` and ``b`` impossible together.

    ``None`` means this leg cannot decide — and that is a RESULT, not a failure:
    the caller escalates or abstains, and never reads ``None`` as "compatible".

    Two sources are checked, in this order:

    1. **the implicit share rule** — two percentages of the SAME pool, in the same
       period, summing past 100. This needs no declaration because a percentage of
       one whole is arithmetic, not a business rule.
    2. **declared ``sumBound`` / ``capacity`` constraints** — every quantity in the
       constraint's unit, bound to the constraint's kind, summing past its bound. The
       declaration supplies which things pool and what the bound is; the arithmetic
       is here.

    ``kinds`` restricts the answer to verdict kinds the caller cares about. #14924
    review F9: it used to be accepted and never read, so a caller filtering by kind
    silently got every kind — the shape that reads as a working filter and is not
    one. A filtered-out verdict does not end the search: the next source is tried,
    and ``None`` still means "this leg cannot decide".

    ``subjects`` is the pair's shared subject set (the entity names the caller
    resolved). A DECLARED constraint is applied only when its ``on`` names one of
    them — the declaration supplies the subject set, which is the whole point of
    declaring rather than inferring (#14978 review NEW-2). ``None`` means "the caller
    named these constraints deliberately" and applies them as given.
    """
    if not isinstance(a, str) or not isinstance(b, str):
        return None
    # ⛔ A SENTENCE IS NOT INCOMPATIBLE WITH ITSELF (#14978 review F4). Duplicate
    # ingestion is exactly when two rows carry ONE sentence, and the arithmetic leg
    # happily read it as two shares and returned `60% + 60% = 120% of one budget` —
    # a node NAND-ed with itself, which `ranking.py` records as pathological. The
    # gate is here, at the authority, so every caller inherits it; the candidate
    # source skips the pair too, so it does not even reach triage.
    if a == b:
        return None
    allowed = None if kinds is None else frozenset(str(k) for k in kinds)
    qa, qb = extract_quantities(a), extract_quantities(b)
    if not qa and not qb:
        return None
    # ⛔ One side is enough for a DECLARED capacity: "the licence" states no number,
    # the pack declares the ceiling, and "25 people need access" states the demand.
    # The implicit share rule below is the one that needs both sides — a share of one
    # whole needs two shares to add.

    # ── 1. the implicit share rule ─────────────────────────────────────────
    shares_a = [q for q in qa if q.unit.startswith("pct")] if qb else []
    shares_b = [q for q in qb if q.unit.startswith("pct")] if qa else []
    for sa in shares_a:
        for sb in shares_b:
            pool_a = sa.unit.split(":", 1)[1] if ":" in sa.unit else ""
            pool_b = sb.unit.split(":", 1)[1] if ":" in sb.unit else ""
            # ⛔ An UNSTATED pool on both sides is not evidence of the same pool.
            # Two bare percentages can be shares of different wholes, so this leg
            # abstains rather than assume — the assumption is exactly the
            # "60 % in Q1 / 70 % of headcount" false family.
            if not pool_a or pool_a != pool_b:
                continue
            ok, period = _period_ok(a, b, aware=True)
            if not ok:
                continue
            total = sa.value + sb.value
            if total > 100:
                # #14924 review F2: ONE vocabulary for one concept. This rule is a
                # sum bound of 100 over one pool, so it mints `sumBound` — the kind
                # `declared_constraints.CONSTRAINT_KINDS` declares and the declared
                # leg returns. It used to mint the invented `sum_le`, a second
                # spelling nothing declared and `check_pair(kinds=…)` could not match.
                verdict = ConstraintVerdict(
                    kind="sumBound",
                    constraint_id=SHARE_OF_ONE_WHOLE,
                    expression=(f"{_fmt(sa.value)}% + {_fmt(sb.value)}% = "
                                f"{_fmt(total)}% of one {pool_a} — more than there is"),
                    terms=(sa, sb), bound=Fraction(100), unit="pct", period=period)
                if allowed is None or verdict.kind in allowed:
                    return verdict

    # ── 2. declared constraints ────────────────────────────────────────────
    for spec in constraints or ():
        decider = _declared_verdict(spec, a, b, qa, qb, subjects=subjects)
        if decider is None:
            continue
        if allowed is not None and decider.kind not in allowed:
            continue
        return decider
    return None


def _sum_term(quantities: Sequence[Quantity], unit: str, *,
              require_pool: bool = True) -> Quantity | None:
    """The ONE quantity a side contributes to a ``sumBound`` in ``unit``.

    ⛔ AMBIGUITY ABSTAINS (#14978 review F1). Two quantities of the same unit on one
    side ("60% of the budget and 70% of the budget") could be one claim's two terms
    or two different claims, and the module cannot tell.

    ⛔ AND A BARE PERCENTAGE NAMES NO POOL, so on its own it is not evidence about
    any particular whole — the rule the implicit leg applies. ``require_pool=False``
    is the one case where the pool requirement is already met by something better
    than wording: a declaration whose ``on`` NAMES THE PAIR's own kind supplies the
    shared thing arithmetically, so two bare percentages of that declared kind are
    shares of one whole BY THE PACK'S OWN STATEMENT. Without such a declaration
    there is nothing to pool against, and the leg abstains.
    """
    found = [q for q in quantities if q.unit.split(":", 1)[0] == unit]
    if len(found) != 1:
        return None
    quantity = found[0]
    if unit == "pct" and require_pool and ":" not in quantity.unit:
        return None
    return quantity


def _kind_tokens(name: str) -> list[str]:
    """A kind or entity name as comparable words, camelCase split out.

    Manifest kinds are camelCase by convention (`on: myapp:allocationTarget`, the
    shipped template's own worked example) while a graph entity is usually spelled
    with spaces (`"allocation target"`). Folding both to lowercase tokens makes the
    comparison reachable from either spelling — #14978 review round 3, NEW-2b, where
    `_fold_pool("allocationTarget")` collapsed to the single token
    `allocationtarget` and could never equal a spaced name, so the documented example
    could not fire.
    """
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name or ""))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _on_matches(on: str, subjects: Iterable[str] | None) -> bool:
    """Whether a declaration's `on` (the KIND it ranges over) names a shared subject.

    ⛔ #14978 review NEW-2 — THE FABRICATED-CONTRADICTION FIX. `_declared_verdict`
    used to read `unit`, `bound`, `comparator` and `scope` and NEVER `spec.on`, so a
    rule declaring `on: myapp:allocationTarget, unit: pct` fired on *"we spend 30 %
    on marketing"* + *"growth was 71 % last year"* — two statements about nothing the
    pack declared — and `writes_nand` let it land as a NAND. That is the exact class
    this module exists to remove, re-created by the seam that fixes it: without the
    declaration the same pair is `held`.

    The declaration supplies the SUBJECT SET, as :mod:`tortoise.declared_constraints`
    says it does. Matching is by WORD (`_kind_tokens`), so `"allocationTarget"`
    matches `"allocation target"` and `"allocationTarget"`.

    ``subjects=None`` keeps the caller's explicit choice — the eval names the
    constraint per case, so it is not second-guessed here.
    """
    if subjects is None:
        return True
    wanted = _kind_tokens(str(on or "").rsplit(":", 1)[-1])
    if not wanted:
        return False
    # ⛔ BOTH SPELLINGS, because the subject arrives already case-folded by
    # `connection_dispatch._fold`, which lowercases WITHOUT splitting camelCase —
    # so a kind `allocationTarget` reaches us as `allocationtarget` and the word
    # comparison alone cannot see it (#14978 review round 3, finding 2). The
    # collapsed form is compared as one token; the spaced form token by token.
    collapsed = "".join(wanted)
    for subject in subjects:
        have = _kind_tokens(str(subject))
        if have and (all(token in have for token in wanted) or collapsed in have):
            return True
    return False


def _declared_verdict(spec: Any, a: str, b: str,
                      qa: Sequence[Quantity], qb: Sequence[Quantity],
                      subjects: Iterable[str] | None = None,
                      ) -> ConstraintVerdict | None:
    """One declared constraint, applied to one pair. ``None`` = it does not decide.

    Each kind does exactly one thing, and the kinds are closed in
    :mod:`tortoise.declared_constraints` — this function is the OTHER half of that
    contract: `sumBound` and `capacity` are computed here; the two CARDINALITY kinds
    (`exclusive`, `singleOwner`) are answered by
    :func:`tortoise.declared_constraints.slot_cardinality` and deliberately return
    `None` from here, so a declared cardinality is not a fabricated value
    contradiction. Nothing here reads a manifest.
    """
    kind = str(getattr(spec, "kind", ""))
    scope = tuple(getattr(spec, "scope", ()) or ())
    comparator = str(getattr(spec, "comparator", "<=") or "<=")
    # The declared SUBJECT SET gates every kind (#14978 review NEW-2). Before this,
    # a rule applied to any pair carrying its unit, whatever the pair was about.
    # ⛔ `subjects is None` means the caller supplied NO identity evidence, and
    # `_on_matches` answers True to that by contract — so the two are kept apart
    # here: a MATCHED declaration supplies the pair's shared thing, while an absent
    # one supplies nothing and the arithmetic has to find its own pool (#14978
    # review F1 vs NEW-2, the reconciliation).
    declared_subject = (subjects is not None
                        and _on_matches(str(getattr(spec, "on", "")), subjects))
    if not _on_matches(str(getattr(spec, "on", "")), subjects):
        return None

    if kind == "sumBound":
        unit = getattr(spec, "unit", None)
        bound = getattr(spec, "bound", None)
        if not unit or bound is None:
            return None
        if "period" in scope and not _period_ok(a, b, aware=True)[0]:
            return None
        # ⛔ POOL DISCIPLINE, mirrored from the implicit share leg (#14978 review F1).
        # The first cut matched quantities with `q.unit == unit`, and a percentage
        # carries `pct:<pool>` when a pool is stated — so the DECLARED leg could only
        # ever see UNSTATED-pool percentages, exactly the ones the implicit leg
        # refuses because two bare percentages are not evidence of one whole. Measured
        # at `f4f76e7372`: *"Revenue grew 60%"* beside *"Costs fell 50%"* minted
        # `sumBound 60 + 50 = 110 pct`, a fabricated conflict reachable from the
        # product write path, while two shares of one stated pool never reached the
        # declared rule at all.
        # ⛔ `currency` is NOT a scope any more (#14978 review NEW-4/F3): the branch
        # that used to live here was dead — it tested `unit in units_a and unit in
        # units_b and not (units_a & units_b)`, whose first two conjuncts make the
        # third impossible — and `extract_quantities` never produces a money quantity
        # in the first place (value_model owns money), so the token had no domain.
        # `declared_constraints.validate_constraint_rows` refuses it at load now.
        left = _sum_term(qa, unit, require_pool=not declared_subject)
        right = _sum_term(qb, unit, require_pool=not declared_subject)
        if left is None or right is None:
            return None
        if left.unit != right.unit:
            # two different pools, or a pool on one side only: never one whole
            return None
        total = left.value + right.value
        ceiling = Fraction(str(bound))
        over = total > ceiling if comparator == "<=" else total >= ceiling
        if not over:
            return None
        op = "<=" if comparator == "<=" else "<"
        return ConstraintVerdict(
            kind="sumBound", constraint_id=str(getattr(spec, "id", "")),
            expression=(f"{_fmt(left.value)} + {_fmt(right.value)} = "
                        f"{_fmt(total)} {unit}, and the bound is {op} "
                        f"{_fmt(ceiling)} {unit}"),
            terms=(left, right), bound=ceiling, unit=unit,
            period=_period_ok(a, b, aware=True)[1],
            description=str(getattr(spec, "description", "") or ""))

    if kind == "capacity":
        unit = getattr(spec, "unit", None)
        if not unit:
            return None
        # ⛔ The PERIOD scope applies to every kind, not only `sumBound` (#14978
        # review NEW-3). It was guarded in the sumBound branch alone while
        # `validate_constraint_rows` accepts `scope` on any kind — so a pack
        # declaring "these are comparable only in the same period" on a capacity got
        # Q1 compared against Q2 and a NAND written across them.
        if "period" in scope and not _period_ok(a, b, aware=True)[0]:
            return None
        mapped = dict(getattr(spec, "capacity_by_unit", {}) or {})
        # ⛔ KEY is the CAPACITY's unit, VALUE is the demand unit that counts against
        # it — the direction every other place in this tree declares (`packs/_template/
        # manifest.yaml`'s `capacityByUnit: {seat: person}`, this package's own module
        # docstring, and `declared_constraints.validate_constraint_rows`'s error text
        # "must be a mapping of capacity unit → demand unit"). #14924 review F4: this
        # comprehension used to read VALUE == unit, so the documented shape added
        # nothing, `demand_units` stayed `{unit}`, and a pack author who followed the
        # template shipped a rule that validated, loaded and NEVER FIRED — the exact
        # failure `declared_constraints`'s docstring forbids. Pinned by
        # tests/test_14924_nand_constraint.py::test_the_documented_capacity_direction_fires.
        demand_units = {unit} | {str(v) for k, v in mapped.items() if str(k) == unit}
        cap_a = [q for q in qa if q.unit == unit]
        cap_b = [q for q in qb if q.unit == unit]
        dem_a = [q for q in qa if q.unit in demand_units]
        dem_b = [q for q in qb if q.unit in demand_units]
        # One side states the capacity, the other the demand. A pair where BOTH state
        # a capacity is not a capacity question — that is an ordinary value conflict.
        if cap_a and not cap_b:
            cap_q, dem_q = cap_a[0], (dem_b[0] if dem_b else None)
        elif cap_b and not cap_a:
            cap_q, dem_q = cap_b[0], (dem_a[0] if dem_a else None)
        elif not cap_a and not cap_b and (dem_a or dem_b):
            # Neither side states the capacity: the DECLARATION supplies the ceiling,
            # which is exactly why the bound belongs to the pack and not to the text.
            if getattr(spec, "bound", None) is None:
                return None
            cap_q = Quantity(value=Fraction(str(spec.bound)), unit=unit,
                             verbatim=f"declared bound {_fmt(Fraction(str(spec.bound)))} {unit}")
            dem_q = max(dem_a + dem_b, key=lambda q: q.value)
        else:
            return None
        if dem_q is None:
            return None
        cap, dem = cap_q, dem_q
        over = dem.value > cap.value if comparator == "<=" else dem.value >= cap.value
        if not over:
            return None
        op = ">" if comparator == "<=" else ">="
        return ConstraintVerdict(
            kind="capacity", constraint_id=str(getattr(spec, "id", "")),
            expression=(f"{_fmt(dem.value)} {dem.unit} of demand against a capacity of "
                        f"{_fmt(cap.value)} {cap.unit} — {_fmt(dem.value)} {op} "
                        f"{_fmt(cap.value)}"),
            terms=(cap_q, dem_q), bound=cap.value, unit=unit,
            period=_period_ok(a, b, aware=True)[1],
            description=str(getattr(spec, "description", "") or ""))
    return None


def _fmt(value: Fraction) -> str:
    """Exact, human-checkable: ``130`` not ``130.0``, ``12.5`` not ``25/2``."""
    if value.denominator == 1:
        return str(value.numerator)
    return f"{float(value):g}"
