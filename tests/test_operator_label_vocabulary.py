"""#7551 — the operator-label declared set is the DECLARED vocabulary.

The defect was not a missing capability: `create_operator` already returned a
structured `undeclared_relation` warning, and `sdk.py` already documented it.
What was wrong was the set it consulted — **pack relations only**. So every
*core* predicate read as undeclared, and the warning carried no information:
`supports` — the graph's own evidence→claim convention (ONTOLOGY §8) — warned
exactly like an invented name. A lane that could not find a reachable declared
predicate invented one, which is how `measures` accumulated (#7551).

Two halves, both written to be able to fail:

1. **Vocabulary (no DB).** `CORE_OPERATOR_LABELS` is the mechanism pair
   (`IMPL`/`NAND`, ONTOLOGY §3.9) unioned with the closed Layer-2 semantics
   vocabulary (§8) — and the doc's table is **transcribed here** rather than
   derived from the constant it guards, so an undocumented label cannot become
   silently accepted by being added to the constant (the mirror of the defect
   this closes; #7852's pending names are absent on purpose for the same
   reason).
2. **Write path (embedded DB).** A core label writes with NO warning; a
   pack-declared predicate still writes with no warning (the UNION leg, not a
   replacement); `measures` still warns and the write still PROCEEDS
   (warn-not-block, #1934 — deliberately unchanged, see #7551's resolution).

Runnable with:
``TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest tests/test_operator_label_vocabulary.py -q``
The DB fixture is a module-scoped embedded graph (``db_path``) — no server needed.
"""
from __future__ import annotations

import pytest

from tortoise.pack_registry import (
    CORE_OPERATOR_LABELS,
    CORE_PREDICATES,
    SEMANTICS_TRANSITION,
    SEMANTICS_VALUES,
)

#: ONTOLOGY §8 "The semantics vocabulary (Layer 2)" — transcribed from the
#: doc's table, NOT derived from the constant it guards. A guard that restates
#: the production expression guards only its own line; this literal is what
#: makes `CORE_OPERATOR_LABELS` answerable to the canonical document.
O8_SEMANTICS_VOCABULARY = {
    "addresses",
    "supports",
    "refutes",
    "mutuallySupportive",
    "mutuallyExclusive",
    "hasPart",
    "causes",
    # #11083 — `produces` is a MEANING, not a label: production is not causation
    # and the machine acts on the direction (`<-`, target→source). Owner ruling
    # 2026-11-05, recorded as an `OVERRIDES:` on #7848. `funds` is deliberately
    # ABSENT — #7848's 2026-11-08 correction withdrew it to Layer 3 on #2766's
    # "does the machine have to ACT on it?" test.
    "produces",
    "dependsOn",
    "transacts",
    "related",
    "ownedBy",
    "managedBy",
    # #14936 (Owner Decision 1, 2026-12-16) — promoted structural gaps.
    "authoredBy",
    "participatesIn",
    # #15642 (owner ruling 2026-12-09) — the provisioning / use half. Structural
    # meanings (no mechanism, `—` in §8), so they are labels and not belief
    # carriers; `access` additionally REQUIRES a `read`/`write`/`read-write`
    # qualifier, which is a second axis and not a vocabulary member.
    "realises",
    "serves",
    "access",
}

#: ONTOLOGY §3.9 / §8: "the operator mechanism vocabulary is THREE — support,
#: attack, coherence" (#12067). `IMPL` is support, `NAND` is attack, and
#: `coherence` is the third (what `dependsOn`/`hasPart` mean).
O39_MECHANISM_PAIR = {"IMPL", "NAND", "coherence"}

#: A predicate that IS declared — but by a PACK (agent-ops/product-strategy),
#: never by core. It is the control proving the declared set is a UNION.
PACK_ONLY_PREDICATE = "groundedIn"

#: The name the issue found: declared by nothing, core or pack.
UNDECLARED_NAME = "measures"


class TestOperatorLabelVocabulary:
    """The declared set, answered to the document."""

    def test_semantics_vocabulary_is_the_documented_table(self):
        assert set(SEMANTICS_VALUES) == O8_SEMANTICS_VOCABULARY

    def test_core_operator_labels_are_the_documented_set(self):
        # Adding an undocumented label to `CORE_OPERATOR_LABELS` fails here.
        assert set(CORE_OPERATOR_LABELS) == O39_MECHANISM_PAIR | O8_SEMANTICS_VOCABULARY

    def test_mechanism_pair_is_a_subset_and_the_pair_constant_is_unchanged(self):
        assert set(CORE_PREDICATES) == O39_MECHANISM_PAIR
        assert set(CORE_OPERATOR_LABELS) >= O39_MECHANISM_PAIR

    def test_measures_is_absent_and_the_graph_convention_is_present(self):
        # `supports` is the predicate the issue's resolution designates for
        # evidence→claim; `measures` is the invented one (#7551).
        assert UNDECLARED_NAME not in CORE_OPERATOR_LABELS
        assert "supports" in CORE_OPERATOR_LABELS
        assert "addresses" in CORE_OPERATOR_LABELS

    def test_retired_spellings_are_not_accepted_as_labels(self):
        # A retired word must keep WARNING so the caller learns the canonical
        # one — accepting it here would make the transition map silent.
        for retired in SEMANTICS_TRANSITION:
            assert retired not in CORE_OPERATOR_LABELS, retired

    def test_structural_edge_predicates_are_not_operator_labels(self):
        # `create_edge`'s vocabulary is a DIFFERENT surface (ONTOLOGY §3.9).
        for structural in ("aboutSubject", "extractedFrom", "performs",
                           "references", "wasDerivedFrom"):
            assert structural not in CORE_OPERATOR_LABELS, structural


@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    # ONE SDK instance for the whole write-path class. Measured: the embedded
    # carve-out's first write carries a ~125s one-time warm-up (the sibling
    # guard tests/test_6131_operator_mutation_vocabulary.py shows the same
    # 125.6s on its first call, 131s for 5 tests), so a per-test fixture would
    # pay that once per test for no extra isolation.
    from tortoise.sdk import TortoiseSDK

    path = tmp_path_factory.mktemp("operator-labels") / "t.db"
    return TortoiseSDK(db_path=str(path))


@pytest.fixture(scope="module")
def pair(sdk):
    a = sdk._create_point("evidence", "7551 evidence probe")["id"]
    b = sdk._create_point("statement", "7551 claim probe")["id"]
    return a, b


class TestWritePathDeclaredness:
    """What the write path actually accepts — behaviour, not the constant.

    One point pair serves every case: membership in `CORE_OPERATOR_LABELS` is
    pinned exhaustively by `TestOperatorLabelVocabulary` above, so the write
    path only has to prove the constant is CONSULTED. The labels here are
    therefore the representative ones, not all fifteen.
    """

    def _codes(self, out) -> list[str]:
        return [w.get("code") for w in out.get("warnings", [])]

    def test_core_operator_labels_write_without_a_warning(self, sdk, pair):
        # The regression that reddens this file: a core predicate warning like
        # an invented one (the pre-fix behaviour for EVERY core label).
        # `IMPL` is the no-regression control (it was hardcoded before);
        # `supports`/`addresses` are the issue's names; `related` is a §8
        # semantics value that is NOT the mechanism pair.
        a, b = pair
        for label in ("IMPL", "supports", "addresses", "related"):
            out = sdk._create_operator("IMPL", a, [b], label=label)
            assert self._codes(out) == [], (label, out.get("warnings"))
            assert out.get("id"), label

    def test_pack_declared_predicate_still_writes_without_a_warning(self, sdk, pair):
        # The UNION leg: the fix must ADD the core vocabulary, not replace the
        # pack registry lookup with it.
        a, b = pair
        out = sdk._create_operator("IMPL", a, [b], label=PACK_ONLY_PREDICATE)
        assert self._codes(out) == [], out.get("warnings")

    def test_measures_still_warns_and_still_writes(self, sdk, pair):
        # `measures` is declared nowhere. warn-not-block is a RECORDED decision
        # (#1934 / #6131) — this fix must not turn it into a refusal.
        a, b = pair
        out = sdk._create_operator("IMPL", a, [b], label=UNDECLARED_NAME)
        assert self._codes(out) == ["undeclared_relation"], out.get("warnings")
        assert UNDECLARED_NAME in out["warnings"][0]["message"]
        assert out.get("id"), "the write must proceed (warn-not-block, #1934)"

    def test_retired_spelling_and_unknown_name_still_warn(self, sdk, pair):
        a, b = pair
        # `opposes` is the RETIRED spelling of `mutuallyExclusive` (NAND), so as of
        # #9963 an IMPL write of it carries TWO disclosures: the retired-word
        # notice (this test's original subject) and the mechanism mismatch — the
        # meaning declares NAND, the write declares IMPL. The mechanism leg reads
        # the CANONICAL meaning on both spellings (`label="opposes"` behaves like
        # `semantics="opposes"`, which already warned before this change), so the
        # second code is the new leg working, and it is APPENDED after membership
        # rather than replacing it. An unknown name still declares nothing about
        # belief polarity, so it carries the membership warning alone.
        for label, codes in (
            ("opposes", ["undeclared_relation", "mechanism_mismatch"]),
            ("does_not_support", ["undeclared_relation"]),
        ):
            out = sdk._create_operator("IMPL", a, [b], label=label)
            assert self._codes(out) == codes, (label, out)

    def test_mitigates_is_still_not_an_operator_label(self, sdk, pair):
        # #4937: MITIGATES is a capability, not a predicate — it must not ride
        # the widened vocabulary back into the menu.
        a, b = pair
        out = sdk._create_operator("IMPL", a, [b], label="MITIGATES")
        assert self._codes(out) == ["undeclared_relation"], out.get("warnings")

    def test_the_write_path_reads_the_ONE_declaration_home(self, sdk, pair,
                                                          monkeypatch):
        """#10999 review (P2): the write path must READ
        `pack_registry.declared_relation_predicates()`, not derive the set for
        itself — the #2766 defect, whose whole shape is two derivations drifting
        apart silently.

        Discriminating by construction: widening the ONE home must publish the
        verb through `create_operator`. A private re-derivation in the write
        path ignores this monkeypatch, still finds the verb undeclared, and
        reds. The offline companion
        (`test_10999_batch_story_relations.test_the_declared_vocabulary_has_one_home`)
        pins S5's gate to the same call; neither half alone covers both readers.
        """
        from tortoise import pack_registry

        monkeypatch.setattr(
            pack_registry, "declared_relation_predicates",
            lambda: frozenset({"IMPL", UNDECLARED_NAME}))
        a, b = pair
        out = sdk._create_operator("IMPL", a, [b], label=UNDECLARED_NAME)
        assert self._codes(out) == [], out.get("warnings")
        assert out.get("id"), "the write must still land"

    def test_a_constraint_label_is_exempt_only_on_a_NAND_carrying_an_id(self, sdk):
        """#15108 review (P2): the EXEMPTION'S CALL SITE is pinned here, not only its
        predicate.

        The PREDICATE half is pinned next door
        (`test_the_exemption_is_a_narrow_predicate`), and a pure-function assertion
        cannot fail when the write path stops CONSULTING it (agent-infra#3442: an
        assertion that encodes a fix gets its own row at the site the fix wires). So the
        two halves are separate rows on purpose: neither reads as covering the other.
        Both of these mutants leave the predicate row green
        while the `IMPL`-wearing-`constraint:<invented>` forgery returns:

        * `sdk.py` → `if label not in declared:` (the pre-#14978 rule), or
        * `sdk.py` → `if label not in declared and label.startswith("constraint:")`
          (the pre-fix predicate, re-inlined).

        Each case therefore drives a real write and reads the warning the caller gets
        back — the outcome, not the mechanism. Fresh points per case: the write path's
        idempotency guard keys on `(op_type, src, dst)`, so a shared pair would have the
        second write adopt the first operator and blur which call produced the codes.
        """
        label = "constraint:implicit:share_of_one_whole"
        cases = (
            # A NAND with a non-empty id: provenance, so no warning.
            ("NAND", label, []),
            # A constraint can only ever prove an INCOMPATIBILITY.
            ("IMPL", label, ["undeclared_relation"]),
            # `constraint:` alone names nothing.
            ("NAND", "constraint:", ["undeclared_relation"]),
        )
        for op_type, op_label, expected in cases:
            src = sdk._create_point("evidence", f"14924 {op_type} {op_label} src")["id"]
            dst = sdk._create_point("statement", f"14924 {op_type} {op_label} dst")["id"]
            out = sdk._create_operator(op_type, src, [dst], label=op_label)
            assert self._codes(out) == expected, (op_type, op_label, out.get("warnings"))
            assert out.get("id"), (op_type, op_label, "the write must still land")

    def test_the_exemption_is_a_narrow_predicate(self) -> None:
        """⛔ BEHAVIOURAL, and narrow — the PREDICATE half only, moved here from
        `tests/test_14924_nand_constraint.py` when `#14198` cut that suite back.

        The exemption silences an `undeclared_relation` warning, so it must apply ONLY to
        a NAND carrying a non-empty id: otherwise any caller can dodge the warning — and
        mint forged class-(d) provenance — by labelling an ordinary operator. ⛔ It stayed
        deleted for a round while the predicate kept shipping (`tortoise/sdk.py`,
        consulted at the `_create_operator` door), which is a sub-class of the rule the
        call-site row above spells out: an assertion that encodes a fix gets its own row
        at the site the fix wires, and this is that row's predicate half.
        """
        from tortoise.sdk import is_constraint_provenance_label as exempt

        assert exempt("NAND", "constraint:implicit:share_of_one_whole") is True
        # a constraint can only ever prove an INCOMPATIBILITY
        assert exempt("IMPL", "constraint:implicit:share_of_one_whole") is False
        # an empty id names nothing
        assert exempt("NAND", "constraint:") is False
        # an ordinary undeclared verb is still graded
        assert exempt("NAND", "totallyUndeclaredVerb") is False
        assert exempt("NAND", None) is False
        # ⛔ EXACT, like the door: `_create_operator` validates `op_type` case-SENSITIVELY,
        # so a lower-case `"nand"` never reaches a real write. This row reds if
        # `.upper()` comes back, because then `"nand"` would be exempted.
        assert exempt("nand", "constraint:implicit:share_of_one_whole") is False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
