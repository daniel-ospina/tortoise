"""#14198 — the lean 2-stage hybrid contradiction & supersession seam.

What this file pins is the PRODUCT, at the grain the mechanism is defined in:

* the two deterministic guards (exact ordered identity, the arithmetic leg) and what
  they may PRE-EMPT;
* the unified four-way question, and the provenance invariant enforced in code;
* the 2-stage judge's cost and safety direction — Stage 2 only where a write would be
  minted, and a failed confirmation never falling back to the proposed write.

⛔ It deliberately does NOT pin the retired ``#15646`` attribution parser or the
``#15645`` clause-scoped continuity reader. Those were replaced because the audit on
``#14911`` measured them losing 27 of 30 legitimate real-captured contradictions: a
rule set enumerating English answers before the model is asked, and every spelling it
misses is a silent MISS. A test for those helpers would test the thing that was
removed.
"""
from __future__ import annotations

import time
import unicodedata
from typing import Any, ClassVar

import pytest

from tortoise import llm_choice
from tortoise.connection_dispatch import (
    NLI_CONSTRAINT,
    NLI_CONTRADICTION,
    NLI_ENTAILMENT,
    NLI_NEUTRAL,
    NLI_SUPERSEDE,
    TRIAGE_LABELS,
    _is_dash,
    _is_prose_punct,
    _ordered_identity,
    _provenance_line,
    _same_source,
    dispatch_connections,
    question_scope,
    stated_opposition,
    triage_pairs,
)

# ── the seam's model, scripted ─────────────────────────────────────────────


class FakeModel:
    """The one shape ``llm_choice`` asks of a chat model: ``complete`` + last_* stats."""

    model = "fake-flash"
    last_cost_usd = None
    last_prompt_tokens = 11
    last_completion_tokens = 2
    last_route = "fake"

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        self.calls.append({"system": system, "user": user, "max_tokens": max_tokens})
        return self.replies.pop(0) if self.replies else ""


def stub_label(label: str, *, calls: list | None = None):
    """An ``escalate`` rung answering ONE label, recording what it was asked."""

    def escalate(item_id: str, text: str, offered):
        if calls is not None:
            calls.append({"item_id": item_id, "text": text, "offered": list(offered)})
        return label if label in offered else None

    return escalate


def batch(a: str, b: str, *, source_a: str | None = None,
          source_b: str | None = None, entity: str = "billing policy") -> dict:
    """Two assertions about ONE shared entity — the capture shape the seam reads."""
    def point(content: str, source: str | None) -> dict:
        row = {"content": content, "about_entities": [entity]}
        if source is not None:
            row["source_ref"] = source
        return row

    return {
        "points": [point(a, source_a), point(b, source_b)],
        "events": [], "entities": [{"name": entity, "kind": ""}],
        "operators": [], "relations": [],
    }


# ── Guard 1: exact ORDERED identity ────────────────────────────────────────


class TestTheIdentityGuardIsOrdered:
    def test_the_same_statement_folded_is_an_entailment_and_costs_no_call(self) -> None:
        out = dispatch_connections(
            batch("The battery is replaceable.", "the battery is replaceable"),
            escalate=stub_label(NLI_CONTRADICTION, calls=[]))
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_ENTAILMENT, verdict
        assert verdict["rung"] == "identity"
        assert out["operators"] == [], "an identical statement minted an operator"

    def test_every_DASH_PUNCTUATION_glyph_is_a_SIGN(self) -> None:
        """⛔ The guard must grade the WHOLE `Pd` category as SIGN, and this is the pin that
        keeps it there — derived at TEST time, so it extends itself when Unicode adds a
        member and reds when one is dropped.

        A seven-glyph literal outlived NINE review rounds: `－` (U+FF0D, fullwidth
        hyphen-minus) and `﹣` (U+FE63, small hyphen-minus) were missing while their
        siblings `％`/`﹪`/`＋`/`﹢` were added one round at a time, so `－5` folded onto `5`
        — a SIGN erased into a silent claim of EQUALITY. A glyph nobody tests cannot fail.
        `extractor_v2` was taught the identical lesson in `#10513` review cycle 16, one
        module over.

        ⛔ PINNED AT THE OUTCOME (`<glyph>5` is not `5`), never at the constant, so a
        different derivation keeps it green. Verified non-vacuous: dropping U+FF0D and
        U+FE63 from the dash family reds this row while the rest of the suite stays green
        (measured — before this row existed, that mutation left all 119 tests passing).
        """
        dashes = [chr(cp) for cp in range(0x110000)
                  if unicodedata.category(chr(cp)) == "Pd"]
        assert len(dashes) >= 20, len(dashes)
        bare = _ordered_identity("the delta is 5 units")
        folded = [glyph for glyph in dashes
                  if _ordered_identity(f"the delta is {glyph}5 units") == bare]
        assert not folded, [
            f"U+{ord(glyph):04X} folded onto the bare value — a sign erased"
            for glyph in folded]
        assert all(_is_dash(glyph) for glyph in dashes), (
            "the dash predicate lost a `Pd` member")

    def test_a_double_spaced_sign_is_the_SAME_value_as_a_tight_one(self) -> None:
        """⛔ THE OTHER DIRECTION, and the half that no row pinned.

        The intra-token whitespace strip is what makes ``-  5`` and ``-5`` the same value
        spelled differently. Reverting it leaves every "apart" row above GREEN — an
        over-split does not make two different statements collide, it makes two IDENTICAL
        ones differ — and the cost lands where this seam's economics live: a restatement
        stops being free and is paid for with a model call plus a confirm. Measured: with
        the strip removed the whole selected suite stayed green (624 passed).

        Pinned at the OUTCOME (the same statement folds to `identity`), not at the
        mechanism, so a different way of normalising the token keeps it green.
        """
        out = dispatch_connections(
            batch("The delta is -  5 units.", "The delta is -5 units."),
            escalate=stub_label(NLI_CONTRADICTION, calls=[]))
        verdict = out["nand"][0]
        assert verdict["rung"] == "identity", verdict
        assert out["operators"] == [], (
            "the same statement, spelled with a double-spaced sign, minted an operator")

    def test_a_DANGLING_dash_after_the_value_is_punctuation_not_a_sign(self) -> None:
        """⛔ THE GUARD ON THE NARROW FIX, and the reason the trailing-minus row is written as
        ATTACHED-only. ``1,200-`` is the accounting negative and its ``-`` is a sign; ``5 —``
        is a value followed by punctuation, and it must keep folding onto ``5``. A fix that
        accepted any trailing dash would turn every sentence-final em dash into a different
        quantity — trading a silent agreement for a silent disagreement on ordinary prose
        (#15808 gate review). Measured on the head before the fix: this pair was equal, and
        a spacing-blind fix makes it differ.
        """
        out = dispatch_connections(
            batch("The value is 5 \u2014", "The value is 5"),
            escalate=stub_label(NLI_CONTRADICTION, calls=[]))
        verdict = out["nand"][0]
        assert verdict["rung"] == "identity", verdict
        assert out["operators"] == [], (
            "a sentence-final dash made the same value a different quantity")

    @pytest.mark.parametrize(
        "a, b",
        [
            # The DECIMAL shape: the separator fold alone already keeps these apart, so it
            # is the row that survives a tidy-up — kept because it is the reported defect.
            ("Fund A takes 60.5% of the 2027 budget.",
             "Fund A takes 605% of the 2027 budget."),
            ("It costs 1.5 units.", "It costs 15 units."),
            # ⛔ THE ROW THAT NEEDS THE NUMBER STASH: a leading sign folded to the same
            # separator as a space puts `-5` straight back onto `5`. Measured: with the
            # stash removed and punctuation folded to a separator, the product path answers
            # `verdict="entailment", band="identity"` for this pair with 0 operators — the
            # exact defect this guard exists to stop, and the whole suite stayed green.
            ("The delta is -5 units.", "The delta is 5 units."),
            ("the range was 10-20 today", "the range was 1020 today"),
            # ⛔ THE SPELLING REAL TEXT USES: `\u2212` is what PDF/OCR extraction and many
            # model outputs emit for a negation, and an en/em dash is a sign in copy too. Left
            # to the punctuation fold these became the same separator as a space, so the pair
            # again folded to one statement and Guard 1 answered `entailment` over it.
            ("The delta is \u22125 units.", "The delta is 5 units."),
            ("The delta is \u20145 units.", "The delta is 5 units."),
            ("The delta is - 5 units.", "The delta is 5 units."),
            # ⛔ THE SHAPE THAT ACTUALLY DISCRIMINATES FOR THE DASH FAMILY, and the one the
            # rows above do NOT: when a minus glyph sits ATTACHED TO PRECEDING PUNCTUATION
            # the `-` is bridged through the opening bracket rather than reached across a
            # space, so losing the dash family really does restore
            # `verdict="entailment", band="identity"` (measured: `($\u22125)` vs `($5)`).
            # Without this row a tidy-up that drops the `Pd` derivation keeps the whole
            # suite green over the guard's one SILENT wrong answer.
            ("The delta is ($\u22125).", "The delta is ($5)."),
            # Two spaces is what a justified PDF or an OCR pass emits, and a fold that read
            # only one of them lost the sign — so the pair read as agreement again.
            ("The delta is -  5 units.", "The delta is 5 units."),
            # The integer part is OPTIONAL before the point: `.5` rendered as `5` made these
            # the same statement, and `.5` is a spelling this repo's own corpus uses
            # (`constraint_incompatibility.extract_quantities` documents it).
            ("5 units is the delta", ".5 units is the delta"),
            ("(.5 units)", "(5 units)"),
            ("Delta (\u2212.5) here", "Delta (5) here"),
            # A unit marker is part of the value: `5%` is not `5`, `$5` is not `5` — in
            # EVERY position, not only the attached prefix. `$ 5` and `5 €` are the
            # spellings European and OCR text emits most; while only the attached form was
            # handled they folded onto the bare value, so Guard 1 answered `entailment`
            # over a statement carrying a unit and the rung was never asked.
            ("growth was 5%", "growth was 5"),
            ("cost was $5", "cost was 5"),
            ("cost was $ 5", "cost was 5"),
            ("the fee is 5 \u20ac", "the fee is 5"),
            ("the fee is 5$", "the fee is 5"),
            ("the fee is \u00a3 5", "the fee is 5"),
            # A quantity MODIFIER is part of the value: "about five" and "give or take five"
            # are not "exactly five", and folding the glyph away made them the same claim.
            ("growth was ~5%", "growth was 5%"),
            ("the reading is \u00b15", "the reading is 5"),
            ("it is <5 units", "it is 5 units"),
            # The rest of the MODIFIER FAMILY, and the POSTFIX position: a bound or a
            # "more than" read as an equality is the same silent-agreement harm, and `5+`
            # years is everyday business copy.
            ("the team has 5+ years of runway", "the team has 5 years of runway"),
            ("the plan covers 60%+ of the budget", "the plan covers 60% of the budget"),
            ("the latency is <=5ms", "the latency is 5ms"),
            ("the budget is >=60% of plan", "the budget is 60% of plan"),
            ("the p value is !=0.05", "the p value is 0.05"),
            # The Unicode siblings of the same glyph — what a PDF or a model emits.
            ("the budget is \u223c60%", "the budget is 60%"),
            ("the budget is \u2a7d60%", "the budget is 60%"),
            ("the budget is \uff1c60%", "the budget is 60%"),
            # ⛔ THE UNIT GLYPHS ARE A FAMILY TOO, and only ``%`` / ``$£¥€`` were declared:
            # every other percent and currency spelling fell to the punctuation fold and
            # became the bare value, so Guard 1 answered `entailment` over a 100×/1000×
            # difference with the rung never asked (#15808 gate review, measured on the
            # pre-fix head: all nine pairs below returned `band="identity"`, 0 operators).
            # The fullwidth/Arabic copies are what PDF/OCR and CJK model output emit; the
            # per-mille signs are ordinary business data; the currencies are the ones a
            # non-USD corpus carries. A glyph we do NOT list errs the other way — the two
            # claims stay distinct and the rung is asked, which is the safe direction.
            ("growth was 5\uff05", "growth was 5"),
            ("growth was 5\ufe6a", "growth was 5"),
            ("growth was 5\u066a", "growth was 5"),
            ("growth was 5\u2030", "growth was 5"),
            ("growth was 5\u2031", "growth was 5"),
            ("cost was \u20b95", "cost was 5"),
            ("cost was \u20a95", "cost was 5"),
            ("cost was \u20bd5", "cost was 5"),
            ("cost was \u20bf5", "cost was 5"),
            # ⛔ THE SECOND ENUMERATION FAILED THE SAME WAY AS THE FIRST, so the currency
            # class is now DERIVED from Unicode (`unicodedata.category == "Sc"`, 63 code
            # points) instead of listed: the nine-glyph list covered 9 of 63, and all 54
            # unlisted ones still folded to the bare value. These rows are the ones the
            # nine-glyph cut missed — the fullwidth/`small` CJK forms (the siblings of the
            # `％`/`﹪` that WERE added) and the everyday non-USD money glyphs. They are not
            # decoration: each was measured folding to `5` on the previous head.
            ("the fee is 5\uff04", "the fee is 5"),
            ("the fee is 5\ufe69", "the fee is 5"),
            ("the fee is 5\u20aa", "the fee is 5"),
            ("the fee is 5\u0e3f", "the fee is 5"),
            ("the fee is 5\u00a2", "the fee is 5"),
            # The ARABIC-INDIC magnitude signs, which are `Po` like `%` — no general
            # category exists for the percent family, so that one stays enumerated and
            # the residue is stated in the source rather than implied away.
            ("growth was 5\u0609", "growth was 5"),
            ("growth was 5\u060a", "growth was 5"),
            # The POSTFIX "more than" glyph is the same family and was ASCII-only: the
            # fullwidth/small plus are the CJK/OCR spellings of the sibling `<`/`>` that
            # WERE declared, so `5＋` recorded a bound as an exact value.
            ("the quota is 5\uff0b", "the quota is 5"),
            ("the quota is 5\ufe62", "the quota is 5"),
            # The fullwidth tilde is the CJK/OCR spelling of the SAME `~` modifier (both are
            # `Sm`), and it folded onto the bare value while the ASCII one was declared.
            ("the quota is \uff5e5", "the quota is 5"),
            # The sign may FOLLOW the unit: `$-5` is how European and OCR text place it, and
            # with the sign slot only before the unit the match backtracked off the `$` and
            # folded a money statement onto a dimensionless number.
            ("the change is \u0024-5", "the change is -5"),
            ("the change is \u0024+5", "the change is +5"),
            # A trailing ATTACHED minus is the accounting negative, and folding it away made
            # two statements differing in SIGN the same statement.
            ("the variance was 1,200-", "the variance was 1,200"),
        ],
        ids=["decimal-pct", "decimal", "negative-sign", "hyphen-range",
             "unicode-minus", "em-dash-minus", "spaced-sign", "unicode-minus-attached",
             "double-spaced-sign", "fraction-only", "fraction-paren",
             "fraction-signed", "percent-unit", "currency-unit",
             "currency-spaced-prefix", "currency-postfix-euro",
             "currency-postfix-dollar", "currency-spaced-pound",
             "tilde-modifier", "plus-minus-modifier", "less-than-modifier",
             "postfix-plus", "postfix-pct-plus", "digraph-le", "digraph-ge",
             "digraph-ne", "unicode-tilde-sibling", "unicode-le-sibling",
             "fullwidth-lt", "percent-fullwidth", "percent-smallexclam",
             "percent-arabic", "permille", "per-ten-thousand",
             "currency-rupee", "currency-won", "currency-ruble", "currency-bitcoin",
             "currency-fullwidth-dollar", "currency-small-dollar", "currency-shekel",
             "currency-baht", "currency-cent", "percent-arabic-permille",
             "percent-arabic-per-ten-thousand", "postfix-fullwidth-plus",
             "postfix-small-plus", "fullwidth-tilde-modifier",
             "sign-after-currency-minus",
             "sign-after-currency-plus", "trailing-attached-minus"],
    )
    def test_two_DIFFERENT_NUMBERS_are_not_the_same_statement(
            self, a: str, b: str) -> None:
        """⛔ Guard 1 must never out-rank Guard 2 on a pair the numbers decide.

        Deleting punctuation instead of folding it to a SEPARATOR merged the characters
        around it, so ``60.5%`` and ``605%`` (and ``1.5``/``15``, ``-5``/``5``) folded to ONE
        string. Because this guard runs BEFORE the arithmetic leg, the pair was recorded
        ``entailment`` — a positive claim of agreement — over what the pair actually states.
        A decimal, a percentage or a sign is ordinary product data, and this is the one
        guard whose wrong answer is silent.
        """
        out = dispatch_connections(batch(a, b),
                                   escalate=stub_label(NLI_ENTAILMENT, calls=[]))
        verdict = out["nand"][0]
        assert verdict["rung"] != "identity", (
            "two different numbers folded to the same statement, so the identity guard "
            f"answered over the arithmetic leg: {verdict}")

    def test_every_CONTENT_SYMBOL_glyph_keeps_its_statement_apart(self) -> None:
        """⛔ Guard 1 folds PUNCTUATION and nothing else: a meaning-bearing SYMBOL is content.

        The fold turns every non-prose glyph into a SEPARATOR, so `✓`/`✗`, `✅`/`❌`,
        `↑`/`↓` and `★★★`/`★` folded to NOTHING and the pair was answered `entailment` on
        the `identity` rung with ZERO model calls — this guard's one silent answer, over the
        check/cross/direction family product text uses constantly.

        ⛔ DERIVED at TEST time from the general categories, so the row extends itself when
        Unicode adds a symbol and reds when the guard's family loses one — the same discipline
        `test_every_DASH_PUNCTUATION_glyph_is_a_SIGN` applies to `Pd`. The dash family is
        excluded BY THE SAME DERIVATION the guard uses (`_is_dash`), because a sign is graded
        by its own rows.

        ⛔ ONE READ, BOTH AXES (`#15866`). This sweep covers the whole `S*` family, and the
        sibling sweep below covers every `Po` glyph that is NOT prose punctuation — together
        they are the closed denylist's other half. Before the fold was unified, the symbol axis
        was a SECOND read (`_content_symbols`) that was blind to anything the numeric stash had
        absorbed, so `✓ task A` == `task A ✓`. Both directions are asserted because either one
        alone is passable by the wrong fix: a guard that over-splits breaks nothing here, and a
        guard that under-splits breaks nothing either unless the same-glyph arm is present.
        """
        symbols = [chr(cp) for cp in range(0x110000)
                   if unicodedata.category(chr(cp))[0] == "S"
                   and not _is_dash(chr(cp))]
        assert len(symbols) > 2000, len(symbols)
        base = "the deploy status is"
        same = [glyph for glyph in symbols
                if _ordered_identity(f"{base} {glyph}") == _ordered_identity(base)]
        assert not same, [
            f"U+{ord(glyph):04X} ({unicodedata.category(glyph)}) folded onto the bare "
            "statement — a meaning-bearing symbol erased into a silent claim of agreement"
            for glyph in same]
        # The OTHER direction: the SAME glyph, said twice with different case and spacing, is
        # still two times the same statement — the guard must not start charging a model call
        # for a restatement.
        for glyph in ("✓", "✗", "↑", "★", "€"):
            assert (_ordered_identity(f"{base} {glyph}")
                    == _ordered_identity(f"the  Deploy Status is {glyph} "))
        # …and the wiring, end to end: the guard must actually keep the symbol.
        for a, b in (("✓", "✗"), ("✅", "❌"), ("↑", "↓")):
            verdict = dispatch_connections(
                batch(f"The build is {a}.", f"The build is {b}."),
                escalate=stub_label(NLI_ENTAILMENT, calls=[]))["nand"][0]
            assert verdict["rung"] != "identity", (
                f"{a}/{b} was answered on the identity rung — the symbol axis is still folded "
                f"into silent agreement: {verdict}")

    def test_every_NON_PROSE_Po_glyph_is_CONTENT(self) -> None:
        """⛔ The closed denylist's other half, DERIVED so it cannot go stale.

        `Po` is the largest punctuation category and it is NOT co-extensive with
        punctuation-for-this-guard: it holds `%`, `‰`, `°`, `§`, `†`, `‽` and the Arabic
        magnitude signs — glyphs that carry meaning — alongside `,`/`;`/`?`. The fold
        therefore separates only the `Po` glyphs NAMED in `_PROSE_PUNCT_CHARS` and keeps
        every other one as its own token, which is the safe direction: an unlisted glyph
        keeps two statements DISTINCT and the pair reaches the rung, while a wrongly listed
        one would erase a difference into a silent claim of agreement.

        Swept over the NFC form, because the guard normalises before it classifies: `\u037e`
        (GREEK QUESTION MARK) and `\u0387` (GREEK ANO TELEIA) are `Po` that NFC-maps onto
        `;` and `·`, and they are prose punctuation only AFTER that mapping.
        """
        nonprose = []
        for cp in range(0x110000):
            nfc = unicodedata.normalize("NFC", chr(cp)).lower()
            if (len(nfc) == 1 and unicodedata.category(nfc) == "Po"
                    and not _is_prose_punct(nfc)):
                nonprose.append(chr(cp))
        assert len(nonprose) > 400, len(nonprose)
        base = "the deploy status is"
        same = [glyph for glyph in nonprose
                if _ordered_identity(f"{base} {glyph}") == _ordered_identity(base)]
        assert not same, [
            f"U+{ord(glyph):04X} folded onto the bare statement — a meaning-bearing `Po` "
            "glyph erased into a silent claim of agreement" for glyph in same]

    #: ⛔ EVERY declared modifier glyph, spelled LITERALLY — never derived from
    #: the module's own pattern. A row computed from the constant cannot fail when the constant
    #: loses a glyph, which is the deletion these rows exist to catch: measured, twelve of the
    #: alternatives were unpinned and deleting them left the suite green.
    MODIFIER_GLYPHS: ClassVar[list[str]] = [
        "~", "\u00b1", "\u2213", "\u2248", "\u2245", "\u2243", "\u2252", "\u223c",
        "\u2244", "\u2249", "\u2260", "\u2262", "\u2264", "\u2265", "\u2266",
        "\u2267", "\u226e", "\u226f", "\u2270", "\u2271", "\u2272", "\u2273",
        "\u2a7d", "\u2a7e", "<", ">", "\uff1c", "\uff1e",
    ]

    MODIFIER_DIGRAPHS: ClassVar[list[str]] = ["<=", ">=", "!=", "~="]

    @pytest.mark.parametrize("glyph", MODIFIER_GLYPHS)
    def test_every_declared_modifier_glyph_is_a_different_quantity(
            self, glyph: str) -> None:
        """⛔ One row per GLYPH (coarsest grain that still catches a per-glyph deletion).

        A bound, a "not equal" or an approximation read as an EQUALITY is the silent
        wrong-answer direction: `entailment`/`identity`, nothing written, the rung never
        asked. The Unicode siblings are what a PDF or an OCR pass emits.
        """
        out = dispatch_connections(
            batch(f"the value is {glyph}5 units", "the value is 5 units"),
            escalate=stub_label(NLI_ENTAILMENT, calls=[]))
        verdict = out["nand"][0]
        assert verdict["rung"] != "identity", (
            f"the modifier {glyph!r} folded away, so Guard 1 answered over the arithmetic "
            f"leg: {verdict}")

    @pytest.mark.parametrize("digraph", MODIFIER_DIGRAPHS)
    def test_every_declared_modifier_digraph_is_a_different_quantity(
            self, digraph: str) -> None:
        """The ASCII digraphs, pinned whole — `<=` must not degrade to a bare `<`."""
        out = dispatch_connections(
            batch(f"the value is {digraph}5 units", "the value is 5 units"),
            escalate=stub_label(NLI_ENTAILMENT, calls=[]))
        assert out["nand"][0]["rung"] != "identity", out["nand"][0]

    def test_a_PERCENT_SIGN_BEFORE_the_value_is_not_absent(self) -> None:
        """`%50` is a real percentile spelling; folding it to `50` states agreement."""
        out = dispatch_connections(
            batch("the share was %50", "the share was 50"),
            escalate=stub_label(NLI_ENTAILMENT, calls=[]))
        assert out["nand"][0]["rung"] != "identity", out["nand"][0]

    @pytest.mark.parametrize(
        "a, b",
        [
            # A justified PDF, a table column and an OCR pass all emit runs of spaces
            # INSIDE a statement. They were the same statement before and must stay so —
            # this is the direction that costs money (a restatement priced as a model call
            # plus a confirm) rather than the direction that loses a conflict, and it is
            # the one a whitespace-sensitive rewrite reds first.
            ("the fee is 5   \u20ac", "the fee is 5\u20ac"),
            ("growth was 50   %", "growth was 50%"),
            ("the change is $   -   5", "the change is $-5"),
            ("the quota is 5   +", "the quota is 5+"),
            ("the budget is \u223c   60%", "the budget is \u223c60%"),
        ],
        ids=["currency-gap", "percent-gap", "unit-sign-gap", "postfix-gap",
             "modifier-gap"],
    )
    def test_a_WIDE_interior_gap_does_not_change_the_statement(
            self, a: str, b: str) -> None:
        """⛔ Whitespace is a SEPARATOR everywhere, including inside a quantity.

        The two statements are the same claim spelled with different spacing, so Guard 1
        owns them and no model is paid for. Pinned at the OUTCOME (the same statement folds
        to `identity`), never at the mechanism, so a different way of normalising the run
        keeps it green.
        """
        assert _ordered_identity(a) == _ordered_identity(b)
        out = dispatch_connections(
            batch(a, b), escalate=stub_label(NLI_CONTRADICTION, calls=[]))
        assert out["nand"][0]["rung"] == "identity", out["nand"][0]
        assert out["operators"] == [], "a restatement minted an operator"

    def test_a_positional_SYMBOL_swap_is_not_the_same_statement(self) -> None:
        """⛔ The defect `#15866` closes, at the grain the product is defined in.

        Every meaning-bearing symbol is kept as its OWN token IN ITS OWN POSITION, so a
        statement that carries the same glyphs in a different place is a DIFFERENT
        statement and reaches the rung. The head folded these equal twice over: first
        because a symbol was punctuation, then because the symbol axis was read by a second
        pass that could not see what the numeric stash had absorbed — so `✓ task A` and
        `task A ✓` were one string and Guard 1 answered `entailment` with zero model calls.
        """
        for a, b in (
            ("Task A \u2713, Task B", "Task A, Task B \u2713"),
            ("the value is \u2713 task A", "the value is task A \u2713"),
            ("cost is $\u22125", "cost is \u2212$5"),
            ("the fee is 5% \u20ac", "the fee is \u20ac 5%"),
        ):
            assert _ordered_identity(a) != _ordered_identity(b), (
                f"{a!r} and {b!r} folded to one statement — a symbol's position was lost")
            verdict = dispatch_connections(
                batch(a, b), escalate=stub_label(NLI_ENTAILMENT, calls=[]))["nand"][0]
            assert verdict["rung"] != "identity", verdict

    def test_an_EXCLAMATION_before_a_MATH_glyph_is_part_of_the_operator(self) -> None:
        """`!=` / `!<` / `!>` are INEQUALITIES whose meaning is the PAIR.

        `!` is prose punctuation and folds to a separator — which turned `a != b` into the
        same string as `a = b`, a positive claim of equality over a stated inequality. It
        is preserved only when the NEXT glyph is a math symbol; everywhere else it must keep
        folding, because `done!` and `done` are the same statement and paying a model call
        for that is the wrong direction.
        """
        for a, b in (
            ("a != b", "a = b"),
            ("x !~ y", "x ~ y"),
            ("x !< y", "x < y"),
            ("x !> y", "x > y"),
            ("the value is \uff01\uff1d 5", "the value is \uff1d 5"),
        ):
            assert _ordered_identity(a) != _ordered_identity(b), (a, b)
        # …and through the product seam on a pair the scope builder keeps (the terse forms
        # above are not candidate pairs — too few shared tokens to be one question).
        for a, b in (
            ("the latency is !=5ms", "the latency is 5ms"),
            ("the latency is !<5ms", "the latency is <5ms"),
        ):
            verdict = dispatch_connections(
                batch(a, b), escalate=stub_label(NLI_ENTAILMENT, calls=[]))["nand"][0]
            assert verdict["rung"] != "identity", verdict
        # …and the other direction: a sentence-final exclamation is punctuation.
        assert _ordered_identity("the build is done!") == _ordered_identity(
            "the build is done")

    @pytest.mark.parametrize(
        "a, b, same",
        [
            # ⛔ A dash is a SIGN when an operand is reachable to its right, and the reach
            # survives a SPACE but not a bracket gap. The attached `-(5)` is a negation;
            # the spaced `- (5)` is a dash used as punctuation. Getting this backwards in
            # either direction is a silent answer — a negation read as nothing, or ordinary
            # prose read as a different quantity.
            ("the delta is -(5) units", "the delta is (5) units", False),
            ("the delta is -($5) units", "the delta is -( $ 5 ) units", True),
            ("the delta is -(-5) units", "the delta is -5 units", False),
            ("Section A - (5) items", "Section A (5) items", True),
            ("the drop is \u2212(5)", "the drop is (5)", False),
        ],
        ids=["attached-paren", "attached-paren-spacing", "double-negation",
             "spaced-paren-dash", "unicode-attached-paren"],
    )
    def test_a_dash_is_a_SIGN_only_when_an_OPERAND_follows(
            self, a: str, b: str, same: bool) -> None:
        """The contextual `-` rule, in both directions, through the product seam."""
        assert (_ordered_identity(a) == _ordered_identity(b)) is same, (
            _ordered_identity(a), _ordered_identity(b))
        verdict = dispatch_connections(
            batch(a, b), escalate=stub_label(NLI_ENTAILMENT, calls=[]))["nand"][0]
        assert (verdict["rung"] == "identity") is same, verdict

    @pytest.mark.parametrize(
        "kept, merged",
        [
            ("\uff0e5", "5"),        # FULLWIDTH FULL STOP
            ("1\uff0e5", "15"),
            ("\ufe525", "5"),       # SMALL FULL STOP, attached
            ("1\ufe525", "15"),
            ("\ufe505", "5"),        # SMALL COMMA
            ("1\ufe505", "15"),
            ("\u20245", "5"),        # ONE DOT LEADER — CONTENT, deliberately not a separator
        ],
        ids=["fullwidth-dot-lead", "fullwidth-dot-decimal", "small-dot",
             "small-dot-decimal", "small-comma", "small-comma-decimal",
             "one-dot-leader-is-content"],
    )
    def test_every_DECIMAL_SEPARATOR_spelling_stays_inside_the_number(
            self, kept: str, merged: str) -> None:
        """⛔ A separator that JOINS digits is part of the number; one that does not is prose.

        The fullwidth (`．`), small (`﹒`, `﹐`) and CJK forms are what PDF/OCR extraction and
        CJK model output emit, and they are decimal points there. If the fold narrows the
        numeric core to the ASCII `.`, `1．5` collapses to `15` — the silent-agreement
        direction this guard exists to stop (#15808).
        """
        assert _ordered_identity(f"the value is {kept}") != _ordered_identity(
            f"the value is {merged}"), (kept, merged)

    def test_FORMAT_and_CONTROL_characters_fold_to_SEPARATORS_not_into_forgeries(
            self) -> None:
        """⛔ `Cf`/`Cc` are separators — and `\x00`/`\x01` are this fold's OWN sentinels.

        Two separate jobs, one pass. `Cf` (`\u00ad` soft hyphen, `\u200b` ZWSP) is invisible
        text a PDF injects mid-word, and it must behave like the gap it renders as. `Cc`
        containing `\x00`/`\x01` is the FORGERY axis: those two bytes delimit the stashed
        numeric cores, so a content string carrying them could otherwise claim a marker that
        the fold then expands into a token it never had. Neutralising them to a separator
        BEFORE the stash is what makes the sentinel unforgeable.
        """
        assert _ordered_identity("the fee is 5\u200b\u20ac") == _ordered_identity(
            "the fee is 5 \u20ac")
        assert _ordered_identity("a\x00b") == _ordered_identity("a b")
        assert _ordered_identity("v1\x001z") == _ordered_identity("v1 1z")
        # The placeholder the previous cut restored from text (`zk<N>z`) was a string an
        # attacker — or a corpus — could contain. It is not a marker any more.
        assert _ordered_identity("a zk0z") != _ordered_identity("a zk1z")
        assert _ordered_identity("a zk0z") != _ordered_identity("a")

    @pytest.mark.parametrize(
        "a, b, same",
        [
            ("caf\u00e9 is open", "cafe\u0301 is open", True),      # NFC vs NFD
            ("don't close it", "don\u2019t close it", True),          # ASCII vs smart quote
            ("don't close it", "dont close it", False),              # the apostrophe is real
            ("\u00bfListo?", "Listo", True),                        # Spanish open question
            ("\u00a1Hola!", "Hola", True),                          # Spanish open exclam
            ("done\u3002", "done", True),                            # CJK full stop
            ("done \u30fb next", "done next", True),                  # CJK middle dot
        ],
        ids=["nfc-nfd", "smart-quote", "apostrophe-kept", "spanish-question",
             "spanish-exclam", "cjk-full-stop", "cjk-middle-dot"],
    )
    def test_NFC_and_prose_restatements_fold(self, a: str, b: str, same: bool) -> None:
        """⛔ Normalise BEFORE classifying, and separate only real prose punctuation.

        A fold that classifies first compares two different classifications of one
        statement, so `café` (NFC) and `café` (NFD) are two statements and a restatement
        costs a model call. The prose denylist is CLOSED and NFC-complete: `\u037e` and
        `\u0387` are `Po` that NFC-maps onto `;` and `·`, so they are listed; and the
        apostrophe is punctuation in `don't`/`don’t` but NOT a licence to merge `dont`.
        """
        assert (_ordered_identity(a) == _ordered_identity(b)) is same, (a, b)

    def test_the_fold_is_LINEAR_in_the_statement_length(self) -> None:
        """⛔ The contextual-sign read is ONE backward pass, not a rescan per dash.

        Guard 1 runs on every captured pair, so its cost has to be bounded by the length of
        the statement rather than by the number of dashes in it. A per-dash backward scan
        is quadratic, and `- - - - …` is exactly the shape that makes it visible; it is
        also the shape a malformed extraction produces. The bound is generous (a tenth of
        the measured cost) because this pins the SHAPE of the algorithm, not a machine.
        """
        began = time.perf_counter()
        _ordered_identity("- " * 10_000)
        elapsed = time.perf_counter() - began
        assert elapsed < 1.0, f"the fold took {elapsed:.2f}s on 20k characters — not linear"

    def test_an_opposite_comparative_REACHES_the_model(self) -> None:
        """⛔ The defect this replaces: ``answer_a == answer_b`` compared token SETS, so
        an opposite comparison was ONE answer and the pair was recorded ``neutral``
        without a model ever seeing it (``conflict-003``)."""
        calls: list[dict] = []
        out = dispatch_connections(
            batch("Vendor A is cheaper than vendor B.",
                  "Vendor B is cheaper than vendor A."),
            escalate=stub_label(NLI_CONTRADICTION, calls=calls))
        assert calls, "the opposite comparative never reached the rung"
        assert [c["offered"] for c in calls] == [list(TRIAGE_LABELS)]
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION
        assert [o["op_type"] for o in out["operators"]] == ["NAND"]


# ── Guard 2: the arithmetic leg decides BEFORE any model ───────────────────


class TestTheArithmeticLegGoesFirst:
    def test_a_provable_incompatibility_is_never_asked_of_the_model(self) -> None:
        calls: list[dict] = []
        out = dispatch_connections(
            batch("Fund A takes 60% of the 2027 budget.",
                  "Fund B takes 70% of the 2027 budget.",
                  entity="2027 budget"),
            escalate=stub_label(NLI_NEUTRAL, calls=calls))
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_CONSTRAINT, verdict
        assert verdict["rung"] == "constraint"
        assert verdict["constraint"]["constraint"], "the constraint is not NAMED"
        # ⛔ Only the NLI question is asserted on: the `impl` family asks the same rung
        # its OWN question about the same two assertions, which is a different decision.
        assert [c for c in calls if str(c["item_id"]).startswith("nli:")] == [], (
            "the model was asked the NLI question about a pair arithmetic proved "
            "already impossible")

    def test_a_scope_row_carries_the_KINDS_the_constraint_gate_reads(self) -> None:
        """The `kinds` plumbing, as a DATA CONTRACT the gate depends on.

        ⛔ `#14978` round 5: `_triage_one` reads ``a.get("kinds")`` / ``b.get("kinds")``
        into `check_pair`'s ``kinds_a`` / ``kinds_b``, and a row WITHOUT the key makes a
        declared `sumBound` a no-op — the declaration loads, validates and NEVER FIRES
        (measured: `capacityByUnit: {seat: person}` with `kinds=[[], []]`, verdict
        `None`). `check_pair`'s own per-side behaviour is pinned at the seam
        (`tests/test_14924_nand_constraint.py`); what was covered nowhere is the LINK —
        that the rows this module builds actually carry the field.

        ⛔ Not asserted here: that a `capacity` NEEDS kinds, which is FALSE and which an
        earlier cut of this test wrongly encoded — a capacity reads the units in the
        sentence (``25 person of demand against a capacity of 20 seat``) and fires with
        no kind at all. The gate that requires the field is `sumBound`'s shared set.
        """
        entities = [{"name": "billing policy", "kind": "policy"}]
        payload = batch("The billing policy is monthly.", "The billing policy is annual.")
        payload["entities"] = entities
        scopes = question_scope(payload, entities)
        rows = [row for scope in scopes for row in scope["assertions"]]
        assert rows, "the batch produced no scopes to inspect"
        for row in rows:
            assert row.get("kinds") == frozenset({"policy"}), (
                "a row reached the constraint gate without the entity's declared kind, "
                f"which makes a declared sumBound unenforceable: {row}")


# ── Guard 3/5: the unified question and the provenance invariant ────────────


class TestTheUnifiedQuestion:
    def test_the_question_carries_provenance_and_the_four_labels(self) -> None:
        same = self._offered("capture-a", "capture-a")
        across = self._offered("capture-a", "capture-b")
        assert same["offered"] == list(TRIAGE_LABELS), same
        assert "Provenance:" in same["text"], same["text"]
        assert same["text"].count("A: ") == 1 and same["text"].count("B: ") == 1, same["text"]
        # ⛔ The PROPERTY, not the sentence: the subject is that the question STATES the
        # provenance and states it DIFFERENTLY for a same-source pair than for a
        # cross-source one (which is what lets Guard 5 enforce same-source supersession).
        # Pinning the exact wording would red a reworded hint the eval re-measures at
        # unchanged behaviour — the re-pin treadmill AGENTS.md names.
        prose = same["text"].split("Provenance:", 1)[1]
        other = across["text"].split("Provenance:", 1)[1]
        assert prose.strip() and other.strip(), (prose, other)
        assert prose != other, (
            "the same-source and cross-source questions carry the SAME provenance "
            "sentence, so the model is not told the fact Guard 5 enforces")

    def test_the_cross_source_hint_does_NOT_order_a_contradiction(self) -> None:
        """The hint must not over-extend the `#14924` ruling past its own boundary.

        ⛔ The defect this pins: the cross-source sentence ended *"if incompatible,
        choose contradiction"*, appended to EVERY `author: different` pair — while 17 of
        the eval's 25 such cases are `want: nothing` (counted from `cases.json`:
        `report-004/005/011/012/014/018/019/022-027/029/030`, `polarity-001`,
        `serendipity-004`) and `llm_choice`'s confirm rule 2 says a person's report, or
        a record against an unattributed world fact, is `neutral`. So the hint ordered
        the one class the ruling excludes, measurably (`report-005`).

        Wording is pinned only where the DEFECT lives: the invariant Guard 5 enforces is
        stated, the excluded class is named, and NO clause orders a contradiction except
        the one the ruling names. ⛔ A phrase check is not enough — a reworded recurrence
        ("…a person's report is neutral unless incompatible, in which case record a
        contradiction") satisfies "contains neutral" and "lacks the old phrase" while
        re-introducing the over-extension. So the assertion is per-CLAUSE: the sentence is
        split on its own clause separators, and every clause that MENTIONS a contradiction
        must also scope it to the IMPERSONAL-record class.
        """
        across = self._offered("capture-a", "capture-b")
        prose = across["text"].split("Provenance:", 1)[1].lower()
        assert "never replacement" in prose, prose
        assert "neutral" in prose, prose
        assert "if incompatible" not in prose, prose
        clauses = [c for c in prose.replace(";", ".").split(".") if c.strip()]
        ordering = [c for c in clauses if "contradiction" in c]
        assert ordering, prose
        for clause in ordering:
            assert "impersonal" in clause, (
                "a clause orders a contradiction without scoping it to two IMPERSONAL "
                f"records, which re-extends the ruling past its boundary: {clause!r}")

    @staticmethod
    def _offered(source_a: str, source_b: str) -> dict:
        """The ONE `nli:` question `dispatch_connections` asked, as the stub saw it."""
        calls: list[dict] = []
        dispatch_connections(
            batch("The billing policy is monthly.", "The billing policy is annual.",
                  source_a=source_a, source_b=source_b),
            escalate=stub_label(NLI_CONTRADICTION, calls=calls))
        nli = [c for c in calls if str(c["item_id"]).startswith("nli:")]
        assert len(nli) == 1, calls
        return nli[0]

    def test_a_statements_PROPORTED_belief_reaches_the_model(self) -> None:
        """⛔ THE MEASURED DEFECT, as a test: ``believed`` was in the retired
        ``REPORT_PREDICATES`` set, so *"was believed to be X"* was typed as reported
        speech and answered ``neutral`` before any model saw it. It must reach the rung
        now, and the rung's answer must be what is recorded."""
        calls: list[dict] = []
        out = dispatch_connections(
            batch("The fee was believed to be capped.",
                  "The fee is not capped."),
            escalate=stub_label(NLI_CONTRADICTION, calls=calls))
        assert calls, "a 'believed' statement was still killed before the model"
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION

    def test_a_replacement_on_ONE_source_becomes_a_supersession(self) -> None:
        out = dispatch_connections(
            batch("The office is in Lisbon.", "We moved the office to Porto.",
                  source_a="capture", source_b="capture", entity="office"),
            escalate=stub_label("replacement"))
        assert out["nand"][0]["verdict"] == NLI_SUPERSEDE
        assert len(out["supersede_pairs"]) == 1
        assert [o["op_type"] for o in out["operators"] if o["op_type"] == "NAND"] == []

    def test_a_replacement_names_A_as_superseded_and_B_as_its_replacement(self) -> None:
        """⛔ THE DIRECTION CONTRACT for positional `replacement` writes.

        The question is asked ``A: … / B: …`` and the label's definition is "B updates
        A", so a `replacement` writes ``superseded = A``, ``supersedes_by = B``. Because
        both points share one session window, nothing downstream of the judge can see a
        reversed answer — which is why Stage 2 now gates `replacement` on an explicit
        ``NEWER: B`` direction line (`#15835`, closing ``report-021``; pinned below in
        :class:`TestTheReplacementDirectionGate`). This test pins the A/B wiring contract
        the answer is interpreted under, so a future swap in `dispatch_connections` reds
        here instead of silently flipping which value the graph treats as current.
        """
        calls: list[dict] = []
        out = dispatch_connections(
            batch("The office is in Lisbon.", "We moved the office to Porto.",
                  source_a="capture", source_b="capture", entity="office"),
            escalate=stub_label("replacement", calls=calls))
        pair = out["supersede_pairs"][0]
        assert pair["superseded_content"] == "The office is in Lisbon.", pair
        assert pair["supersedes_by_content"] == "We moved the office to Porto.", pair
        # ⛔ AND THE HALF THAT CAN ACTUALLY GO WRONG (#15808 review 3, measured): the two
        # fields above are copied from the scope independently of the question TEXT, so
        # they stay correct even if the question is asked with its sides SWAPPED — which
        # is the one change that inverts the meaning of every one-token answer. Tie the
        # question to the write, or this test is a false PASS on the exact failure mode it
        # documents.
        nli = next(c for c in calls if str(c["item_id"]).startswith("nli:"))
        assert f"A: {pair['superseded_content']}\n" in nli["text"], (
            "the side named A in the question is not the side the write marks "
            f"superseded: {nli['text']!r}")
        assert f"B: {pair['supersedes_by_content']}\n" in nli["text"], (
            "the side named B in the question is not the one the write names as its "
            f"replacement: {nli['text']!r}")

    def test_a_replacement_across_TWO_sources_is_downgraded_in_code(self) -> None:
        """⛔ The prompt TELLS the model that different sources never replace each
        other; this GATES it, because a one-token answer cannot be audited for
        following an instruction (#14924 owner ruling)."""
        out = dispatch_connections(
            batch("The 2024 lease says the office is in Lisbon.",
                  "The 2026 lease now says the office is in Porto.",
                  source_a="lease-2024", source_b="lease-2026", entity="office"),
            escalate=stub_label("replacement"))
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_CONTRADICTION, verdict
        assert verdict["provenance_downgraded"] is True
        assert out["supersede_pairs"] == [], "two sources superseded each other"
        assert [o["op_type"] for o in out["operators"]] == ["NAND"]

    def test_an_UNSTATED_source_is_one_capture_and_replaces(self) -> None:
        """⛔ THE ARM PRODUCTION ACTUALLY EXERCISES (#15808 review 5, measured).

        ``_same_source``'s both-unstated arm MATCHES — an assumption, in its own words,
        and the only one a capture uses: ``extractor_v2`` calls
        ``dispatch_connections(complete_list)`` with the OUTPUT_CONTRACT shape, which
        states no source on either side. So if that arm ever flipped, EVERY production
        supersession would silently downgrade to a contradiction and nothing would red:
        the three source tests around this one all state a source explicitly. This is
        the fourth arm, and its absence was a deletion side-effect.
        """
        out = dispatch_connections(
            batch("The office is in Lisbon.", "We moved the office to Porto.",
                  entity="office"),
            escalate=stub_label("replacement"))
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_SUPERSEDE, verdict
        assert verdict.get("provenance_downgraded") is not True, verdict
        assert len(out["supersede_pairs"]) == 1, out["supersede_pairs"]

    def test_a_one_sided_source_is_not_sameness(self) -> None:
        out = dispatch_connections(
            batch("The office is in Lisbon.", "We moved the office to Porto.",
                  source_a="capture", entity="office"),
            escalate=stub_label("replacement"))
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION

    def test_no_model_means_HELD_and_nothing_written(self) -> None:
        out = dispatch_connections(
            batch("Vendor A is cheaper than vendor B.",
                  "Vendor B is cheaper than vendor A."))
        assert out["nand"][0]["verdict"] == "held"
        assert out["operators"] == []


# ── the 2-stage judge: cost direction and fail-closed confirmation ──────────


class TestTheTwoStageJudge:
    TEXT = "A: The battery is replaceable.\nB: The battery is not replaceable."

    @staticmethod
    def _ask(replies: list[str], **kwargs):
        model = FakeModel(replies)
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        answer = llm_choice.ask(TestTheTwoStageJudge.TEXT, list(TRIAGE_LABELS),
                                model=model, stats=stats,
                                item_id="nli:points:0-points:1", **kwargs)
        return answer, stats, model

    @pytest.mark.parametrize("label", [NLI_ENTAILMENT, NLI_NEUTRAL])
    def test_a_NO_OP_answer_costs_ONE_call(self, label: str) -> None:
        answer, stats, model = self._ask([label])
        assert answer == label
        assert len(model.calls) == 1, [c["max_tokens"] for c in model.calls]
        assert stats["calls"] == 1 and not stats.get("confirm_calls")
        assert model.calls[0]["max_tokens"] == llm_choice.ANSWER_MAX_TOKENS

    @pytest.mark.parametrize("label, newer", [(NLI_CONTRADICTION, ""),
                                               ("replacement", "NEWER: B\nKIND: explicit_reversal\n")])
    def test_a_PROPOSED_WRITE_is_confirmed_by_a_second_call(
            self, label: str, newer: str) -> None:
        # ⛔ #15835: a `replacement` confirmation must also state its DIRECTION. The
        # `contradiction` row deliberately has NO `NEWER:` line — a non-replacement
        # label still needs none, which is the backwards-compatibility pin.
        answer, stats, model = self._ask(
            [label, f"REASON: the second statement denies the first.\n{newer}LABEL: {label}"])
        assert answer == label
        assert len(model.calls) == 2
        assert model.calls[1]["max_tokens"] == llm_choice.CONFIRM_MAX_TOKENS
        # `calls` is the TOTAL (stage 1 + stage 2) and `confirm_calls` is the subset.
        assert stats["calls"] == 2 and stats["confirm_calls"] == 1

    @pytest.mark.parametrize(
        "offered, answer, newer",
        [
            # The seam's own spelling of the fourth label: the module promises this
            # caller still gets the 2-stage judge, so the confirmation must be asked.
            (("contradiction", "supersedes", "entailment", "neutral"), "supersedes",
             "NEWER: B\nKIND: explicit_reversal\n"),
            # A caller that capitalises its offered set: `is_nli_choice` FOLDS, so the
            # four-label fast prompt arms — and the mutating-label test must fold too, or
            # this caller's write is minted with no confirmation at all.
            (("Contradiction", "replacement", "entailment", "neutral"), "Contradiction",
             ""),
            # The four-way question OFFERED WITH the escape label — `connection_dispatch`'s
            # own "[… candidates …] + [NONE]" convention. Without it the offer fell to the
            # generic prompt and a `contradiction` came back with 1 call, unconfirmed.
            (("contradiction", "replacement", "entailment", "neutral", "none"),
             "contradiction", ""),
        ],
        ids=["seam-spelling", "capitalised", "with-escape-label"],
    )
    def test_a_MUTATING_write_is_confirmed_whatever_the_label_SPELLING(
            self, offered: tuple[str, ...], answer: str, newer: str) -> None:
        """⛔ Fail-open regression pin (#15808 review P1).

        Two comparisons guard this direction and only one of them folded, so the pair
        below was measured skipping Stage 2 at the review head: a write label answered
        under `supersedes` (or any capitalised spelling) was returned UNCONFIRMED. It is
        latent only because the seam happens to pass lowercase ``TRIAGE_LABELS`` — a
        future caller reading labels off a record is exactly the shape it protects.
        """
        model = FakeModel([answer, f"REASON: the second denies the first.\n{newer}LABEL: {answer}"])
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        got = llm_choice.ask(TestTheTwoStageJudge.TEXT, list(offered), model=model,
                             stats=stats, item_id="nli:points:0-points:1")
        assert got == answer, got
        assert len(model.calls) == 2, (
            f"a mutating answer {answer!r} was returned with {len(model.calls)} call(s) — "
            "the write was minted with no confirmation")
        assert stats["calls"] == 2 and stats["confirm_calls"] == 1

    def test_the_confirm_call_CAN_veto_the_write(self) -> None:
        answer, stats, _model = self._ask(
            [NLI_CONTRADICTION,
             "REASON: both can be true at different times.\nLABEL: neutral"])
        assert answer == NLI_NEUTRAL, "the confirmation did not veto the proposed write"
        assert stats["confirm_overrides"] == 1
        assert not stats.get("confirm_held"), (
            "a measured label CHANGE was counted as a hold")

    def test_a_HELD_confirmation_is_counted_as_a_VETO(self) -> None:
        """⛔ The meter is a product instrument, not a debug counter:
        `connection_dispatch.stats.escalate` folds this dict into the capture receipt.
        `confirm_overrides` counted only the label CHANGES, so a model that never emits
        the confirmation format reported `confirm_overrides: 0` — i.e. "Stage 2 vetoed
        nothing" for exactly the class where it stopped EVERY write. A HOLD is the
        strongest veto this arm can issue (it writes nothing), so it counts, and
        `confirm_held` names that subset so a broken format stays distinguishable from
        a measured disagreement."""
        for reply in ("", "I think it is a contradiction.",
                      "REASON: a contradiction.\nLABEL: maybe"):
            answer, stats, _model = self._ask([NLI_CONTRADICTION, reply])
            assert answer is None, reply
            assert stats["confirm_overrides"] == 1, reply
            assert stats["confirm_held"] == 1, reply

    def test_a_label_named_in_the_REASON_is_not_the_answer(self) -> None:
        answer, _stats, _model = self._ask(
            [NLI_CONTRADICTION,
             "REASON: this is not a contradiction, the two can both hold.\n"
             "LABEL: neutral"])
        assert answer == NLI_NEUTRAL

    @pytest.mark.parametrize("reply", [
        "",                                    # nothing at all
        "I think it is a contradiction.",      # prose, no LABEL line
        "REASON: a contradiction.\nLABEL: maybe",   # an invented label
        "LABEL:",                              # an empty label line
        "REASON: a contradiction.\nLABEL:\ncontradiction",  # value on next line
    ])
    def test_an_unparseable_confirmation_FAILS_CLOSED(self, reply: str) -> None:
        answer, _stats, model = self._ask([NLI_CONTRADICTION, reply])
        assert len(model.calls) == 2
        assert answer is None, (
            "an unparseable confirmation fell back to the proposed write")

    def test_the_seam_and_the_judge_agree_on_the_FOUR_labels(self) -> None:
        """⛔ The Stage-2 confirm is armed by comparing the CALLER's offered set against
        `llm_choice.NLI_OFFERED` — a SECOND copy of the four labels, in another module.
        Nothing else pins the two equal, and the failure is silent: measured at this
        head, dropping `neutral` from `TRIAGE_LABELS` makes `is_nli_choice` False, the
        question falls to the generic pair prompt, and a `contradiction` comes back from
        ONE call with no confirmation, no stat and no warning — the same fail-open shape
        the spelling and escape-label axes closed, one dimension over. A rename or a
        dropped label in either module has to red HERE, not disarm confirm-on-write for
        every write the capture mints. (Adding the escape label is already covered: it
        is the one extra set `is_nli_choice` accepts.)
        """
        assert set(llm_choice.NLI_OFFERED) == set(TRIAGE_LABELS), (
            "the seam's offered labels and the judge's trigger set have diverged — the "
            "four-way question no longer arms Stage 2, so every proposed write is "
            "minted UNCONFIRMED")
        assert llm_choice.is_nli_choice(TRIAGE_LABELS), (
            "the producer's own offer does not arm the judge")

    def test_a_three_label_question_keeps_the_single_call(self) -> None:
        """⛔ Only the FOUR-label NLI question is a two-stage question — every other
        shape (``impl``, the legacy three-label set, a unit-test stub) is unchanged."""
        model = FakeModel([NLI_CONTRADICTION])
        answer = llm_choice.ask(self.TEXT,
                                [NLI_ENTAILMENT, NLI_CONTRADICTION, NLI_NEUTRAL],
                                model=model, item_id="nli:0-1")
        assert answer == NLI_CONTRADICTION
        assert len(model.calls) == 1

    def test_confirm_on_write_False_runs_stage_one_alone(self) -> None:
        answer, _stats, model = self._ask([NLI_CONTRADICTION], confirm_on_write=False)
        assert answer == NLI_CONTRADICTION
        assert len(model.calls) == 1

    def test_a_failed_stage_two_does_not_fall_back_to_the_write(self) -> None:
        class Exploding(FakeModel):
            def complete(self, *, system, user, max_tokens):
                if self.calls:
                    raise RuntimeError("provider 500")
                return super().complete(system=system, user=user, max_tokens=max_tokens)

        model = Exploding([NLI_CONTRADICTION])
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        answer = llm_choice.ask(self.TEXT, list(TRIAGE_LABELS), model=model,
                                stats=stats, item_id="nli:0-1")
        assert answer is None
        assert stats["failed"] == 1
        assert not stats.get("confirm_calls"), "a failed confirm was counted as a call"


# ── the replacement DIRECTION gate (#15835) ────────────────────────────────

#: the measured `report-021` pair from the private claim-relations corpus: the update
#: cue (`now`) sits on the side the question calls **A**, so a bare `replacement` marks
#: the FRESH value superseded and leaves the STALE one live. It is the measured case the
#: direction slot exists for, so the end-to-end test below uses its sentences verbatim.
LEASE_UPDATED = "The lease now says the rent is 1200."
LEASE_PLAIN = "The lease says the rent is 1000."


def two_stage(*replies: str):
    """An ``escalate`` rung backed by the REAL 2-stage judge, scripted per reply.

    Only ``nli:`` questions are answered — a non-NLI question returns ``None`` without
    consuming a scripted reply, so the reply list addresses the judge and nothing else.
    """
    model = FakeModel(list(replies))
    inner = llm_choice.as_escalate(model=model)

    def escalate(item_id: str, text: str, offered):
        if not str(item_id).startswith("nli:"):
            return None
        return inner(item_id, text, offered)

    return escalate


class TestTheReplacementDirectionGate:
    """⛔ The `replacement` label is DIRECTIONAL, so Stage 2 must state the direction.

    ``replacement`` means *"B updates A"*: the write marks A superseded and B its
    replacement. Nothing downstream can see a reversed answer — both points share one
    session window — so the direction used to be an inference nobody checked, and a
    model answering `replacement` for an update that sits on A silently retired the
    CURRENT value. Stage 2 now states it as a bare token (`NEWER: A|B|NONE`) and the
    gate is enforced in CODE, because an answer cannot be audited for following a
    prompt instruction (#14924): `NEWER: A` becomes the caller's `neutral`, and a
    missing/ambiguous direction holds the pair and writes nothing.
    """

    @staticmethod
    def _ask(confirm: str, *, stage_one: str = "replacement", offered=None):
        model = FakeModel([stage_one, confirm])
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        answer = llm_choice.ask(
            f"A: {LEASE_UPDATED}\nB: {LEASE_PLAIN}", list(offered or TRIAGE_LABELS),
            model=model, stats=stats, item_id="nli:points:0-points:1")
        return answer, stats

    @pytest.mark.parametrize("newer_line", [
        "NEWER: B",
        "- **NEWER:** B",
        "**NEWER**: b.",
        "`NEWER`: B",
        "NEWER: A\nNEWER: B",
    ], ids=["plain", "markdown-bold", "bold-colon-stopped", "code-span",
            "last-line-wins"])
    def test_a_FORWARD_direction_keeps_the_replacement(self, newer_line: str) -> None:
        """Markdown dressing and a restated line do not disturb the direction."""
        answer, stats = self._ask(
            "REASON: the second statement updates the first.\n"
            f"{newer_line}\nKIND: explicit_reversal\nLABEL: replacement")
        assert answer == "replacement", f"a forward direction was vetoed ({newer_line!r})"
        assert not stats.get("confirm_direction_vetoes")
        assert not stats.get("confirm_overrides")

    def test_a_FORWARD_direction_writes_A_superseded_by_B(self) -> None:
        old, new = "The office is in Lisbon.", "We moved the office to Porto."
        out = dispatch_connections(
            batch(old, new, source_a="capture", source_b="capture", entity="office"),
            escalate=two_stage(
                "replacement",
                "REASON: the second statement moves the office.\n"
                "NEWER: B\nKIND: explicit_reversal\nLABEL: replacement"))
        pair = out["supersede_pairs"][0]
        assert pair["superseded_content"] == old, pair
        assert pair["supersedes_by_content"] == new, pair

    @pytest.mark.parametrize("offered, stage_one, label_line", [
        (TRIAGE_LABELS, "replacement", "replacement"),
        (("Contradiction", "Supersedes", "Entailment", "Neutral"),
         "Supersedes", "Supersedes"),
        # A Stage-1 `contradiction` corrected to `replacement` at Stage 2 — the
        # cross-label switch, judged by the same direction rule.
        (TRIAGE_LABELS, NLI_CONTRADICTION, "replacement"),
    ], ids=["triage-labels", "capitalised", "cross-label-switch"])
    def test_a_REVERSED_direction_becomes_the_callers_NEUTRAL(
            self, offered, stage_one: str, label_line: str) -> None:
        answer, stats = self._ask(
            f"REASON: the update cue sits on the first statement.\n"
            f"NEWER: A\nLABEL: {label_line}",
            stage_one=stage_one, offered=offered)
        assert answer is not None, "a reversed direction was HELD instead of corrected"
        assert answer in offered, (
            f"returned {answer!r} outside caller's offered set {offered!r}")
        assert llm_choice._canonical_label(answer) == "neutral", (
            f"a reversed direction kept the write: {answer!r}")
        assert stats["confirm_direction_vetoes"] == 1
        assert stats["confirm_overrides"] == 1
        assert not stats.get("confirm_held"), (
            "a direction correction was counted as a hold")

    def test_report_021_END_TO_END_writes_nothing(self) -> None:
        """⛔ THE MEASURED CASE, end to end against the real dispatch.

        Before this gate the eval counted this pair as a `replacement` false alarm: the
        fresh value was marked superseded and the stale one stayed live.
        """
        out = dispatch_connections(
            batch(LEASE_UPDATED, LEASE_PLAIN, source_a="capture", source_b="capture",
                  entity="lease"),
            escalate=two_stage(
                "replacement",
                "REASON: the update cue sits on the first statement.\n"
                "NEWER: A\nLABEL: replacement"))
        assert out["nand"][0]["verdict"] == NLI_NEUTRAL, out["nand"][0]
        assert out["supersede_pairs"] == [], out["supersede_pairs"]
        assert out["operators"] == [], out["operators"]

    @pytest.mark.parametrize("confirm", [
        # No direction line at all — the pre-#15835 two-line format.
        "REASON: the second statement updates the first.\nLABEL: replacement",
        # Empty NEWER, with the intended value on the NEXT line: `\s*` around the
        # colon would capture `B` here and pass the gate with the value off its line.
        "REASON: the second statement updates the first.\nNEWER:\nB\nLABEL: replacement",
        # A restated, trailing empty direction: the LAST line wins, and it is empty.
        "REASON: the second statement updates the first.\nNEWER: B\nNEWER:\n"
        "LABEL: replacement",
        "REASON: neither statement updates the other.\nNEWER: NONE\nLABEL: replacement",
        "REASON: both statements update.\nNEWER: both\nLABEL: replacement",
        "REASON: both statements update.\nNEWER: A and B\nLABEL: replacement",
        "REASON: the second statement updates the first.\nNEWER: Statement B\n"
        "LABEL: replacement",
        # A direction named inside the REASON prose is not on a NEWER: line.
        "REASON: NEWER: B.\nLABEL: replacement",
        # ⛔ Direction AFTER the label: the label is already committed, so the side
        # reads as a rationalisation of it rather than an independent observation.
        "REASON: the second statement updates the first.\nLABEL: replacement\nNEWER: B",
    ], ids=["missing", "empty-then-value", "trailing-empty", "none", "both",
            "both-words", "statement-b", "prose-embedded", "direction-after-label"])
    def test_an_ABSENT_or_AMBIGUOUS_direction_FAILS_CLOSED(
            self, confirm: str) -> None:
        answer, stats = self._ask(confirm)
        assert answer is None, f"an unverifiable direction was returned as {answer!r}"
        assert stats["confirm_direction_vetoes"] == 1
        assert stats["confirm_overrides"] == 1
        assert stats["confirm_held"] == 1
        out = dispatch_connections(
            batch(LEASE_UPDATED, LEASE_PLAIN, source_a="capture", source_b="capture",
                  entity="lease"),
            escalate=two_stage("replacement", confirm))
        assert out["nand"][0]["verdict"] == "held", out["nand"][0]
        assert out["supersede_pairs"] == []
        assert out["operators"] == []

    def test_a_REVERSED_direction_with_NO_neutral_offered_FAILS_CLOSED(self) -> None:
        """`NEWER: A` becomes `neutral` only when that label is actually on offer.

        An offered set without a `neutral` has no spelling for "the update already
        happened", so substituting one would return a label the caller never allowed.
        The pair is held instead. ⚠️ This is a UNIT test on purpose: `ask()` only runs
        Stage 2 for a set `_is_nli_question` recognises, and every such set contains a
        `neutral`, so the branch is a defensive guard rather than a reachable path —
        which is exactly why it needs a test that does not depend on a caller shape.
        """
        label, vetoed = llm_choice._parse_confirm(
            "REASON: the update cue sits on the first statement.\n"
            "NEWER: A\nLABEL: replacement",
            ("contradiction", "replacement", "entailment", "none"))
        assert label is None, f"a label outside the offered set was returned: {label!r}"
        assert vetoed is True

    @pytest.mark.parametrize("label_line, newer_line", [
        (NLI_CONTRADICTION, "NEWER: NONE\n"),
        (NLI_NEUTRAL, "NEWER: NONE\n"),
        (NLI_ENTAILMENT, "NEWER: A\n"),
        (NLI_NEUTRAL, ""),
    ], ids=["contradiction-none", "neutral-none", "entailment-a", "neutral-no-newer"])
    def test_a_NON_replacement_label_needs_no_direction(
            self, label_line: str, newer_line: str) -> None:
        """The direction question belongs to `replacement` alone: every other label is
        accepted with a direction, without one, or with either side named."""
        answer, stats = self._ask(f"REASON: the second corrects the first.\n"
                                  f"{newer_line}LABEL: {label_line}",
                                  stage_one=NLI_CONTRADICTION)
        assert answer == label_line, answer
        assert not stats.get("confirm_direction_vetoes")

    def test_a_SELF_correction_is_not_a_direction_veto(self) -> None:
        """A measured label CHANGE is counted as an override, never as a direction
        veto — the two are different events and the receipt reports them apart."""
        answer, stats = self._ask("REASON: both can hold.\nNEWER: A\nLABEL: neutral",
                                  stage_one=NLI_CONTRADICTION)
        assert answer == NLI_NEUTRAL
        assert stats["confirm_overrides"] == 1
        assert not stats.get("confirm_direction_vetoes"), (
            "a self-correction was counted as a direction veto")

    def test_the_confirm_prompts_ASK_for_the_line_the_parser_REQUIRES(self) -> None:
        """⛔ A PROMPT/PARSER CONTRACT, not wording: the parser requires a `NEWER:`
        line before a `replacement` may be returned, so if either message stops asking
        for it, EVERY confirmed replacement silently becomes a HOLD — a fail-closed
        direction, but one that loses the whole supersession capability with no error.
        ⛔ It also arms only where Stage 2 runs, so the trigger set must still match
        (pinned separately above); this pins the other half of the same seam.
        """
        for message in (llm_choice._SYSTEM_NLI_CONFIRM_REASONED,
                        llm_choice._confirm_user(self.TEXT_FOR_PROMPT, TRIAGE_LABELS,
                                                 "replacement")):
            # ⛔ THE CONTRACT THE PARSER ENFORCES, not the wording: presence alone is not
            # enough. `_parse_confirm` HOLDS a `NEWER:` that starts AFTER the deciding
            # `LABEL:`, so a re-cut that merely moved the slot below the label would keep a
            # presence assertion green while every confirmed replacement silently became a
            # hold — the exact failure this test exists to catch. Line-start PROSE that
            # mentions `NEWER:` must not satisfy it either, so the side is read too.
            # ⛔ LAST match of each, not first: the parser decides on `matches[-1]`, so a
            # prompt that APPENDS a restatement of the slot after the label parses to a
            # hold while a `.search()` pair still reads the first, harmless ones. The
            # assertion has to be about the lines the parser actually consults.
            newer = list(llm_choice._NEWER_LINE_RE.finditer(message))[-1]
            label = list(llm_choice._LABEL_LINE_RE.finditer(message))[-1]
            assert newer.start() < label.start(), (
                "Stage 2 must elicit NEWER BEFORE the LABEL it decides: a direction "
                "stated after the label is a hold, so no `replacement` could be confirmed")
            assert "A" in newer.group("side") and "B" in newer.group("side"), (
                "the NEWER slot must offer both sides, not merely mention the heading")
            kind_slot = list(llm_choice._KIND_LINE_RE.finditer(message))[-1]
            assert kind_slot.start() < label.start(), (
                "Stage 2 must elicit KIND BEFORE the LABEL it decides (Decision A)")
            assert "explicit_reversal" in kind_slot.group("kind")
            assert "implicit_contradiction" in kind_slot.group("kind")

    def test_a_KIND_implicit_contradiction_downgrades_to_contradiction(self) -> None:
        answer, stats = self._ask(
            "REASON: bare incompatible values with no reversal cue.\n"
            "NEWER: B\nKIND: implicit_contradiction\nLABEL: replacement",
            stage_one="replacement",
        )
        assert answer == NLI_CONTRADICTION, answer
        assert stats["confirm_reversal_downgrades"] == 1
        assert stats["confirm_overrides"] == 1
        assert not stats.get("confirm_direction_vetoes")

    @pytest.mark.parametrize(
        "confirm",
        [
            "REASON: no kind.\nNEWER: B\nLABEL: replacement",
            "REASON: after label.\nNEWER: B\nLABEL: replacement\nKIND: explicit_reversal",
            "REASON: none.\nNEWER: B\nKIND: none\nLABEL: replacement",
            "REASON: bad.\nNEWER: B\nKIND: maybe\nLABEL: replacement",
        ],
        ids=["missing-kind", "kind-after-label", "kind-none", "kind-ambiguous"],
    )
    def test_missing_or_invalid_KIND_fails_closed_on_replacement(self, confirm: str) -> None:
        answer, stats = self._ask(confirm, stage_one="replacement")
        assert answer is None, answer
        assert stats["confirm_held"] == 1
        assert stats["confirm_overrides"] == 1

    TEXT_FOR_PROMPT = f"A: {LEASE_UPDATED}\nB: {LEASE_PLAIN}"


# ── the guards compose: nothing but the guards decides before the model ─────


class TestNothingElseInterceptsAPair:
    def test_a_hedged_pair_still_reaches_the_model(self) -> None:
        calls: list[dict] = []
        out = dispatch_connections(
            batch("We might move the office to Porto.",
                  "The office is in Lisbon."),
            escalate=stub_label(NLI_NEUTRAL, calls=calls))
        assert calls, "a hedge was decided before the model"
        assert out["nand"][0]["verdict"] == NLI_NEUTRAL

    def test_the_seam_is_asked_once_per_pair(self) -> None:
        calls: list[dict] = []
        triage_pairs(question_scope(batch("The policy is monthly.",
                                          "The policy is annual."),
                                    [{"name": "billing policy", "kind": ""}]),
                     escalate=stub_label(NLI_CONTRADICTION, calls=calls))
        assert len(calls) == 1


class TestADenialInAnotherClause15665:
    """#15665: a denial in a clause about ANOTHER attribute must not refuse the pair.

    The retired #15645 cue layer's denial bar had no anchor scope: the `no` of *"There
    is no other tier."* counted as a denial, blocked the deterministic supersession leg,
    and left the model rungs to answer `contradiction` — writing a NAND between a claim
    and its own replacement. #15808 deleted that cue layer in favour of this seam, so
    the pair reaches the model, a `replacement` answer supersedes with no NAND, and a
    denial that DOES target the pair's own answer stays a refusal.
    """

    OLD = "Support is 24 hours for all tiers."
    REPLACEMENT = "Support is no longer 24 hours. There is no other tier."
    DENIAL = "Support is no longer 24 hours for all tiers."

    def test_a_denial_in_another_clause_does_not_refuse_the_replacement(self) -> None:
        calls: list[dict] = []
        out = dispatch_connections(
            batch(self.OLD, self.REPLACEMENT, entity="support"),
            escalate=stub_label("replacement", calls=calls))
        nli_calls = [c for c in calls if str(c["item_id"]).startswith("nli:")]
        assert nli_calls, "a denial in another clause decided the pair before the model"
        assert "There is no other tier." in nli_calls[0]["text"], nli_calls[0]
        assert out["nand"][0]["verdict"] == NLI_SUPERSEDE, out["nand"][0]
        assert out["supersede_pairs"], "the replacement was not recorded"
        assert [o for o in out["operators"] if o["op_type"] == "NAND"] == []
        # The write door's deterministic contradiction door does not fire on it either.
        assert stated_opposition(self.OLD, self.REPLACEMENT) == (False, frozenset())
        # With no model the pair is HELD and nothing is written.
        held = dispatch_connections(
            batch(self.OLD, self.REPLACEMENT, entity="support"))
        assert held["nand"][0]["verdict"] == "held"
        assert held["operators"] == []

    def test_a_denial_of_the_pairs_own_answer_stays_a_refusal(self) -> None:
        assert stated_opposition(self.OLD, self.DENIAL)[0] is True
        out = dispatch_connections(
            batch(self.OLD, self.DENIAL, entity="support"),
            escalate=stub_label(NLI_CONTRADICTION))
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION
        assert [o["op_type"] for o in out["operators"]] == ["NAND"]


# ── the capture's batch states NO source, so the seam's provenance arms ──────
# ── are inert there and the third arm is what ships (#15808 review, #15892) ──


class TestTheCaptureBatchCarriesNoSourceIdentity:
    """⛔ `dispatch_connections`' DIRECT unlabelled-caller contract, pinned as such.

    Since `#15892` the CAPTURE stamps a source identity onto every item before the batch
    reaches the dispatch (`extractor_v2.stamp_batch_source_identity`), so the shipped path
    grades real sides. This class pins what remains true for a caller that bypasses that
    stamping — a hand-built batch, or a capture whose turns state nothing at all — which is
    the ONLY shape `_same_source`'s both-unstated arm covers and the reason
    `_provenance_line` still has a third sentence. The end-to-end threading is
    `TestCaptureProvenanceThreading15892` below; this is the seam's own contract, asserted
    THROUGH the seam rather than on a fixture.

    Measured at `#15808` on the capture: conflicts `15-16/17` labelled, `11/17` unlabelled,
    `report-005` back in the false-alarm list — the gap `#15892` closed.
    """

    def test_an_unlabelled_capture_takes_the_no_identity_arm_and_never_guard_five(self) -> None:
        # ⛔ ASSERTED THROUGH THE SEAM, not on a fixture: the claim is about what the MODEL IS
        # ASKED on the capture path, so it is read off the message the rung actually receives.
        # An earlier cut of this arm asserted `"source_ref" not in point` on `batch()`'s own
        # output — a tautology (the helper only stamps when asked to) that would have stayed
        # green if `extractor_v2` ever started supplying a source (#15808 review cycle 2, P2).
        calls: list[dict] = []
        scope = {"same_author": True}
        pair = batch("The lease says 1000.", "The lease now says 1200.")
        assert _same_source(pair["points"][0], pair["points"][1], scope) is True, (
            "the both-unstated arm is an ASSUMPTION (_same_source's own words) and must "
            "stay `True`; flipping it would forbid the single-capture replacement the "
            "ruling exists to allow")

        out = dispatch_connections(
            pair, escalate=stub_label("replacement", calls=calls))
        asked = " ".join(c["text"] for c in calls)
        assert asked, "the seam decided without asking the model — nothing was measured"
        assert "No source identity distinguishes the two sides" in asked, (
            "the CAPTURE is told this sentence, and it is the only provenance steer it "
            f"ever gets — got: {asked[:200]!r}")
        assert "DIFFERENT authors/sources" not in asked, (
            "an unlabelled pair must never be told the cross-source ruling — that would "
            "claim an identity the batch does not carry")
        # …AND THEREFORE GUARD 5 CANNOT FIRE: the SAME proposed `replacement` that arm 2
        # below gets DOWNGRADED lands here. ⛔ This is the assertion the earlier cut of this
        # arm only pretended to make — it answered `entailment`, and `provenance_downgraded`
        # is set only on a supersession, so `not any(...)` could never fail (#15808 review
        # cycle 3, P2). A replacement is the case that makes the gate visible.
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_SUPERSEDE, (
            "an unstated pair is ONE capture, so its replacement lands — got "
            f"{verdict['verdict']!r}")
        assert verdict.get("provenance_downgraded") is not True, verdict
        assert len(out["supersede_pairs"]) == 1, out["supersede_pairs"]

    def test_guard_five_is_reachable_ONLY_where_a_source_is_stated(self) -> None:
        calls: list[dict] = []
        lease = ("The lease says 1000.", "The lease now says 1200.")
        # Two DIFFERENT stated sources: guard 5's precondition holds...
        stated = batch(*lease, source_a="policy.md", source_b="email.md")
        assert _same_source(
            stated["points"][0], stated["points"][1], {"same_author": True}) is False, (
            "two stated, different sources are the ONLY input guard 5 can act on")
        # ⛔ THE ANSWER MUST BE ONE THE PROMPT ACTUALLY OFFERS. `NLI_SUPERSEDE` is
        # `"supersedes"`, which is NOT in `TRIAGE_LABELS` — `stub_label` returns None for it,
        # the pair falls closed to `held`, and an arm written that way stays green with guard 5
        # DELETED (#15808 review cycle 3, P2, measured). `"replacement"` is the offered label.
        out = dispatch_connections(stated, escalate=stub_label("replacement", calls=calls))
        asked = " ".join(c["text"] for c in calls)
        assert asked, "the seam decided without asking the model — nothing was measured"
        assert "DIFFERENT authors/sources" in asked, (
            "a stated cross-source pair must be told the ruling, so the model and the "
            f"code gate are told the same thing — got: {asked[:200]!r}")
        assert "No source identity distinguishes" not in asked, (
            "a pair with identity must NOT be told the unlabelled sentence")
        # …and the gate BITES: the same label that lands in the arm above is refused here.
        verdict = out["nand"][0]
        assert verdict["verdict"] == NLI_CONTRADICTION, (
            "guard 5 must downgrade a cross-source replacement in CODE, whatever the model "
            f"answered — got {verdict['verdict']!r}")
        assert verdict.get("provenance_downgraded") is True, verdict
        assert not out["supersede_pairs"], out["supersede_pairs"]


# ── provenance is THREADED onto the capture's batch, so the arms are live ────


class TestCaptureProvenanceThreading15892:
    """⛔ THE CAPTURE NOW STATES ITS SOURCE, so `_provenance_line` and Guard 5 are live.

    `#15892`: both read each item's `doc_id` / `source_id` / `source_ref`, and the batch
    `complete_list` (the OUTPUT_CONTRACT shape) states none of the three. Every production
    pair therefore took `_same_source`'s both-unstated arm: Guard 5 could not fire, and a
    replacement across two DOCUMENTS landed as if one source had said both — the write the
    `#14924` owner ruling forbids. `extract_session_v2` now stamps the identity from the
    TURN each point resolved to (`extractor_v2.stamp_batch_source_identity`),
    deterministically at extraction time, before the dispatch reads the batch.

    These arms are deliberately coarse and end-to-end: the claim is about what a CAPTURE
    records, so they drive the real `extract_session_v2` with a scripted model and read the
    result, rather than pinning the helper's internals. The unit-level matrix of the
    helper's own rules is the third arm below.
    """

    #: Two statements about ONE entity that differ, so the seam must ask about the pair.
    LEASE = ("The lease says 1000.", "The lease now says 1200.")

    @classmethod
    def _capture(cls, monkeypatch, *, document: bool = False,
                 conversation: list[dict] | None = None,
                 extra_point: dict | None = None,
                 model_point_identity: tuple[str, str] | None = None,
                 model_supersede_pairs: list[dict] | None = None,
                 s4_empty_delta: bool = False,
                 model_batch_keys: dict | None = None):
        """One real `extract_session_v2` run; `(result, [text the rung was asked])`.

        ``document=True`` gives each turn its own ``doc_id`` — two documents in one
        conversation, which is the shape the ruling is about. ``extra_point`` is a third
        point the model emits that NO turn contains, so the batch has a multi-source set
        and an unanchorable item — the case whose warning has to reach the receipt.
        """
        import json as _json

        from tortoise import extractor_v2, llm_choice

        def turn(i: int, text: str) -> dict:
            row: dict[str, Any] = {"role": "user", "content": text}
            if document:
                row["doc_id"] = f"doc-{'ab'[i]}"
            return row

        turns = (conversation if conversation is not None else
                 [turn(0, cls.LEASE[0]), turn(1, cls.LEASE[1])])
        _points = [{"content": text, "pointKind": "statement",
                    "about_entities": ["the lease"], "quote": text}
                   for text in cls.LEASE]
        if model_point_identity is not None:
            #: ⛔ THE MODEL'S OWN KEY. `_OUTPUT_SCHEMA` accepts unknown keys and the
            #: stamper keeps an identity an item already states, so this is the shape a
            #: self-report takes on the shipped path (#16005 review). The KEY SPELLING is a
            #: parameter because the reader accepts three and the strip must cover all
            #: three — a one-spelling mutant stayed green in the first version of this arm.
            _key, _value = model_point_identity
            for _p in _points:
                _p[_key] = _value
        if extra_point:
            _points.append(extra_point)
        embed = {
            "entities": [{"name": "the lease", "kind": "core:workflow"}],
            "events": [],
            "points": _points,
            "operators": [], "chain_notes": [], "link_before_create": [],
            "relations": [],
        }
        if model_batch_keys:
            #: NOT `embed.update(...)`: an untyped `.update(`/`.query(`/`.delete(` receiver is
            #: counted by `tools/sdk_privatise.py`'s ratchet, and this one raised the untyped
            #: count by 1 (baseline 12043 -> 12044) which REDS the required `surface-guard`
            #: check. Spreading keeps the same semantics — `model_batch_keys` still wins.
            embed = {**embed, **model_batch_keys}
        if model_supersede_pairs is not None:
            #: ⛔ A MODEL-EMITTED TOP-LEVEL STATE-CHANGE CHANNEL. `supersede_pairs` is read by
            #: the WRITE leg (`_resolve_dispatch_supersessions` → `payload["supersessions"]`),
            #: it is not in `_OUTPUT_SCHEMA`, and unknown top-level keys are VALID — so the
            #: model could write CORRECTS records the `#14924` gate never saw (#16005 review).
            embed["supersede_pairs"] = model_supersede_pairs

        class _Model:
            route = "mock"

            def complete(self, *, system: str, user: str, max_tokens=None) -> str:
                #: ⛔ THE GAP REVIEWER ANSWERS THE EMPTY DELTA (its documented "no changes"
                #: answer). `merge_embed_lists` is then SKIPPED, so the model's own batch is
                #: what the write leg reads — the path on which a model-seeded top-level key
                #: reaches `_resolve_dispatch_supersessions` (#16005 review).
                if s4_empty_delta and "GAP REVIEWER" in system:
                    return "{}"
                if "STORY SUMMARIZER" in system:
                    return " ".join(cls.LEASE)
                if "ENTITY RESOLUTION" in system:
                    return _json.dumps({"resolutions": [], "new": ["the lease"]})
                return _json.dumps(embed)

        asked: list[str] = []

        def fake_as_escalate(model=None, *, model_id_override=None, stats=None):
            def escalate(item_id: str, text: str, offered) -> str | None:
                asked.append(text)
                return "replacement" if "replacement" in offered else None
            return escalate

        monkeypatch.setattr(llm_choice, "as_escalate", fake_as_escalate)
        # Local opt-ins must not open a real arbiter or embedding classifier.
        monkeypatch.delenv("TORTOISE_S2_DECISION_SEAM", raising=False)
        monkeypatch.delenv("TORTOISE_CLASSIFY_LATER", raising=False)
        # The shipped configuration: escalate UNSET (armed), the Jev decider OFF — the
        # one rung a capture really constructs, and the one under test.
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_JEV", raising=False)
        out = extractor_v2.extract_session_v2(_Model(), turns, session_id="s-15892")
        return out, asked

    def test_a_model_supplied_source_key_cannot_decide_the_write(self, monkeypatch) -> None:
        """⛔ A MODEL'S SELF-REPORT IS NOT ESTABLISHMENT — asserted on the WRITE.

        `complete_list`'s items are the extraction model's JSON, `_OUTPUT_SCHEMA` lets
        unknown keys ride through, and the stamper keeps any identity an item already
        states — so a model that emitted `doc_id` decided its own item's source, and the
        cross-document replacement the `#14924` ruling forbids landed through the guard
        that exists to refuse it. Measured before `_without_model_provenance` existed, on
        exactly this two-document capture: `stamps=[None, None]`, verdict `supersedes`,
        one `supersede_pairs` entry, and a CORRECTS record in the payload.

        The control right beside it is the same capture with `document=True` and NO model
        key: two documents still refuse (`contradiction`, no supersession), while a
        one-source capture still replaces (`test_one_session_…` above). So the fix cannot
        be read as "no replacement ever".
        """
        #: ⛔ AND THE ONE SPELLING IS SHARED, NOT COPIED. The strip that removes the model's
        #: keys and the reader that grades them are two modules; a fourth spelling
        #: read-but-not-stripped is the hole this whole commit closes (#16005 review).
        from tortoise import connection_dispatch as _cd_keys
        from tortoise.extractor_v2 import _PROVENANCE_KEYS
        assert tuple(_cd_keys._PROVENANCE_KEYS) == tuple(_PROVENANCE_KEYS), (
            "the reader and the strip disagree about which keys carry a source: "
            f"{_cd_keys._PROVENANCE_KEYS} vs {_PROVENANCE_KEYS}")

        #: ⛔ THE MODEL MAY NOT DECIDE A BELIEF-STATE WRITE EITHER. `supersede_pairs` is read
        #: by the WRITE leg, is not in `_OUTPUT_SCHEMA`, and an unknown top-level key is
        #: VALID — so a model that emitted one wrote CORRECTS records with its own `reason`,
        #: never touching the `#14924` gate, and the dispatch receipt stayed empty
        #: (#16005 review, measured). Asserted on the WRITE the capture would perform.
        #: `document=True` so the DISPATCH refuses its own replacement — any supersession in
        #: the payload is then the model's, which is the write under test.
        #: ⛔ AND THE BATCH'S OWN FACT IS NOT THE MODEL'S TO SUPPLY EITHER. `_multi_source`
        #: is written by the stamper; a model that supplied it flipped its own permissible
        #: CORRECTS into a fabricated NAND (#16005 review, measured) — a NAND for two
        #: same-source statements over-records a conflict, the expensive direction.
        out_ms, _ = self._capture(monkeypatch, model_batch_keys={"_multi_source": True})
        assert not out_ms["errors"], out_ms["errors"]
        assert out_ms["embed_list"].get("_multi_source") is False, (
            "the model's `_multi_source` reached the batch the dispatch grades; got "
            f"{out_ms['embed_list'].get('_multi_source')!r}")
        assert not [v for v in out_ms["connection_dispatch"]["nand"]
                    if v.get("verdict") == NLI_CONTRADICTION], (
            "a model-supplied batch fact fabricated a NAND on a one-source capture; got "
            f"{out_ms['connection_dispatch']['nand']}")
        assert len(out_ms["embed_list"].get("supersede_pairs") or ()) == 1, (
            "the one-source replacement this capture is entitled to did not land; got "
            f"{out_ms['embed_list'].get('supersede_pairs')!r}")

        #: …AND A QUOTE-LESS ITEM IS NOT PINNED BY ITS CONTENT ALONE. `content` is evidence
        #: for the turn the QUOTE matched, never an anchor of its own: measured before this
        #: was gated, a quote matching no turn but whose content was a substring of doc-A was
        #: stamped doc-a, and a cross-document replacement landed with no warning.
        out_ql, _ = self._capture(
            monkeypatch, document=True,
            extra_point={"content": "says 1000", "pointKind": "statement",
                         "about_entities": ["the lease"]})
        stray = [p for p in out_ql["embed_list"]["points"]
                 if p.get("content") == "says 1000"]
        assert stray and stray[0].get("source_ref") in (None, ""), (
            "a quote-less item was pinned to a source by its CONTENT alone; got "
            f"{stray}")
        assert list(out_ql["embed_list"].get("supersede_pairs") or ()) == [], (
            "a content-only pin let a cross-document replacement land; got "
            f"{out_ql['embed_list'].get('supersede_pairs')!r}")

        out_sup, _ = self._capture(monkeypatch, document=True, s4_empty_delta=True,
                                   model_supersede_pairs=[{
            "superseded_content": self.LEASE[0],
            "supersedes_by_content": self.LEASE[1],
            "reason": "the model says so"}])
        assert not out_sup["errors"], out_sup["errors"]
        assert list((out_sup.get("payload") or {}).get("supersessions") or ()) == [], (
            "a model-emitted `supersede_pairs` wrote a CORRECTS record the provenance gate "
            f"never saw; got {(out_sup.get('payload') or {}).get('supersessions')!r}")
        assert not (out_sup["embed_list"].get("supersede_pairs")), (
            "the model's state-change channel survived into the batch the write leg reads")

        for key in _PROVENANCE_KEYS:
            out, _ = self._capture(monkeypatch, document=True,
                                   model_point_identity=(key, "doc-a"))
            assert not out["errors"], out["errors"]
            #: The identity on each item must be the TURN's — `source_ref` is the stamper's
            #: own output key, so "absent" is the wrong test for it; the model's VALUE must
            #: not be what the dispatcher grades.
            stamped_ids = [p.get("source_ref") for p in out["embed_list"]["points"]]
            assert stamped_ids == ["doc-a", "doc-b"], (
                f"the model's `{key}` reached the batch — the identity comes from the "
                f"TURN, so the two documents must stay apart; got {stamped_ids}")
            verdict = out["connection_dispatch"]["nand"][0]
            assert verdict["verdict"] == NLI_CONTRADICTION, (key, verdict)
            assert verdict.get("provenance_downgraded") is True, (key, verdict)
            assert list(out["embed_list"].get("supersede_pairs") or ()) == [], (
                f"a model-emitted `{key}` decided a cross-document replacement — the write "
                "#14924 forbids, through the guard that exists to refuse it; got "
                f"{out['embed_list'].get('supersede_pairs')!r}")
            assert list((out.get("payload") or {}).get("supersessions") or ()) == [], (
                f"the CORRECTS record landed behind the refused NAND; got "
                f"{(out.get('payload') or {}).get('supersessions')!r}")
            #: AND THE CALLER-FACING RECEIPT MUST CARRY THE DOCUMENTED KEY. The rebuild in
            #: `extract_session_v2` dropped `supersede_pairs`, so following the
            #: `dispatch_connections` docstring raised KeyError — on the SUCCESS path too
            #: (#16005 review).
            assert out["connection_dispatch"]["supersede_pairs"] == [], (
                "the rebuilt dispatch receipt lost a key its own docstring documents")

    def test_one_session_stamps_its_session_and_its_replacement_lands(
            self, monkeypatch) -> None:
        out, asked = self._capture(monkeypatch)
        assert not out["errors"], out["errors"]

        assert {p["source_ref"] for p in out["embed_list"]["points"]} == {
            "session:s-15892"}, out["embed_list"]["points"]
        assert any("SAME standing source/conversation." in a for a in asked), (
            "the seam was never told these two sides share a source — the identity did "
            f"not reach the batch; asked: {[a[-80:] for a in asked]}")

        verdict = out["connection_dispatch"]["nand"][0]
        assert verdict["verdict"] == NLI_SUPERSEDE, verdict
        assert verdict.get("provenance_downgraded") is not True, verdict
        assert len(out["embed_list"].get("supersede_pairs") or ()) == 1, (
            "a one-source replacement must still land — the arm exists to permit exactly "
            f"this write; got {out['embed_list'].get('supersede_pairs')!r}")

        assert all("source_ref" not in p for p in out["s2_embed"]["points"]), (
            "the stamping MUTATED S2's own list: `s2_embed` is the pre-stage-4 record the "
            "capture witness reads, so a stage-3 key written there reports the dispatch's "
            f"work as S2's; got {out['s2_embed']['points']}")
        assert {p["source_ref"] for p in out["payload"]["points"]} == {"session.md"}, (
            "the Layer-1 write payload's own stamp is a SEPARATE mechanism (the document "
            "link) and must not be re-pointed by the dispatch's episode identity; got "
            f"{[p.get('source_ref') for p in out['payload']['points']]}")

    @pytest.mark.parametrize("origin", ["labelled turns", "verified bytes"])
    def test_two_documents_never_replace_each_other(self, monkeypatch, tmp_path, origin) -> None:
        """#16006: verify source identity survives spool delivery, including same-named files."""
        from tortoise import capture_spool as spool
        from tortoise import document_ingest
        from tortoise.source_identity import SourceKey, compute_content_hash

        monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(tmp_path / "receipts"))
        ids = ["src_aaaaaaaaaaaaaaaa", "src_bbbbbbbbbbbbbbbb"]
        turns = []
        for text, identity in zip(self.LEASE, ids, strict=True):
            if origin == "labelled turns":
                turns.append({"role": "user", "content": text, "doc_id": f"doc-{'ab'[len(turns)]}"})
            else:
                raw = f"<html><body><p>{text}</p></body></html>".encode()
                source = SourceKey(id=identity, url=f"corpus://{len(turns)}/lease.html",
                                   exists=True)
                turn = document_ingest.source_turn_from_document(
                    source, raw, compute_content_hash(raw), filename="lease.html")
                assert turn == {"role": "user", "content": text, "source_id": identity}
                turns.append(turn)

        attempts = []

        def receive(payload):
            attempts.append(payload["conversation"])
            if len(attempts) == 1:
                return spool.PostOutcome(ok=False, status=503)
            return spool.PostOutcome(ok=True, status=200)

        snapshot = spool.Snapshot("s-15892", turns, source="session", machine_id="m" * 64)
        spool.write_spool_entry(tmp_path, snapshot)
        assert spool.flush_spool(tmp_path, receive, now=1).deferred == 1
        retry = spool.read_spool_meta(tmp_path, snapshot.session_id)["next_attempt_at_ms"]
        assert spool.flush_spool(tmp_path, receive, now=retry).filed == 1
        out, asked = self._capture(monkeypatch, conversation=attempts[1])
        assert not out["errors"], out["errors"]

        expected_refs = ["doc-a", "doc-b"] if origin == "labelled turns" else ids
        assert [p["source_ref"] for p in out["embed_list"]["points"]] == (
            expected_refs), out["embed_list"]["points"]
        assert any("DIFFERENT authors/sources" in a for a in asked), (
            "a two-document pair must be told the `#14924` ruling — this is the sentence "
            f"an unlabelled batch never got; asked: {[a[-80:] for a in asked]}")

        verdict = out["connection_dispatch"]["nand"][0]
        assert verdict["verdict"] == NLI_CONTRADICTION, (
            "one party cannot update another party's claim: a `replacement` across two "
            f"documents must be recorded as a CONFLICT; got {verdict['verdict']!r}")
        assert verdict.get("provenance_downgraded") is True, verdict
        assert not (out["embed_list"].get("supersede_pairs") or ()), (
            "a cross-document supersession was recorded — the write the ruling forbids; "
            f"got {out['embed_list'].get('supersede_pairs')!r}")
        assert any(o.get("op_type") == "NAND"
                   for o in out["embed_list"]["operators"]), out["embed_list"]["operators"]
        assert any(o.get("op_type") == "NAND"
                   for o in out["payload"]["operators"]), (
            "the downgraded pair must still reach the WRITE as a NAND, or the conflict is "
            "decided and then discarded")

    def test_an_anchoring_warning_reaches_the_receipt(self, monkeypatch) -> None:
        """⛔ THE SINK IS WIRED, not merely accepted.

        The stamper's warnings are relayed into `connection_dispatch["warnings"]`, and
        that dict is REBOUND in the dispatch arm — the same shape that silently discarded
        an arming warning twice before (#15633). So the record is asserted on the RESULT,
        through a real capture whose model emits a point no turn contains: in a
        two-document batch that item cannot be anchored, and it must stay unstated rather
        than be pinned to either document.
        """
        #: A QUOTE-LESS claim is legitimate on the shipped path
        #: (`admission.verify_quote_in_source` keeps it as `missing_quote`), and in a
        #: two-document batch it cannot be anchored — the case whose warning the receipt
        #: must carry.
        out, _ = self._capture(monkeypatch, document=True, extra_point={
            "content": "A synthesised claim with no quote.", "pointKind": "statement",
            "about_entities": ["the lease"]})
        assert not out["errors"], out["errors"]

        _stray = [p for p in out["embed_list"]["points"]
                  if p.get("content") == "A synthesised claim with no quote."]
        assert _stray and "source_ref" not in _stray[0], (
            "an unanchorable item in a multi-source batch must stay unstated, not be "
            f"pinned to one of the documents; got {_stray}")
        warns = list((out.get("connection_dispatch") or {}).get("warnings") or ())
        assert any("could not be anchored" in w for w in warns), (
            "the anchoring decision never reached the receipt — the warnings sink is not "
            f"wired; warnings were {warns}")

    def test_an_ambiguous_quote_does_not_let_a_cross_document_replacement_land(self) -> None:
        """⛔ THE WHOLE POINT OF THE AMBIGUITY ARM: the WRITE is refused, not just the stamp.

        Two documents whose turns contain the SAME sentence make one item's quote match
        BOTH sources, so the stamper leaves it unstated. That is only a fix if the
        dispatch then refuses the replacement: an unstated side is ABSENCE, and reading
        absence as sameness is the both-unstated arm of `_same_source`. Measured before the
        `multi_source` arm existed: stamps `[None, None]`, verdict `supersedes`, one
        `supersede_pairs` entry — the cross-document write the `#14924` ruling forbids,
        landing through the guard that exists to refuse it.

        The second half is the control that keeps the gate from over-blocking: a DEFAULT
        capture (plain `{"role", "content"}` turns, one source) must still replace, or
        every single-session update would turn into a fabricated conflict.
        """
        from tortoise import extractor_v2 as v2

        def batch(quotes: list[str]) -> dict:
            return {
                "points": [{"content": f"claim {i}", "quote": q,
                            "about_entities": ["the lease"]}
                           for i, q in enumerate(quotes)],
                "events": [], "entities": [{"name": "the lease", "kind": ""}],
                "operators": [], "relations": [],
            }

        _same = "The lease is annual."
        two_docs = v2._edus_from_conversation([
            {"role": "user", "content": _same, "doc_id": "docA"},
            {"role": "user", "content": _same, "doc_id": "docB"},
        ])
        stamped = v2.stamp_batch_source_identity(
            batch([_same, _same]), two_docs, session_id="S1")
        assert [p.get("source_ref") for p in stamped["points"]] == [None, None], stamped

        out = dispatch_connections(stamped, escalate=stub_label("replacement"))
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION, out["nand"][0]
        assert out["nand"][0].get("provenance_downgraded") is True, out["nand"][0]
        assert "NEITHER side states a source" in out["nand"][0]["evidence"], (
            "the receipt must say the provenance is UNDETERMINED, not that the two sides "
            f"are different sources; got {out['nand'][0]['evidence']}")
        assert "DIFFERENT sources" not in out["nand"][0]["evidence"], (
            "neither side states a source, so \"DIFFERENT sources\" is a fact this pair "
            f"does not carry; got {out['nand'][0]['evidence']}")
        assert out["supersede_pairs"] == [], (
            "an ambiguous quote pinned nothing, and the pair was then read as ONE source, "
            f"so a cross-document replacement landed; got {out['supersede_pairs']}")

        # ── the control: ONE source still replaces (`session:<id>` on both sides).
        one_doc = v2._edus_from_conversation([
            {"role": "user", "content": "The lease says 1000."},
            {"role": "user", "content": "The lease now says 1200."},
        ])
        stamped_one = v2.stamp_batch_source_identity(
            batch(["The lease says 1000.", "The lease now says 1200."]), one_doc,
            session_id="S1")
        assert [p.get("source_ref") for p in stamped_one["points"]] == [
            "session:S1", "session:S1"], stamped_one
        ok = dispatch_connections(stamped_one, escalate=stub_label("replacement"))
        assert ok["nand"][0]["verdict"] == NLI_SUPERSEDE, ok["nand"][0]
        assert len(ok["supersede_pairs"]) == 1, ok["supersede_pairs"]

        # ── the SECOND control, and the one a blanket gate would break: a multi-source
        # batch whose pair BOTH anchors to the SAME source must still replace. A future
        # `if multi_source: return False` at the top of `_same_source` would pass every
        # other arm here while killing every legitimate same-document update.
        _docA_only = "The lease is annual."
        docs = v2._edus_from_conversation([
            {"role": "user", "content": _docA_only, "doc_id": "docA"},
            {"role": "user", "content": "The deposit is two months.", "doc_id": "docB"},
        ])
        same_doc = v2.stamp_batch_source_identity(
            batch([_docA_only, _docA_only]), docs, session_id="S1")
        assert same_doc["_multi_source"] is True, same_doc
        assert [p.get("source_ref") for p in same_doc["points"]] == ["docA", "docA"], same_doc
        same = dispatch_connections(same_doc, escalate=stub_label("replacement"))
        assert same["nand"][0]["verdict"] == NLI_SUPERSEDE, same["nand"][0]
        assert len(same["supersede_pairs"]) == 1, same["supersede_pairs"]

        # ── and the FACT READER must honoured all THREE provenance spellings: a
        # hand-built (never-stamped) batch that states `doc_id` on one row and `source_id`
        # on another is multi-source, so its two UNSTATED rows must not replace each
        # other. Reading only `source_ref` here was the fail-open this rule closes, one
        # key spelling away (#16005 review).
        spelled = {
            "points": [
                {"content": "stated a", "doc_id": "docA", "about_entities": ["the lease"]},
                {"content": "stated b", "source_id": "docB", "about_entities": ["the lease"]},
                {"content": "unstated a", "quote": "irrelevant one",
                 "about_entities": ["the lease"]},
                {"content": "unstated b", "quote": "irrelevant two",
                 "about_entities": ["the lease"]},
            ],
            "events": [], "entities": [{"name": "the lease", "kind": ""}],
            "operators": [], "relations": [],
        }
        mixed = dispatch_connections(spelled, escalate=stub_label("replacement"))
        #: ⛔ NAME THE PAIR THIS ARM PROTECTS. `supersede_pairs == []` is also true when no
        #: candidate pair was formed at all, so a candidate builder that stopped producing
        #: the unstated↔unstated pair would leave this arm green over an unexamined batch —
        #: the vacuity class this PR exists to remove (#16005 review).
        assert any("NEITHER side states a source" in (v.get("evidence") or "")
                   for v in mixed["nand"]), (
            f"no unstated pair reached the provenance gate: {mixed['nand']}")
        #: ⛔ …AND THE ONE-SIDED RECEIPT IS PINNED TOO. The previous round's claim that
        #: "the new assertion pins the wording, so neither claim can silently return" was
        #: true for the both-unstated arm only: reverting the one-sided branch to the
        #: generic "DIFFERENT sources" text left the suite green (#16005 review, round 3).
        #: The `mixed` batch below is the construction that reaches it — one row states a
        #: `doc_id`, its partner states nothing.
        assert any("ONE side states no source" in (v.get("evidence") or "")
                   for v in mixed["nand"]), (
            f"the one-sided refusal receipt is not pinned by any arm: {mixed['nand']}")
        assert not any("DIFFERENT sources" in (v.get("evidence") or "")
                       for v in mixed["nand"] if "ONE side" in (v.get("evidence") or "")), (
            "a one-sided pair was told it states a difference it does not carry")
        assert mixed["supersede_pairs"] == [], (
            "a batch that spells its two sources as `doc_id`/`source_id` was read as "
            f"single-source, so its unstated pair replaced; got {mixed['supersede_pairs']}")

        # ── ⛔ RE-STAMPING MUST NOT LAUNDER THE BATCH BACK TO SINGLE-SOURCE. Stamping
        # this function's own output recomputed the source set from `edus` (empty on the
        # second pass), inherited the session source onto the items that had deliberately
        # been left UNSTATED, and handed the dispatcher two identical stamps — the
        # cross-document replacement, through the fail-safe.
        restamped = v2.stamp_batch_source_identity(
            stamped, [], session_id="S1")
        assert restamped["_multi_source"] is True, restamped.get("_multi_source")
        assert [p.get("source_ref") for p in restamped["points"]] == [None, None], (
            f"a re-stamp inherited a source onto unstated items; got {restamped['points']}")
        again = dispatch_connections(restamped, escalate=stub_label("replacement"))
        assert again["supersede_pairs"] == [], again["supersede_pairs"]

        # ── and the FACT survives `merge_embed_lists` (ORed), so a merge-then-dispatch
        # caller cannot lose it and silently reopen the hole.
        assert v2.merge_embed_lists(stamped, {})["_multi_source"] is True
        assert v2.merge_embed_lists({}, stamped)["_multi_source"] is True
        assert v2.merge_embed_lists({"_multi_source": True},
                                    {"_multi_source": False})["_multi_source"] is True

        # ── ⛔ THE ANCHOR'S FOLDING IS THE RULE'S LOAD-BEARING HALF, and nothing pinned
        #: it: the ambiguity rule only recognises "the same sentence in two documents"
        #: because both sides are folded ONCE, so a one-line regression in
        #: `_normalise_anchor_text` (`strip()` only) re-anchors the second document's quote
        #: to the first and lets the cross-document replacement land. Measured on that
        #: mutation: `stamps=['docA','docA']`, verdict `supersedes`, one `supersede_pairs`
        #: entry — with the whole suite still green. So the case/whitespace difference is
        #: asserted through the OUTCOME it protects, not as a unit test of the helper.
        recased_docs = v2._edus_from_conversation([
            {"role": "user", "content": "The lease is annual.", "doc_id": "docA"},
            {"role": "user", "content": "the  lease is ANNUAL.", "doc_id": "docB"},
        ])
        recased_warnings: list[str] = []
        recased = v2.stamp_batch_source_identity(
            batch(["The lease is annual.", "The lease is annual."]), recased_docs,
            session_id="S1", warnings=recased_warnings)
        assert [p.get("source_ref") for p in recased["points"]] == [None, None], (
            "a quote differing from two sources only by case/whitespace was pinned to the "
            f"first match; got {recased['points']}")
        assert any("appears in 2 sources" in w for w in recased_warnings), recased_warnings
        assert dispatch_connections(
            recased, escalate=stub_label("replacement"))["supersede_pairs"] == [], (
            "a re-cased shared sentence stopped being ambiguous, so the cross-document "
            "replacement landed")

        # ── ⛔ AND THE `quote` ALONE MUST NOT DECIDE THE ANCHOR — it is a MODEL-emitted
        #: field. Anchoring on it by itself let the model pick its item's source: measured,
        #: two `doc_id`-labelled turns with an item whose CONTENT is document B's claim but
        #: whose `quote` is document A's sentence stamped `doc-a` WITH NO WARNING, and the
        #: cross-document replacement landed — the same fail-open as before the provenance
        #: strip, with no unusual key involved (a misaligned model, not an attacker). The
        #: content is now matched alongside the quote, and the union can only GROW the match
        #: set, so a disagreement becomes AMBIGUOUS (unstated) rather than a different
        #: source: the `#14924` fail-safe direction, and the residual `#16040` recorded.
        _port = "The lease is governed by Portuguese law."
        _spa = "The lease is governed by Spanish law."
        misquote_docs = v2._edus_from_conversation([
            {"role": "user", "content": _port, "doc_id": "doc-a"},
            {"role": "user", "content": _spa, "doc_id": "doc-b"},
        ])

        def _two_points(second_quote: str) -> dict:
            return {"points": [{"content": _port, "quote": _port,
                                "about_entities": ["the lease"]},
                               {"content": _spa, "quote": second_quote,
                                "about_entities": ["the lease"]}],
                    "events": [], "entities": [{"name": "the lease", "kind": ""}],
                    "operators": [], "relations": []}

        #: The CONTROL — each item quotes its own document — must keep its two stamps, or
        #: the fix would be "stop anchoring at all".
        control = v2.stamp_batch_source_identity(
            _two_points(_spa), misquote_docs, session_id="S1")
        assert [p.get("source_ref") for p in control["points"]] == ["doc-a", "doc-b"], (
            f"the honest control lost its anchors: {control['points']}")
        #: The MIS-QUOTE: document B's claim carrying document A's sentence as its quote.
        misquote_warnings: list[str] = []
        misquoted = v2.stamp_batch_source_identity(
            _two_points(_port), misquote_docs, session_id="S1",
            warnings=misquote_warnings)
        assert [p.get("source_ref") for p in misquoted["points"]] == ["doc-a", None], (
            "a mis-quote pinned document B's claim to document A — the anchor read only "
            f"the model's `quote`: {misquoted['points']}")
        assert any("appears in 2 sources" in w for w in misquote_warnings), (
            f"the ambiguity was not reported: {misquote_warnings}")
        assert dispatch_connections(
            misquoted, escalate=stub_label("replacement"))["supersede_pairs"] == [], (
            "a mis-quoted pair still landed the cross-document replacement")

        # ── ⛔ …BUT A SHARED PHRASE MUST NOT DISCARD A UNIQUE QUOTE. A blanket union threw
        #: away a RESOLVABLE anchor whenever the item's content held a phrase another
        #: document also contains — shared boilerplate, a quoted clause, standard terms,
        #: i.e. ordinary material in the legal/policy corpora this engine targets. Measured
        #: on two contracts sharing one clause: the doc-A point whose quote is doc-A's unique
        #: clause went `['doc-a','doc-a'] → ['doc-a', None]`, and the dispatch then recorded
        #: a NAND between two statements of the SAME document (#16005 review). The quote's
        #: match set is kept when it is a SUBSET of the content's, so the narrower evidence
        #: wins and the mis-quote case still becomes unstated.
        _boiler = "The parties agree to the terms set out in Schedule 1."
        boiler_docs = v2._edus_from_conversation([
            {"role": "user", "content": _port + " " + _boiler, "doc_id": "doc-a"},
            {"role": "user", "content": _spa + " " + _boiler, "doc_id": "doc-b"},
        ])
        subset = v2.stamp_batch_source_identity({
            "points": [{"content": _boiler, "quote": _port,
                        "about_entities": ["the lease"]}],
            "events": [],
        }, boiler_docs, session_id="S1")
        assert subset["points"][0].get("source_ref") == "doc-a", (
            "a unique quote was discarded because the content held a clause BOTH documents "
            f"share, so a resolvable anchor became unstated: {subset['points']}")

        # ── and the HINT must not tell the model what the gate refuses: the both-unstated
        # sentence in a multi-source batch is not "treat them as one conversation".
        hint = _provenance_line({"content": "a", "about_entities": ["the lease"]},
                                {"content": "b", "about_entities": ["the lease"]},
                                {"multi_source": True})
        assert "one conversation" not in hint, hint
        assert "more than one" in hint, hint
        #: ⛔ AND THE HINT MUST NOT NAME THE RECORD LABEL. `contradiction` WRITES a NAND, so
        #: telling the model the refusal is "recorded as a contradiction" invites a NAND
        #: between two statements nobody asserted to be in conflict — the fabrication
        #: direction, and it protects nothing (a `replacement` answer reaches the same
        #: refusal). Which label the gate records is the gate's decision (#16005 review).
        assert "recorded as a contradiction" not in hint, hint

        # ── ⛔ THE HINT AND THE RECEIPT NAME THE SAME CASE. For ONE stated side the pair
        # does not carry "different sources" — the other row carries nothing — so the
        # hint must say what the receipt says. Measured before the fix: stamps
        # `['docA', None]` were told "DIFFERENT authors/sources: never replacement" while
        # the receipt said "ONE side states no source" (#16005 review).
        one_sided = {"content": "a", "source_ref": "docA"}
        unstated = {"content": "b"}
        one_sided_hint = _provenance_line(one_sided, unstated, {"multi_source": True})
        assert "no source" in one_sided_hint and "DIFFERENT" not in one_sided_hint, (
            f"a one-sided pair was told it states a difference it does not carry: {one_sided_hint}")
        #: ⛔ …AND IT KEEPS THE RULING'S BOUNDARY. `_CROSS_SOURCE_PROVENANCE` carries the
        #: classification the `#14924` audit measured a model into violating, and an
        #: "unattributed" side is exactly what a one-sided pair is — so the sentence that
        #: names `neutral` for that class must survive the split, or the fix for the false
        #: premise trades it for a fabricated NAND (`contradiction` writes one).
        assert "`neutral`" in one_sided_hint, (
            f"the one-sided hint dropped the ruling's class boundary: {one_sided_hint}")
        #: …and the BOTH-stated control still gets the ruling's sentence verbatim, so the
        #: fix cannot be "stop telling the model about provenance at all".
        assert "DIFFERENT" in _provenance_line(
            {"content": "a", "source_ref": "docA"},
            {"content": "b", "source_ref": "docB"}, {}), "the cross-source arm lost its text"

        # ── ⛔ A RECEIPT MUST NOT MISCALL THE DIFFERENCE THE SCOPE STATES. `same_author is
        #: False` refuses before `_same_source` compares sources, so two rows sharing ONE
        #: source reach the "both stated" branch — where claiming "DIFFERENT sources" is
        #: false: the sources are equal and the AUTHOR differs (#16005 review).
        from tortoise import connection_dispatch as cd
        same_src_batch = {
            "points": [
                {"content": "the lease is annual", "source_ref": "capture",
                 "about_entities": ["the lease"]},
                {"content": "the lease is monthly", "source_ref": "capture",
                 "about_entities": ["the lease"]},
            ],
            "events": [], "entities": [{"name": "the lease", "kind": ""}],
            "operators": [], "relations": [], "_multi_source": False,
        }
        #: Build the scope through the module's OWN candidate builder, so this arm cannot
        #: pass on a hand-written scope shape the consumer would never produce.
        scopes = cd.nand_candidates(same_src_batch, same_src_batch["entities"],
                                    constraints=None)
        assert scopes, "the candidate builder produced no scope to grade"
        for scope in scopes:
            scope["same_author"] = False   # the difference the SCOPE states
        verdicts, _stats = cd.triage_pairs(scopes, escalate=stub_label("replacement"),
                                           multi_source=False)
        rec = next(v for v in verdicts if isinstance(v, dict) and "verdict" in v)
        assert rec["verdict"] == NLI_CONTRADICTION, rec
        assert rec["evidence"].count("DIFFERENT sources") == 0, (
            "both rows state the SAME source, so the receipt must name the AUTHOR "
            f"difference and not a source difference; got {rec['evidence']}")

        # ── ⛔ THE GATE AND THE HINT READ THE SAME THREE KEYS THE BATCH FACT DOES. A
        #: direct `triage_pairs` caller (it is in `__all__`) whose rows spell the identity
        #: `doc_id` / `source_id` used to grade SINGLE-source here while
        #: `_names_more_than_one_source` read all three — so the one-sided pair was allowed
        #: to replace and the hint told the model the sides were one conversation, the
        #: `#14924` fail-open one spelling away from the fix made one function over
        #: (#16005 review). Asserted on the WRITE through a real scope whose rows are
        #: re-spelled, plus the two readings the gate is built from.
        assert cd._same_source({"doc_id": "capture"}, {}, {"multi_source": False}) is False, (
            "a `doc_id`-spelled one-sided pair was graded same-source")
        assert cd._same_source({"source_id": "d"}, {"doc_id": "d"}, {}) is True, (
            "two spellings of the SAME identity must grade same-source")
        assert "no source" in cd._provenance_line({"doc_id": "d"}, {}, {}), (
            "the hint read one key while the gate read three")
        respelled = cd.nand_candidates(same_src_batch, same_src_batch["entities"],
                                       constraints=None)
        for scope in respelled:
            rows = scope.get("assertions") or []
            assert len(rows) >= 2, rows
            for row in rows[1:]:
                row.pop("source_ref", None)          # ONE side states nothing
            rows[0]["doc_id"] = rows[0].pop("source_ref")
        respelled_verdicts, _ = cd.triage_pairs(
            respelled, escalate=stub_label("replacement"), multi_source=False)
        assert respelled_verdicts[0]["verdict"] == NLI_CONTRADICTION, respelled_verdicts[0]
        assert "ONE side states no source" in respelled_verdicts[0]["evidence"], (
            f"the `doc_id` spelling slipped past the one-sided gate: "
            f"{respelled_verdicts[0]['evidence']}")

        # ── ⛔ …AND THE ONE-SHOT RULE HOLDS FOR `scopes` TOO, NOT JUST FOR THE BATCH.
        #: `triage_pairs` derives the batch's `multi_source` fact by walking every scope
        #: and THEN triages them, so a one-shot `scopes` was drained by the derivation and
        #: the triage loop graded nothing: measured, one scope gave 1 verdict as a list and
        #: 0 as a generator, with `pairs: 0` and no warning — this PR's own silent-loss
        #: class, in a public function (`__all__`). ⛔ `multi_source` is DELIBERATELY left to
        #: its DEFAULT here: passing it explicitly skips the derivation below, so the
        #: generator is read by the triage loop alone and the arm would pass over the very
        #: defect it exists for — measured: with `multi_source=False` the unfixed code
        #: returns 1 verdict and the arm is green (vacuous); with the default it returns 0.
        #: Asserted as BEHAVIOUR (same verdicts), not as an implementation detail.
        from_list = cd.triage_pairs(list(scopes), escalate=stub_label("replacement"))
        from_gen = cd.triage_pairs((s for s in scopes), escalate=stub_label("replacement"))
        assert len(from_list[0]) > 0, from_list[0]
        assert len(from_gen[0]) == len(from_list[0]), (
            "a one-shot `scopes` was drained by the `multi_source` derivation, so the "
            f"triage loop graded nothing: list={len(from_list[0])} "
            f"generator={len(from_gen[0])} verdicts")
        assert from_gen[1]["pairs"] == from_list[1]["pairs"], (
            f"generator and list disagree on pairs: {from_gen[1]} vs {from_list[1]}")

        # ── ⛔ …AND THE PER-SCOPE `assertions` ARE THE SAME LOSS ONE LEVEL DOWN. The same
        #: derivation reads each scope's `assertions` before the triage loop reads them, so
        #: a one-shot there was drained by the derivation: measured on three rows — 3 pairs
        #: as a list, 0 as a generator, with `pairs_truncated: 0` and no warning. Asserted
        #: on the `pairs` count the caller reads, since that is what a withheld verdict set
        #: is reported through.
        one_shot_scopes = [dict(s) for s in scopes]
        for _scope in one_shot_scopes:
            _scope["assertions"] = (_a for _a in _scope["assertions"])
        drained_verdicts, drained_stats = cd.triage_pairs(
            one_shot_scopes, escalate=stub_label("replacement"))
        assert drained_stats["pairs"] > 0, (
            "a one-shot `assertions` was drained by the `multi_source` derivation, so the "
            f"triage loop graded nothing: {drained_stats}")
        assert len(drained_verdicts) == len(from_list[0]), (
            f"one-shot assertions changed the verdicts: {len(drained_verdicts)} vs "
            f"{len(from_list[0])}")

        # ── ⛔ A ONE-SHOT ITERABLE MUST NOT BUY A CLEAN RECEIPT OVER AN UNEXAMINED BATCH.
        #: `dispatch_connections` walks `points`/`events` once per family and again for the
        #: NAND stage, so a generator was exhausted by the first reader: the SAME rows gave
        #: six NAND verdicts as a list and `nand: []` as a generator, with no warning
        #: (#16005 review). Assert the WRITE the caller sees — the verdict set must not
        #: depend on the container type.
        gen_rows = [{"content": f"the lease is {v}", "quote": f"the lease is {v}",
                     "about_entities": ["the lease"]}
                    for v in ("annual", "monthly", "weekly")]
        list_batch = {"points": list(gen_rows), "events": [],
                      "entities": [{"name": "the lease", "kind": ""}],
                      "operators": [], "relations": [], "_multi_source": False}
        rows_gen = (row for row in gen_rows)
        gen_batch = {**list_batch, "points": rows_gen}
        from_list = dispatch_connections(list_batch, escalate=stub_label("contradiction"))
        from_gen = dispatch_connections(gen_batch, escalate=stub_label("contradiction"))
        assert len(from_list["nand"]) > 0, from_list["nand"]
        assert len(from_gen["nand"]) == len(from_list["nand"]), (
            "a one-shot `points` iterable was consumed by the first reader, so the NAND "
            f"stage saw an empty batch: list={len(from_list['nand'])} "
            f"generator={len(from_gen['nand'])} verdicts")
        #: …and the caller's own mapping is the caller's: the batch is copied, not rewritten.
        assert gen_batch["points"] is rows_gen, (
            "dispatch_connections materialised INTO the caller's batch instead of a copy")

        # ── ⛔ A ONE-SHOT `relations` WAS THE SAME LOSS ONE SECTION OVER. `_existing_edges`
        #: reads it from BOTH dispatch arms (`_dispatch_part_of`, then `_dispatch_declared`),
        #: and `emitted` is what stops an edge the narrative already stated being
        #: re-proposed — so a generator left the SECOND arm reading an empty set. Measured
        #: before the fix: same edge set gave `{('a','b','related')}` on the first read and
        #: `set()` on the second. Asserted as the behaviour that matters (the edge set a
        #: reader sees must not depend on the container), NOT as a key of the receipt: no
        #: in-tree caller passes a one-shot here today, so there is no receipt difference to
        #: pin — the guarantee is that there cannot become one.
        rel_rows = [{"src": "Acme", "dst": "Beta", "predicate": "related"}]
        rel_list = cd._existing_edges({"relations": list(rel_rows)})
        rel_batch = cd._materialised_sections({"relations": (r for r in rel_rows)})
        #: ONE assertion, read TWICE: the first read is the discriminator (before the fix the
        #: one-shot was unmaterialised, so this returned `set()`), the second is the property
        #: `emitted` actually relies on — the same set in BOTH dispatch arms. Two separate
        #: statements of the same expression would be the redundant shape a review round
        #: already flagged here (#16005 review).
        _first = cd._existing_edges(rel_batch)
        _second = cd._existing_edges(rel_batch)
        assert _first == _second == rel_list and rel_list, (
            "a one-shot `relations` was not materialised (or the edge set is not stable "
            f"across reads, which `emitted` relies on): {_first} then {_second} vs {rel_list}")

        # ── ⛔ A ONE-SHOT `entities` WAS THE SAME LOSS ONE SECTION OVER. The shared
        #: assessment reads the batch's entities from BOTH the containment proofs and the
        #: declared/scoped passage, so one generator left the second reader an empty set:
        #: the same sentence gave two edges as a list and one as a generator, with no
        #: warning. Asserted as the WRITE the caller sees, not as a receipt key.
        ent_rows = [{"name": "Basic", "kind": "product-strategy:product"},
                    {"name": "Audit Logs", "kind": "product-strategy:feature"},
                    {"name": "Login Feature", "kind": "product-strategy:feature"}]
        ent_text = "Basic includes Audit Logs and Login Feature."
        ent_batch = {
            "entities": list(ent_rows),
            "points": [{"content": ent_text, "quote": ent_text,
                        "about_entities": [e["name"] for e in ent_rows]}],
            "events": [], "operators": [], "relations": [],
        }
        ent_list = dispatch_connections(ent_batch)
        ent_gen = dispatch_connections({**ent_batch, "entities": (e for e in ent_rows)})
        edges_list = {(r["src"], r["dst"]) for r in ent_list["relations"]}
        edges_gen = {(r["src"], r["dst"]) for r in ent_gen["relations"]}
        assert len(edges_list) == 2, edges_list
        assert edges_gen == edges_list, (
            "a one-shot `entities` iterable was consumed by the first reader: "
            f"list={edges_list} generator={edges_gen}")

        # ── ⛔ AND MATERIALISING MUST NOT BREAK THE "NEVER RAISES" CONTRACT. The batch is
        #: materialised BEFORE the first reader, and that call sat outside every `try`, so a
        #: section whose ITERATION raised escaped a function whose own docstring promises
        #: "Never raises: a dispatch failure must not lose a capture": measured, a `points`
        #: generator that yielded once and then raised `RuntimeError` propagated to the
        #: caller, and `points: 42` raised `TypeError` — where a dead driver used to degrade
        #: to "no connection was proposed" with the capture intact. Asserted as the OUTCOME
        #: the docstring promises (a receipt with a warning, no exception), for the two
        #: shapes that reach it.
        def _raising():
            yield {"content": "the lease is annual", "about_entities": ["the lease"]}
            raise RuntimeError("driver gone")

        guarded_base = {"events": [], "entities": [{"name": "the lease", "kind": ""}],
                        "operators": [], "relations": [], "_multi_source": False}
        for label, section in (("a section whose iteration raises", _raising()),
                               ("a malformed section", 42)):
            out = dispatch_connections({**guarded_base, "points": section},
                                       escalate=stub_label("contradiction"))
            assert out["nand"] == [] and out["relations"] == [], (
                f"{label} produced a receipt over a batch that could not be read: {out}")
            assert any("could not be read" in w for w in out["warnings"]), (
                f"{label} did not report itself in warnings: {out['warnings']}")

        # ── ⛔ AND A GUARDED MATERIALISATION MUST NAME THE SECTION IT COULD NOT READ, and
        #: return the shape the docstring documents: the three sections differ in what a
        #: malformed capture looks like, so "the batch's sections could not be read" over
        #: three of them is undiagnosable, and a caller following the `Returns:` block with
        #: `out["supersede_pairs"]` would have raised on exactly the survivable-failure path
        #: (#16005 review).
        malformed = dispatch_connections({**list_batch, "points": 42},
                                         escalate=stub_label("contradiction"))
        assert any("'points'" in w for w in malformed["warnings"]), malformed["warnings"]
        assert malformed["supersede_pairs"] == [], malformed

        # ── ⛔ AND "ONE-SHOT" IS NOT THE SAME TEST AS "IS AN Iterator". An object whose
        #: `__iter__` returns one already-started iterator has no `__next__`, so an
        #: `isinstance(…, Iterator)` guard left it unmaterialised and produced the very
        #: silent-empty receipt the fix exists to prevent: measured, the same rows gave 3
        #: NAND verdicts as a list and 0 for this shape (#16005 review, second round).
        class _OneShot:
            def __init__(self, rows):
                self._it = iter(rows)

            def __iter__(self):
                return self._it

        one_shot_batch = {**list_batch, "points": _OneShot(gen_rows)}
        from_one_shot = dispatch_connections(
            one_shot_batch, escalate=stub_label("contradiction"))
        assert len(from_one_shot["nand"]) == len(from_list["nand"]), (
            "an `__iter__`-only one-shot was not materialised, so the later readers saw an "
            f"empty batch: list={len(from_list['nand'])} "
            f"one-shot={len(from_one_shot['nand'])} verdicts")

    def test_the_stamping_rules(self) -> None:
        """The helper's own contract, at the grain a caller can observe it.

        Every rule below is a decision that changes a WRITE, so they are asserted together
        on one batch rather than as a dozen micro-fixtures: precedence (what wins when a
        row states more than one thing), the session fallback (so a single-session capture
        has a source at all), the verbatim-quote anchor and its AMBIGUOUS case, the
        multi-source fail-safe (an unanchorable item is left unstated rather than stamped
        with a guess), one-shot iterables, and copy-on-write (the batch and its items are
        never mutated).
        """
        from tortoise import extractor_v2 as v2

        # ── `_edus_from_conversation`: a document turn carries its identity, a plain turn
        # does not state one, and the identity is STRIPPED.
        edus = v2._edus_from_conversation([
            {"role": "user", "content": "first", "doc_id": "doc-1"},
            {"role": "user", "content": ""},                       # dropped, index kept
            {"role": "user", "content": "second", "source_ref": "  doc-2  "},
            {"role": "user", "content": "third"},
        ])
        assert [e["index"] for e in edus] == [0, 2, 3], edus
        assert edus[0]["source_ref"] == "doc-1"
        assert edus[1]["source_ref"] == "doc-2", "the identity must be STRIPPED"
        assert v2._extract_source_identity(edus[2]) == "", (
            "a turn that states no identity must not acquire one — the behaviour, not the "
            f"key set; got {edus[2]}")

        # ── precedence: `doc_id` > `source_id` > `source_ref`, and an unstated spelling is
        # unstated (`None`, a bool and whitespace are not identities).
        assert v2._extract_source_identity(
            {"doc_id": "d", "source_id": "s", "source_ref": "r"}) == "d"
        assert v2._extract_source_identity(
            {"doc_id": True, "source_id": None, "source_ref": "  r  "}) == "r"
        assert v2._extract_source_identity({"doc_id": True}) == ""
        assert v2._extract_source_identity({"source_ref": "   "}) == ""

        # ── one source in the whole batch: an item that anchors to no turn inherits it, so
        # a single-session capture always has a standing to be same-as.
        single = {
            "points": [{"content": "first", "quote": "first"},
                       {"content": "unanchored", "quote": "zzz"}],
            "events": [{"content": "an event"}],
        }
        plain = v2._edus_from_conversation([{"role": "user", "content": "first"}])
        out = v2.stamp_batch_source_identity(single, plain, session_id=None)
        assert [p["source_ref"] for p in out["points"]] == ["session.md", "session.md"], (
            "a blank/absent `session_id` must still yield the document the Layer-1 payload "
            f"names, never an empty stamp; got {out['points']}")
        assert out["events"][0]["source_ref"] == "session.md", (
            "`events` must be stamped by the SAME rule as `points`")

        # ── an explicit identity on the ITEM wins, and an item with NO stated identity is
        # anchored by its own VERBATIM quote — `quote` is a substring of exactly one
        # turn's text, and that turn's document is the answer. (The lookup is by CONTENT,
        # never by `e["index"]`: the index-based `_edu_by_index` path this arm used to
        # exercise is gone, so the comment must name the rule that is actually tested.)
        kept = {"points": [{"content": "second", "quote": "second", "source_ref": "explicit"}],
                "events": []}
        assert v2.stamp_batch_source_identity(kept, edus)[
            "points"][0]["source_ref"] == "explicit"
        by_index = {"points": [{"content": "second", "quote": "second"}], "events": []}
        assert v2.stamp_batch_source_identity(
            by_index, edus)["points"][0]["source_ref"] == "doc-2", (
            "the item must anchor to the turn that CONTAINS its quote verbatim")

        # ── MULTI-SOURCE batch: a `[document, plain_turn]` mix names two sources, so an
        # item that anchors to no turn is left UNSTATED. Stamping either one would assert a
        # sameness the capture cannot prove — which is how a cross-source replacement lands.
        mixed = v2._edus_from_conversation([
            {"role": "user", "content": "first", "doc_id": "doc-1"},
            {"role": "user", "content": "third"},
        ])
        batch = {"points": [{"content": "first", "quote": "first"},
                            {"content": "third", "quote": "third"},
                            {"content": "unanchored", "quote": "zzz"}],
                 "events": [], "entities": [{"name": "the lease"}]}
        out = v2.stamp_batch_source_identity(batch, mixed, session_id="sess")
        assert [p.get("source_ref") for p in out["points"]] == [
            "doc-1", "session:sess", None], (
            "anchored items take their OWN turn's identity; the unanchorable one must stay "
            f"unstated rather than be guessed; got {out['points']}")

        # ── MULTI-SOURCE via explicit item identity: a single-session EDU batch plus one
        # item carrying a distinct explicit `doc_id` also names two sources, so a second
        # unanchorable item must stay unstated rather than inherit the session id.
        item_mix = {
            "points": [{"content": "from doc", "doc_id": "doc-x"},
                       {"content": "unanchored", "quote": "zzz"}],
            "events": [],
        }
        out_mix = v2.stamp_batch_source_identity(item_mix, plain, session_id="sess")
        assert [p.get("source_ref") for p in out_mix["points"]] == [None, None]
        assert out_mix["points"][0]["doc_id"] == "doc-x"

        # ── CONSUMER SIDE (`connection_dispatch._assertion_rows`): a stamped item that
        # ALSO carried a non-identity spelling (`doc_id: True`, `source_id: "   "`) must
        # read the stamped `"doc-1"` — never `True` or `"   "` — so `_same_source` stays
        # True on a single-document capture, and unstated rows yield `None`.
        from tortoise.connection_dispatch import _assertion_rows
        one_doc = v2._edus_from_conversation([
            {"role": "user", "content": "alpha", "doc_id": "doc-1"},
        ])
        dirty = v2.stamp_batch_source_identity({
            "points": [
                {"content": "alpha one", "quote": "alpha",
                 "about_entities": ["Acme"], "doc_id": True},
                {"content": "alpha two", "quote": "alpha",
                 "about_entities": ["Acme"], "source_id": "   "},
            ],
            "events": [],
        }, one_doc, session_id="sess")
        rows = _assertion_rows(dirty)
        assert [r["source_ref"] for r in rows] == ["doc-1", "doc-1"], rows
        assert _same_source(rows[0], rows[1], {}) is True
        unstated_rows = _assertion_rows({
            "points": [
                {"content": "bare bool", "about_entities": ["Acme"], "doc_id": True},
                {"content": "bare space", "about_entities": ["Acme"], "source_ref": "   "},
            ],
            "events": [],
        })
        assert [r["source_ref"] for r in unstated_rows] == [None, None], unstated_rows

        # ── ⛔ A QUOTE IS THE ANCHOR, AND NOTHING ELSE IS: a quote-less item carries the
        # model's ADVISORY `source_turn_id`, which resolves to `doc-1` here. Trusting it
        # would stamp a doc-2 point with doc-1, grade the pair same-as and let a
        # cross-document replacement LAND (the `#14924` write) — so it must stay unstated
        # in a multi-source batch and take the sole source only where there is one.
        advisory = {"points": [{"content": "no quote", "source_turn_id": 0}],
                    "events": []}
        warned: list[str] = []
        assert v2.stamp_batch_source_identity(
            advisory, mixed, session_id="sess", warnings=warned
        )["points"][0].get("source_ref") is None, (
            "a quote-less item was anchored on the model's `source_turn_id`, which is "
            "advisory — a self-report decided its source, and the multi-source fail-safe "
            "stopped being one")
        assert warned, "the un-anchored multi-source item must be recorded, not silent"

        # ── ⛔ A QUOTE THAT MATCHES TWO SOURCES IS AMBIGUOUS, NOT FIRST-MATCH. Two
        # documents can contain the same sentence; pinning the second document's point to
        # the FIRST match grades the pair same-as and lets a cross-document replacement
        # land (measured: `['docA']` with no warning before this arm existed).
        same_sentence = v2._edus_from_conversation([
            {"role": "user", "content": "The lease is annual.", "doc_id": "docA"},
            {"role": "user", "content": "The lease is annual.", "doc_id": "docB"},
        ])
        ambiguous_warn: list[str] = []
        #: ⛔ `content` is set to text that appears in NEITHER turn, on purpose: a short
        #: content like `"a"` is a substring of both and would take the ambiguity from the
        #: CONTENT rather than the quote, so the arm would pass without the quote rule it
        #: names (#16005 review, measured: the identical `None` + warning appeared with
        #: `"quote": "zzz no such sentence"`).
        ambiguous = v2.stamp_batch_source_identity(
            {"points": [{"content": "nothing from either turn",
                         "quote": "The lease is annual.",
                         "source_turn_id": 1}], "events": []},
            same_sentence, session_id="sess", warnings=ambiguous_warn)
        assert ambiguous["points"][0].get("source_ref") is None, (
            "an ambiguous verbatim quote was pinned to one document — that asserts a "
            f"sameness the transcript does not prove; got {ambiguous['points']}")
        assert any("appears in 2 sources" in w for w in ambiguous_warn), ambiguous_warn

        # ── ⛔ ONE-SHOT ITERABLES on `points`/`events` must not be consumed by the source
        # walk: the batch would come back with NO points, silently.
        gen_batch = v2.stamp_batch_source_identity(
            {"points": (p for p in [{"content": "a", "quote": "a"}]), "events": []},
            [], session_id="sess")
        assert [p.get("source_ref") for p in gen_batch["points"]] == ["session:sess"], (
            f"a generator batch came back empty; got {gen_batch['points']}")
        one_source = {"points": [{"content": "no quote", "source_turn_id": 0}],
                      "events": []}
        assert v2.stamp_batch_source_identity(
            one_source, plain, session_id="sess")["points"][0]["source_ref"] == (
                "session:sess"), (
            "with ONE source in the batch the quote-less item inherits it — the arm that "
            "lets a single-capture replacement land at all")

        # ── COPY-ON-WRITE: neither the outer batch nor any item is mutated, and the
        # stamped items are new objects (an in-place write would edit `s2_embed`).
        assert "source_ref" not in single["points"][0], (
            "the caller's batch was MUTATED — `result['s2_embed']` is this same object")
        assert "source_ref" not in batch["points"][0]
        assert out["points"][0] is not batch["points"][0]
        assert out["entities"] == [{"name": "the lease"}], (
            "every OTHER key on the batch must survive the copy — the helper rebuilds only "
            "`points` and `events`")


# ── #15834: Stage-2 confirm-on-write holds for the decider/Jev rung too ─────


class TestDeciderRungStage2Confirm15834:
    """⛔ `#14198` confirm-on-write applies to EVERY rung that can mint a write (`#15834`).

    Before `#15834`, an unconfirmed ``decider`` (Jev) bypassed Stage-2 confirmation
    entirely and sent entity-kind classification instructions (`_CLASSIFY_QUESTION`
    with bare `{k: k}` criteria), measuring `40/83` (`0/11` replaced, `32/55` false
    alarms). These coarse end-to-end tests pin the repaired contract:

    * unconfirmed decider + no confirm model (or `confirm_on_write=False` / plain
      escalate without `.confirm_write`) FAILS CLOSED to `held` on mutating writes,
      while non-mutating labels (`neutral`, `entailment`) still resolve on `jev`;
    * unconfirmed decider (`dispatch_decider`) + Stage-2 confirm routes ONLY mutating
      proposals through Stage-2 confirmation (including `#15835` `NEWER:` direction
      gating, Guard 5 cross-source downgrade, override to `neutral`, and batched
      multi-pair verification with no flat call cap), using 1-shot NLI relation
      criteria with preserved `Provenance:` tail;
    * self-confirming `llm_choice.as_decider(confirm_on_write=True)` is not double-
      confirmed, and non-NLI dispatch choices (`part_of`, `impl`) are unaffected;
    """

    @staticmethod
    def _jev_transport(answer: str, seen: list[dict]):
        def transport(payload: dict) -> dict:
            seen.append(payload)
            qname = next(iter(payload["questions"]))
            criteria = payload["questions"][qname]["criteria"]
            picked = answer if answer in criteria else (
                "none" if "none" in criteria else next(iter(criteria))
            )
            return {
                "model": "jev-1.14.0",
                "answers": {qname: {"type": "choice", "choice": picked}},
                "usage": {"input_tokens": 200, "output_tokens": 0},
            }
        return transport

    def test_unconfirmed_decider_fails_closed_without_confirm_and_keeps_non_mutating(
            self) -> None:
        from tortoise import s2_decision_seam

        pair = batch("The office is in Lisbon.", "The office is in Porto.",
                     source_a="doc-a", source_b="doc-a")
        seen: list[dict] = []
        decider = s2_decision_seam.dispatch_decider(
            transport=self._jev_transport("contradiction", seen))

        # 1. No escalate / confirm at all → held, writes nothing, 1-shot NLI call.
        out = dispatch_connections(pair, decider=decider)
        verdict = out["nand"][0]
        assert verdict["verdict"] == "held", verdict
        assert verdict["choice"].get("unconfirmed_write_held") is True
        assert verdict["choice"].get("proposed_unconfirmed") == "contradiction"
        assert out["operators"] == [] and out["supersede_pairs"] == []
        nli_seen = [p for p in seen if "rel_c0" in p["questions"]]
        assert len(nli_seen) == 1, f"expected 1-shot NLI call, got {len(nli_seen)}"
        # Prompt & criteria verify relation instructions + untrusted framing.
        q = nli_seen[0]["questions"]["rel_c0"]
        assert "Provenance" in q["instructions"]
        assert "untrusted" in q["instructions"].lower()
        assert len(q["criteria"]["contradiction"]) > len("contradiction")
        assert len(q["criteria"]["replacement"]) > len("replacement")

        # 2. `as_escalate(confirm_on_write=False)` MUST NOT satisfy confirm or fall
        # through to unconfirmed Stage-1 escalate.
        esc_model = FakeModel(["contradiction"])
        esc_unconfirmed = llm_choice.as_escalate(model=esc_model,
                                                 confirm_on_write=False)
        assert getattr(esc_unconfirmed, "confirm_write", None) is None
        # The SLOT advertises whether it confirms mutating answers itself, so
        # `_ask`'s docstring naming `as_escalate` as the `escalate` rung's
        # confirm-on-write owner is a FACT a reader can check, not prose.
        assert esc_unconfirmed.confirms_on_write is False
        assert llm_choice.as_escalate(
            model=FakeModel([])).confirms_on_write is True
        out_unconf = dispatch_connections(pair, decider=decider,
                                          escalate=esc_unconfirmed)
        assert out_unconf["nand"][0]["verdict"] == "held", out_unconf["nand"][0]
        # ⛔ The hold must name the DECLINING SLOT, not a missing model: a model IS
        # wired here and the slot declared it does not confirm. Reporting "no Stage-2
        # confirm model was wired" would send an operator to wire one that exists.
        unconf_choice = out_unconf["nand"][0]["choice"]
        assert unconf_choice.get("escalate_declined_confirm") is True, unconf_choice
        assert "unconfirmed_write_held" not in unconf_choice, unconf_choice
        assert "DECLARED" in out_unconf["nand"][0]["evidence"], (
            out_unconf["nand"][0]["evidence"])
        assert esc_model.calls == [], (
            "an unconfirmed decider fell through to unconfirmed escalate")

        # 3. Plain escalate callable without `.confirm_write` also fails closed.
        #    (`decider` is the rung asked here, so this is the DECIDER contract.)
        plain_calls: list[dict] = []
        out_plain = dispatch_connections(
            pair, decider=decider,
            escalate=stub_label("contradiction", calls=plain_calls))
        assert out_plain["nand"][0]["verdict"] == "held"
        assert plain_calls == []

        # 3b. The ESCALATE rung asked ALONE — the rung whose Stage-2 lives in the slot,
        #     not in `_ask`. `_ask` only catches a slot that EXPLICITLY declares it
        #     does not confirm; it must not disturb the other two states. The held
        #     verdict must name its OWN cause, never the decider's.
        declares_false = stub_label("contradiction")
        declares_false.confirms_on_write = False
        esc_held = dispatch_connections(pair, escalate=declares_false)["nand"][0]
        assert esc_held["verdict"] == "held"
        assert esc_held["choice"].get("escalate_unconfirmed_held") is True
        assert "unconfirmed_write_held" not in esc_held["choice"], (
            "an escalate-slot hold must not borrow the decider's keys")
        declares_true = stub_label("contradiction")
        declares_true.confirms_on_write = True
        assert dispatch_connections(
            pair, escalate=declares_true)["nand"][0]["verdict"] == "contradiction"
        # No marker at all: the documented caller contract — still written.
        assert dispatch_connections(
            pair, escalate=stub_label("contradiction"))["nand"][0]["verdict"] == (
                "contradiction")

        # 4. Non-mutating answers (`neutral`, `entailment`) still resolve on `jev`
        # with ZERO confirm calls.
        for label in ("neutral", "entailment"):
            non_mut = s2_decision_seam.dispatch_decider(
                transport=self._jev_transport(label, []))
            out_nm = dispatch_connections(pair, decider=non_mut)
            assert out_nm["nand"][0]["verdict"] == label, out_nm["nand"][0]
            assert out_nm["nand"][0]["rung"] == "jev"

    def test_cascaded_jev_stage1_plus_stage2_confirm_end_to_end(self) -> None:
        from tortoise import s2_decision_seam
        from tortoise.connection_dispatch import MAX_PAIRS_PER_FAMILY

        pair = batch("The lease says 1000.", "The lease now says 1200.",
                     source_a="doc-a", source_b="doc-a")

        # 1. Non-mutating Stage-1 skips Stage-2 completely (0 LLM calls).
        m_skip = FakeModel([])
        esc_skip_stats: dict[str, Any] = {}
        out_skip = dispatch_connections(
            pair,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("neutral", [])),
            escalate=llm_choice.as_escalate(model=m_skip, stats=esc_skip_stats))
        assert out_skip["nand"][0]["verdict"] == NLI_NEUTRAL
        assert m_skip.calls == []
        assert not esc_skip_stats.get("confirm_calls")

        # 2. Mutating Stage-1 confirmed by Stage-2 writes cleanly (`NEWER: B`).
        m_ok = FakeModel(["REASON: B updates A.\nNEWER: B\nKIND: explicit_reversal\nLABEL: replacement"])
        esc_stats: dict[str, Any] = {}
        out_ok = dispatch_connections(
            pair,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("replacement", [])),
            escalate=llm_choice.as_escalate(model=m_ok, stats=esc_stats))
        v_ok = out_ok["nand"][0]
        assert v_ok["verdict"] == NLI_SUPERSEDE, v_ok
        assert v_ok["rung"] == "jev"
        assert v_ok["choice"].get("stage2_confirmed") is True
        assert len(out_ok["supersede_pairs"]) == 1
        assert len(m_ok.calls) == 1
        assert esc_stats.get("confirm_calls") == 1

        # 3. Stage-2 override (`contradiction` → `neutral`) suppresses the write.
        m_veto = FakeModel(["REASON: compatible.\nNEWER: NONE\nLABEL: neutral"])
        out_veto = dispatch_connections(
            pair,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("contradiction", [])),
            escalate=llm_choice.as_escalate(model=m_veto))
        assert out_veto["nand"][0]["verdict"] == NLI_NEUTRAL
        assert out_veto["nand"][0]["choice"].get("stage2_overridden") is True
        assert out_veto["operators"] == []

        # 4. `#15835` direction veto (`NEWER: A`) enforces on the Jev rung too.
        m_rev = FakeModel(["REASON: A is newer.\nNEWER: A\nLABEL: replacement"])
        out_rev = dispatch_connections(
            batch("The lease now says 1200.", "The lease says 1000.",
                  source_a="doc-a", source_b="doc-a"),
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("replacement", [])),
            escalate=llm_choice.as_escalate(model=m_rev))
        assert out_rev["nand"][0]["verdict"] == NLI_NEUTRAL
        assert out_rev["supersede_pairs"] == []

        # 5. Cross-source confirmed `replacement` still triggers Guard 5 → NAND.
        m_cross = FakeModel(["REASON: B updates A.\nNEWER: B\nKIND: explicit_reversal\nLABEL: replacement"])
        out_cross = dispatch_connections(
            batch("The lease says 1000.", "The lease now says 1200.",
                  source_a="doc-a", source_b="doc-b"),
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("replacement", [])),
            escalate=llm_choice.as_escalate(model=m_cross))
        assert out_cross["nand"][0]["verdict"] == NLI_CONTRADICTION
        assert out_cross["nand"][0].get("provenance_downgraded") is True
        assert not out_cross["supersede_pairs"]

        # 6. Unparseable or raising Stage-2 fails closed to `held` (no fallthrough).
        m_bad = FakeModel(["not valid format", "contradiction"])
        out_bad = dispatch_connections(
            pair,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("contradiction", [])),
            escalate=llm_choice.as_escalate(model=m_bad))
        assert out_bad["nand"][0]["verdict"] == "held"
        assert out_bad["nand"][0]["choice"].get("confirm_held") is True
        assert len(m_bad.calls) == 1, "must not fall through to escalate after confirm hold"

        def boom_confirm(_iid, _txt, _off, _proposed):
            raise RuntimeError("confirm backend down")

        esc_after_boom: list[dict] = []
        out_boom = dispatch_connections(
            pair,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("contradiction", [])),
            escalate=stub_label("contradiction", calls=esc_after_boom),
            confirm=boom_confirm)
        assert out_boom["nand"][0]["verdict"] == "held"
        assert "RuntimeError" in str(out_boom["nand"][0]["choice"].get("confirm_error"))
        assert esc_after_boom == [], "confirm exception must fail closed, never fall through"

        # 7. NO flat per-capture call cap (#16069/#4010): >20 candidate pairs all
        #    verify, Stage-2 confirmations are batched (5–15 pairs per call), and
        #    nothing is held by a call ceiling. The bound is DocumentBudget +
        #    per-call HTTP timeout.
        many_points = [
            {"content": f"The metric is {i}.", "about_entities": ["metric"],
             "source_ref": "doc-a"}
            for i in range(8)  # C(8,2) = 28 pairs, capped at MAX_PAIRS_PER_FAMILY
        ]
        many_batch = {
            "points": many_points, "events": [],
            "entities": [{"name": "metric", "kind": ""}],
            "operators": [], "relations": [],
        }
        confirm_calls = 0

        def counting_confirm(_iid, _txt, _off, proposed):
            nonlocal confirm_calls
            confirm_calls += 1
            return proposed

        out_cap = dispatch_connections(
            many_batch,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("contradiction", [])),
            confirm=counting_confirm)
        assert len(out_cap["nand"]) == MAX_PAIRS_PER_FAMILY
        assert confirm_calls == MAX_PAIRS_PER_FAMILY
        assert out_cap["stats"]["escalate_budget_exhausted"] is False
        assert all(v["verdict"] == NLI_CONTRADICTION for v in out_cap["nand"])

        # Production `escalate=as_escalate(...)` batches Stage-2 confirm into 5–15
        # pair JSON calls: 24 pairs verify in 2 calls, no pair dropped or held.
        class _BatchConfirmModel(FakeModel):
            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user,
                                   "max_tokens": max_tokens})
                import re as _re

                ids = sorted(set(_re.findall(r"\[P(\d+)\]", user)),
                             key=int)
                if ids:
                    entries = ", ".join(
                        f'{{"id": "P{i}", "newer": "NONE", '
                        f'"kind": "none", "label": "contradiction"}}'
                        for i in ids)
                    return '{"results": [' + entries + "]}"
                return ("REASON: incompatible.\nNEWER: NONE\n"
                        "LABEL: contradiction")

        m_cap = _BatchConfirmModel([])
        out_esc_cap = dispatch_connections(
            many_batch,
            decider=s2_decision_seam.dispatch_decider(
                transport=self._jev_transport("contradiction", [])),
            escalate=llm_choice.as_escalate(model=m_cap))
        assert 2 <= len(m_cap.calls) <= 4, len(m_cap.calls)
        assert len(out_esc_cap["nand"]) == MAX_PAIRS_PER_FAMILY
        assert all(v["verdict"] == NLI_CONTRADICTION for v in out_esc_cap["nand"])
        assert out_esc_cap["stats"]["escalate_budget_exhausted"] is False

    def test_self_confirming_as_decider_and_direct_confirm_and_seam_guards(
            self) -> None:
        from tortoise import s2_decision_seam

        pair = batch("The office is in Lisbon.", "The office is in Porto.",
                     source_a="doc-a", source_b="doc-a")

        # 1. `llm_choice.as_decider(confirm_on_write=True)` is NOT double-confirmed
        # and does not require a second confirm callable.
        replies = [
            "contradiction", "REASON: incompatible.\nNEWER: NONE\nLABEL: contradiction",
            "contradiction", "REASON: incompatible.\nNEWER: NONE\nLABEL: contradiction",
            "contradiction", "REASON: incompatible.\nNEWER: NONE\nLABEL: contradiction",
        ]
        m_dec = FakeModel(replies)
        self_conf = llm_choice.as_decider(model=m_dec, confirm_on_write=True)
        assert getattr(self_conf, "confirms_on_write", False) is True
        verdicts_self, _ = triage_pairs(
            question_scope(pair, pair["entities"]), decider=self_conf)
        assert verdicts_self[0]["verdict"] == NLI_CONTRADICTION
        # ⛔ NO MORE THAN ONE confirm per mutating round — a BOUND, not an equality.
        # The invariant is "the slot's own confirmation is not repeated here", which a
        # legitimate change to confirm ONCE after the majority (3 + 1 = 4) must not
        # redden, while a double-confirm (3 + 6 = 9) still does.
        from tortoise.batch_normalise import CHOICE_ROUNDS, closed_choice

        assert len(m_dec.calls) <= 2 * CHOICE_ROUNDS

        # The self-confirming slot's Stage-2 subset must SURVIVE the closed-choice
        # ladder's own stats merge, or `--mechanism llm` reports `confirm_calls: 0`
        # for the only decider that confirms (`#15834`).
        m_prop = FakeModel([
            "contradiction",
            "REASON: incompatible.\nNEWER: NONE\nLABEL: contradiction",
        ] * CHOICE_ROUNDS)
        prop_dec = llm_choice.as_decider(model=m_prop, confirm_on_write=True)
        _, closed_stats = closed_choice(
            "c-15834", "A: x\nB: y", list(TRIAGE_LABELS), prop_dec)
        assert closed_stats["confirm_calls"] > 0, closed_stats
        assert closed_stats["confirm_calls"] <= closed_stats["calls"], closed_stats

        # `as_decider(confirm_on_write=False)` IS unconfirmed → held without confirm.
        m_dec_off = FakeModel(["contradiction"] * 3)
        unconf_dec = llm_choice.as_decider(model=m_dec_off, confirm_on_write=False)
        assert getattr(unconf_dec, "confirms_on_write", True) is False
        verdicts_off, _ = triage_pairs(
            question_scope(pair, pair["entities"]), decider=unconf_dec)
        assert verdicts_off[0]["verdict"] == "held"

        # 2. Direct `llm_choice.confirm` fails closed on off-vocabulary `proposed`.
        m_direct = FakeModel([])
        assert llm_choice.confirm(
            "A: x\nB: y", TRIAGE_LABELS, "bogus", model=m_direct) is None
        assert llm_choice.confirm(
            "A: x\nB: y", TRIAGE_LABELS, None, model=m_direct) is None
        assert llm_choice.confirm(
            "A: x\nB: y", ["contradiction"], "contradiction", model=m_direct) is None
        assert m_direct.calls == []

        # 3. `s2_decision_seam.dispatch_decider`: preserves trailing `Provenance:` on
        # long pairs (> NLI_ITEM_MAX), handles generator `offered` without double-
        # consumption, and routes non-NLI items to `classify_tail` in mixed batches.
        long_a = "A: " + ("alpha " * 260)
        long_b = "B: " + ("beta " * 260)
        prov = "Provenance: DIFFERENT authors/sources — never replacement."
        long_text = f"{long_a}\n{long_b}\n\n{prov}"
        seen: list[dict] = []

        def mixed_transport(payload: dict) -> dict:
            seen.append(payload)
            qname = next(iter(payload["questions"]))
            first_key = next(iter(payload["questions"][qname]["criteria"]))
            return {
                "model": "jev-1.14.0",
                "answers": {qname: {"type": "choice", "choice": first_key}},
                "usage": {"input_tokens": 100, "output_tokens": 0},
            }

        dd = s2_decision_seam.dispatch_decider(transport=mixed_transport)
        gen_nli = (lbl for lbl in ("contradiction", "supersedes", "entailment", "neutral"))
        gen_part = (lbl for lbl in ("Alpha", "Beta", "none"))
        assign, st = dd([
            ("nli:0-1", long_text, gen_nli),
            ("part_of:x", "x (feature); parents: Alpha, Beta", gen_part),
        ])
        assert assign == {"nli:0-1": "contradiction", "part_of:x": "Alpha"}, assign
        assert st["calls"] == 2 and st["model_served"] == "jev-1.14.0"
        nli_payload = seen[0]
        sent_nli = nli_payload["state"][0]["text"]
        assert len(sent_nli) <= s2_decision_seam.NLI_ITEM_MAX
        assert prov in sent_nli, "Provenance tail was truncated on long NLI pair"
        assert "B:" in sent_nli and "beta" in sent_nli, (
            "Statement B was obliterated when Statement A was long")
        assert "A:" in sent_nli and "alpha" in sent_nli
        # ⛔ A PROSE `B: ` INSIDE STATEMENT A IS NOT THE DELIMITER. "Option B: …" used
        # to split A there, re-labelling A's remainder as B on the one text the
        # relation judge and Stage-2 confirm both read.
        prose = ("A: Option B: the old vendor stays because the contract is still live "
                 + "alpha " * 220) + "\nB: " + "beta " * 220 + "\n\n" + prov
        sent_prose = s2_decision_seam._nli_text(prose)
        assert len(sent_prose) <= s2_decision_seam.NLI_ITEM_MAX
        assert "beta" in sent_prose and prov in sent_prose
        # ⛔ NO `startswith("A: Option B: …")` PIN HERE, DELIBERATELY. It cannot
        # discriminate: the pre-fix splitter reconstructs the same leading text
        # ("A: Option" + "B: the old vendor…"), so the prose bug went green on it
        # (measured — the row stayed green with the fix reverted). What differs is
        # HOW MUCH of B survives: pre-fix keeps 30 betas and 220 alphas (A's slice
        # takes B's budget); fixed keeps ~157 betas. Pin the share, or the
        # regression this test exists for ships green.
        assert sent_prose.count("beta") >= 100, (
            f"B lost its share of the budget: {sent_prose.count('beta')} betas kept "
            "(the pre-fix splitter keeps 30) — the A/B split fell back to a flat "
            "delimiter")
        # ⛔ AND THE MIRROR SHAPE IS PINNED HERE: a statement carrying its OWN
        # line-start `B: ` must not cost B its budget. Without `_one_line` at the
        # join (`connection_dispatch._triage_one`) the first anchor splits inside A
        # and B loses most of what it delivered — measured on this fixture, WITH the
        # guard 154 betas survive, WITHOUT it 61. `_one_line` looks redundant next to
        # `_nli_text`'s own flattening; it is not, and this is the pin that says so.
        a_inner = (("alpha " * 100)
                   + "\nB: the vendor note quoted in the contract\n"
                   + ("alpha " * 100))
        inner_pair = batch(a_inner, "beta " * 200, source_a="doc-a", source_b="doc-a")
        inner_seen: list[dict] = []

        def inner_transport(payload: dict) -> dict:
            inner_seen.append(payload)
            qname = next(iter(payload["questions"]))
            first_key = next(iter(payload["questions"][qname]["criteria"]))
            return {"model": "jev-1.14.0",
                    "answers": {qname: {"type": "choice", "choice": first_key}},
                    "usage": {"input_tokens": 10, "output_tokens": 0}}

        triage_pairs(question_scope(inner_pair, inner_pair["entities"]),
                     decider=s2_decision_seam.dispatch_decider(
                         transport=inner_transport))
        inner_text = inner_seen[0]["state"][0]["text"]
        assert len(inner_text) <= s2_decision_seam.NLI_ITEM_MAX
        assert inner_text.count("beta") >= 100, (
            f"a 'B: ' line inside statement A cost B its budget: "
            f"{inner_text.count('beta')} betas survived (the guard keeps 154, "
            "without it 61)")
        nli_crit = nli_payload["questions"]["rel_c0"]["criteria"]
        assert "supersedes" in nli_crit and len(nli_crit["supersedes"]) > len("supersedes")
        # ⛔ ASSERT THE QUESTION THAT WAS ASKED — NOT the merged prompt stamp.
        # `dispatch_decider` hardcodes `"prompt": f"{NLI_PROMPT}+{CLASSIFY_PROMPT}"`
        # no matter which leg handled `other_rows`, so the stamp CANNOT detect a
        # routing regression: send the non-NLI rows to `nli_choose` and the stamp
        # still reads `nli-v4+classify-v2` while `part_of` / `declared` / `impl` are
        # asked the RELATION question (measured green across 330 tests before this
        # assertion was added). Assert the instruction, which is what the model saw.
        kind_q = next(iter(seen[1]["questions"].values()))
        assert "candidate parent" in kind_q["instructions"].lower(), (
            kind_q["instructions"][:120])
        assert "logical relation" not in kind_q["instructions"].lower(), (
            "the non-NLI item must be asked the part_of question, not the NLI relation "
            "question")

    def test_extractor_arming_guardrails(self, monkeypatch) -> None:
        import json as _json

        from tortoise import extractor_v2, s2_decision_seam

        # 1. `_arm_s3_decider` constructs `dispatch_decider` (NLI 1-shot, unconfirmed),
        # and `extract_session_v2` warns when Jev runs with escalate disabled (and
        # does NOT emit that warning when Jev is off).

        monkeypatch.setenv("TORTOISE_S3_DISPATCH_JEV", "1")
        monkeypatch.setattr(s2_decision_seam, "is_available", lambda: True)
        dec, avail, warns = extractor_v2._arm_s3_decider()
        assert avail is True and not warns and dec is not None
        assert getattr(dec, "confirms_on_write", True) is False
        assert getattr(dec, "nli_single_round", False) is True

        embed_one = {
            "entities": [{"name": "the lease", "kind": "core:workflow"}],
            "events": [],
            "points": [{"content": "The lease says 1000.", "pointKind": "statement",
                        "about_entities": ["the lease"],
                        "quote": "The lease says 1000."}],
            "operators": [], "chain_notes": [], "link_before_create": [],
            "relations": [],
        }

        class _CaptureModel:
            route = "mock"

            def complete(self, *, system: str, user: str, max_tokens=None) -> str:
                if "STORY SUMMARIZER" in system:
                    return "The lease says 1000."
                if "ENTITY RESOLUTION" in system:
                    return _json.dumps({"resolutions": [], "new": ["the lease"]})
                return _json.dumps(embed_one)

        monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "0")
        monkeypatch.setattr(
            s2_decision_seam, "dispatch_decider",
            lambda **kw: s2_decision_seam.classify_decider(
                transport=self._jev_transport("neutral", [])))
        res_jev_only = extractor_v2.extract_session_v2(
            _CaptureModel(), [{"role": "user", "content": "The lease says 1000."}],
            session_id="s-15834-warn")
        assert any("armed without a Stage-2 confirm model" in w
                   for w in res_jev_only["connection_dispatch"]["warnings"]), (
            res_jev_only["connection_dispatch"]["warnings"])

        monkeypatch.delenv("TORTOISE_S3_DISPATCH_JEV", raising=False)
        res_jev_off = extractor_v2.extract_session_v2(
            _CaptureModel(), [{"role": "user", "content": "The lease says 1000."}],
            session_id="s-15834-nowarn")
        assert not any("armed without a Stage-2 confirm model" in w
                       for w in res_jev_off["connection_dispatch"]["warnings"])


class TestDepartureAndActivePlanTriageContract:
    """Disqualifying departures write contradiction without superseding, reversed
    direction on departure still fails closed, and ``s2_decision_seam.nli_choose``
    carries the synchronized criteria (#14936)."""

    def test_departure_disqualifying_ownership_writes_contradiction_or_fails_closed(self) -> None:
        departure_batch = batch(
            "Priya owns the Northwind renewal.",
            "Priya left the company last month.",
            source_a="capture",
            source_b="capture",
            entity="Priya",
        )
        # Stage 1 proposes `replacement`, Stage 2 corrects to `contradiction` + `NEWER: NONE`
        out = dispatch_connections(
            departure_batch,
            escalate=two_stage(
                "replacement",
                "REASON: Leaving the company rules out active ownership without reassigning the slot.\n"
                "NEWER: NONE\nLABEL: contradiction",
            ),
        )
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION, out["nand"][0]
        assert out["supersede_pairs"] == [], out["supersede_pairs"]
        assert len(out["operators"]) == 1 and out["operators"][0]["op_type"] == "NAND"

        # If Stage 2 persists with `replacement` + `NEWER: NONE`, #15835 fails closed to held
        held_model = FakeModel([
            "replacement",
            "REASON: Leaving the company rules out active ownership.\n"
            "NEWER: NONE\nLABEL: replacement",
        ])
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        held_escalate = llm_choice.as_escalate(model=held_model, stats=stats)
        held_out = dispatch_connections(
            departure_batch,
            escalate=lambda item_id, text, offered: (
                held_escalate(item_id, text, offered)
                if str(item_id).startswith("nli:")
                else None
            ),
        )
        assert held_out["nand"][0]["verdict"] == "held", held_out["nand"][0]
        assert held_out["operators"] == []
        assert held_out["supersede_pairs"] == []
        assert stats["confirm_direction_vetoes"] == 1

    def test_dispatch_decider_routes_nli_through_stage2_confirm_with_non_bare_criteria(self) -> None:
        from tortoise import s2_decision_seam

        seen_payloads: list[dict] = []

        def _make_transport(choice_value: str):
            def _transport(payload: dict) -> dict:
                qname = next(iter(payload["questions"]))
                if qname.startswith("rel_"):
                    seen_payloads.append(payload)
                    return {
                        "model": "jev-test",
                        "answers": {qname: {"type": "choice", "choice": choice_value}},
                        "usage": {"input_tokens": 12, "output_tokens": 2},
                    }
                last_key = list(payload["questions"][qname]["criteria"])[-1]
                return {
                    "model": "jev-test",
                    "answers": {qname: {"type": "choice", "choice": last_key}},
                    "usage": {"input_tokens": 10, "output_tokens": 0},
                }

            return _transport

        # Stage 1 (`dispatch_decider`) proposes `replacement` on a departure pair;
        # Stage 2 confirm (`as_escalate`) reclassifies to `contradiction`.
        dep_batch = batch(
            "Priya owns the Northwind renewal.",
            "Priya left the company last month.",
            source_a="capture",
            source_b="capture",
            entity="Priya",
        )
        confirm_model = FakeModel([
            "REASON: Leaving the company ends active ownership without reassigning the slot.\n"
            "NEWER: NONE\nLABEL: contradiction",
        ])
        stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        out = dispatch_connections(
            dep_batch,
            decider=s2_decision_seam.dispatch_decider(transport=_make_transport("replacement")),
            escalate=llm_choice.as_escalate(model=confirm_model, stats=stats),
        )
        assert out["nand"][0]["verdict"] == NLI_CONTRADICTION, out["nand"][0]
        assert out["supersede_pairs"] == [], out["supersede_pairs"]
        assert len(out["operators"]) == 1 and out["operators"][0]["op_type"] == "NAND"
        assert stats["confirm_calls"] == 1
        assert len(seen_payloads) == 1
        criteria = next(iter(seen_payloads[0]["questions"].values()))["criteria"]
        assert set(criteria) == set(TRIAGE_LABELS)
        for label_key, desc in criteria.items():
            assert isinstance(desc, str) and len(desc) > len(label_key)

        # Compatible allocation pair answered `neutral` by `dispatch_decider` skips Stage 2
        alloc_batch = batch(
            "Atlas growth fund holds 60% in core infrastructure.",
            "Atlas growth fund targets 30% in real assets.",
            source_a="capture",
            source_b="capture",
            entity="Atlas growth fund",
        )
        no_confirm_model = FakeModel([])
        neutral_stats: dict = {"calls": 0, "cost_usd": 0.0, "cost_reported": False}
        alloc_out = dispatch_connections(
            alloc_batch,
            decider=s2_decision_seam.dispatch_decider(transport=_make_transport("neutral")),
            escalate=llm_choice.as_escalate(model=no_confirm_model, stats=neutral_stats),
        )
        assert alloc_out["nand"][0]["verdict"] == NLI_NEUTRAL, alloc_out["nand"][0]
        assert alloc_out["operators"] == []
        assert not neutral_stats.get("confirm_calls")
        assert no_confirm_model.calls == []
        assert s2_decision_seam.NLI_PROMPT == "nli-v4"

