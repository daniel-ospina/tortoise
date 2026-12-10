"""``#14910`` stage 4 — the ADMISSION TEST, measured on the eval's `T-minutiae` tier.

The rule: **a mention becomes a graph entity only if it types into a kind the
active core/pack declares.** Everything else is DEMOTED into a record — quote, source,
and what it supports — never as a node.

Run:

    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_14910_admission.py -v

**Red at the branch point.** The branch point is ``3b6177c83faf`` (stages 1+2
only): ``tortoise.admission`` does not exist there, so every case in
:class:`TestTheTest` errors on import. The eval's own before-measurement is
recorded in ``docs/evidence/14910-type-dispatch/REPORT.md``
(``minutiae_as_node_rate`` — the share of the tier's nine non-entity strings that
became nodes — and the ``non_entities`` list this file's fixtures quote).
"""
from __future__ import annotations

import pytest

from tortoise.admission import (
    DECLARED,
    LAYER_LABELS,
    NIL_KINDS,
    NOT_DECLARED,
    NOT_TYPED,
    admission_test,
    admit_entities,
    classify_kind,
    declared_kind_universe,
)

#: ``#14911``'s ``T-minutiae`` non-entities, quoted from the corpus (PR
#: ``#14913``). ⛔ Quoted, not paraphrased: the tier's measure is the share of
#: THESE strings that became nodes.
MINUTIAE = [
    "build #812", "TICKET-4471", "14:32:07", "14:41:55", "210 ms",
    "214 tests", "lint ok", "typecheck ok", "3 skipped",
]


def _build_log_batch() -> dict:
    """The tier's document with the ONE real entity it also states.

    The batch carries `Tortoise` (a declared product kind) beside the build log's
    minutiae, because a real capture of that document does: the doc is a build log
    for a product. A batch made ONLY of minutiae is the abstention case and is
    tested separately (it is indistinguishable from an unreadable vocabulary).
    """
    return {
        "entities": [
            {"name": "Tortoise", "kind": "product-strategy:product"},
            {"name": "build #812", "kind": "Object"},
            {"name": "TICKET-4471", "kind": "other"},
            {"name": "14:32:07", "kind": "Object"},
            {"name": "210 ms", "kind": "other"},
            {"name": "214 tests", "kind": "other"},
        ],
        "points": [{
            "content": "build #812 started 14:32:07. TICKET-4471 queued. lint "
                       "ok. typecheck ok. 214 tests passed, 0 failed, 3 "
                       "skipped. p99 latency 210 ms. deployed to staging at "
                       "14:41:55. Build #812 is green.",
            "quote": "build #812 started 14:32:07. TICKET-4471 queued.",
            "about_entities": ["Tortoise", "build #812", "TICKET-4471",
                               "14:32:07", "210 ms", "214 tests"],
        }],
        "events": [], "operators": [], "relations": [],
    }


class TestTheRule:
    def test_a_declared_pack_kind_is_admitted(self) -> None:
        universe = declared_kind_universe()
        assert classify_kind("product-strategy:product", universe) == DECLARED
        assert classify_kind("product", universe) == DECLARED
        assert classify_kind("core:Project", universe) == DECLARED

    def test_a_layer_label_is_not_a_typing(self) -> None:
        """⛔ ``Object`` is which TABLE a row lives in, not what the mention IS.
        A mention the classifier could only place as ``Object`` has not been
        typed, and admitting it because a table name matched would make this gate
        unable to say no to anything."""
        universe = declared_kind_universe()
        for label in sorted(LAYER_LABELS):
            assert classify_kind(label, universe) == NOT_TYPED, label
            assert classify_kind(f"core:{label}", universe) == NOT_TYPED, label

    def test_a_nil_bucket_is_not_a_typing(self) -> None:
        """``other`` is the documented NIL bucket — an explicit "could not type
        this", the one answer that must never read as a typing."""
        universe = declared_kind_universe()
        for nil in sorted(NIL_KINDS):
            assert classify_kind(nil, universe) == NOT_TYPED, nil

    def test_a_kind_no_pack_declares_is_not_declared(self) -> None:
        universe = declared_kind_universe()
        assert classify_kind("build", universe) == NOT_DECLARED
        assert classify_kind("core:buildArtifact", universe) == NOT_DECLARED

    def test_the_universe_narrows_to_the_active_set(self) -> None:
        """A graph pinned to core alone must not admit a business pack's kinds —
        that is what "the ACTIVE pack declares" means."""
        everything = declared_kind_universe()
        core_only = declared_kind_universe(active=frozenset())
        assert classify_kind("feature", everything) == DECLARED
        assert classify_kind("feature", core_only) == NOT_DECLARED
        assert classify_kind("core:Project", core_only) == DECLARED
        assert len(core_only) < len(everything)

    def test_the_universe_is_never_empty_on_a_readable_catalog(self) -> None:
        assert declared_kind_universe()


class TestTheTier:
    def test_minutiae_become_demoted_and_never_nodes(self) -> None:
        """``T-minutiae``: lower is better, and the tier's measure is the share of
        its nine non-entity strings that became an entity node. Here: **zero of
        the six** the batch mentioned, because none of them typed into a declared
        concept kind."""
        result = admit_entities(_build_log_batch(), source="session:build-812")
        admitted_names = {str(e["name"]) for e in result["entities"]}
        assert admitted_names == {"Tortoise"}
        evidence_names = {e["name"] for e in result["demoted"]}
        assert evidence_names == {"build #812", "TICKET-4471", "14:32:07",
                                  "210 ms", "214 tests"}
        # The measure itself, computed the way the tier computes it.
        became_nodes = sum(1 for m in MINUTIAE if m in admitted_names)
        assert became_nodes == 0

    def test_the_demoted_record_keeps_the_quote_the_source_and_what_it_supports(self) -> None:
        """A demoted mention is not a deletion: the quote says what was said, the
        source says where, and `supports` says which claim it appeared in."""
        result = admit_entities(_build_log_batch(), source="session:build-812")
        row = next(e for e in result["demoted"] if e["name"] == "build #812")
        assert row["quote"].startswith("build #812 started 14:32:07")
        assert row["source"] == "session:build-812"
        assert row["verdict"] == NOT_TYPED
        assert row["supports"] and row["supports"][0]["section"] == "points"
        assert "build #812 started" in row["supports"][0]["content"]

    def test_the_demoted_record_does_not_invent_a_source(self) -> None:
        result = admit_entities(_build_log_batch(), source=None)
        assert all(e["source"] is None for e in result["demoted"])

    def test_an_undeclared_typing_is_kept_apart_from_an_untyped_one(self) -> None:
        """``docs/ax/ax-principles.md`` §2: never flatten different failures into
        one label. "You typed this as a table" and "you typed it into a kind no
        pack declares" are different facts about the extractor."""
        batch = _build_log_batch()
        batch["entities"].append({"name": "deploy artefact", "kind": "deployAgent"})
        result = admit_entities(batch)
        verdicts = {e["name"]: e["verdict"] for e in result["demoted"]}
        assert verdicts["build #812"] == NOT_TYPED
        assert verdicts["deploy artefact"] == NOT_DECLARED
        assert result["stats"]["not_typed"] >= 1
        assert result["stats"]["not_declared"] >= 1


class TestAbstention:
    def test_a_wholly_untyped_batch_is_kept_not_deleted(self) -> None:
        """⛔ ABSTAIN, NEVER DESTROY: with not one declared concept kind in the
        batch, the test's premise is absent — indistinguishable from a vocabulary
        that did not load — so every entity is kept and the abstention is
        recorded."""
        batch = {
            "entities": [{"name": "build #812", "kind": "Object"},
                         {"name": "TICKET-4471", "kind": "other"}],
            "points": [{"content": "build #812 started.",
                        "about_entities": ["build #812", "TICKET-4471"]}],
            "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(batch)
        assert result["applied"] is False
        assert [e["name"] for e in result["entities"]] == ["build #812",
                                                           "TICKET-4471"]
        assert result["demoted"] == []
        assert result["stats"]["abstained"]
        assert any("abstained" in w for w in result["warnings"])

    def test_an_unreadable_PACK_CATALOG_is_kept_not_deleted(self, monkeypatch,
                                                           ) -> None:
        """⛔ THE FAILURE THE EMPTY-SET ARM CANNOT SEE. Core's kinds are compiled
        in, so a failed pack read still yields a non-empty universe — and grading
        against it demoted every pack-typed mention as `not_declared`, i.e. blamed
        the extractor's typing for a read that never happened."""
        import tortoise.domain_loader as domain_loader

        def boom(*_a, **_k):
            raise RuntimeError("catalog unreadable")

        monkeypatch.setattr(domain_loader, "_get_registry", boom)
        batch = {
            "entities": [
                {"name": "Alpha", "kind": "core:Project"},
                {"name": "a feature", "kind": "product-strategy:feature"},
            ],
            "points": [], "events": [], "operators": [], "relations": [],
        }
        result = admit_entities(batch)
        assert result["applied"] is False
        assert [e["name"] for e in result["entities"]] == ["Alpha",
                                                          "a feature"]
        assert "pack catalog" in str(result["stats"]["abstained"])
        # …and the universe itself carries the read outcome, so a caller that
        # builds it once and reuses it cannot lose the fact.
        universe = declared_kind_universe()
        assert getattr(universe, "packs_read", None) is False

    def test_an_unreadable_universe_is_kept_not_deleted(self) -> None:
        result = admit_entities(_build_log_batch(), universe=frozenset())
        assert result["applied"] is False
        assert len(result["entities"]) == len(_build_log_batch()["entities"])
        assert any("abstained" in w for w in result["warnings"])

    def test_an_empty_batch_abstains_without_warning(self) -> None:
        result = admit_entities({"entities": []})
        assert result["applied"] is False
        assert result["entities"] == []
        assert result["warnings"] == []


class TestTheRecord:
    def test_the_stats_name_every_bucket(self) -> None:
        stats = admission_test(_build_log_batch())["stats"]
        assert stats["entities"] == 6
        assert stats["admitted"] == 1
        assert stats["demoted"] == 5
        assert stats["not_typed"] + stats["not_declared"] == stats["demoted"]

    def test_demotion_is_reported_on_the_warning_channel(self) -> None:
        result = admission_test(_build_log_batch())
        assert any("were demoted" in w for w in result["warnings"])

    def test_the_result_is_deterministic(self) -> None:
        first = admit_entities(_build_log_batch(), source="s")
        second = admit_entities(_build_log_batch(), source="s")
        assert first == second

    def test_the_test_never_raises_on_a_malformed_batch(self) -> None:
        """A gate on the write path must not lose a capture: a malformed entity
        row is skipped, never raised on."""
        batch = {"entities": ["nonsense", {"name": "Tortoise",
                                           "kind": "product-strategy:product"}]}
        result = admit_entities(batch)
        assert [e["name"] for e in result["entities"]] == ["Tortoise"]


@pytest.mark.parametrize("kind", ["product-strategy:product",
                                  "product-strategy:feature",
                                  "core:Project", "core:organization"])
def test_the_layer_label_rule_does_not_admit_a_real_kind(kind: str) -> None:
    """The over-correction this rule could cause — demoting a correctly typed
    mention because its local half collided with a layer name — does not happen:
    no shipped concept kind is spelled like a layer label."""
    assert kind.casefold().rpartition(":")[2] not in LAYER_LABELS
    assert classify_kind(kind, declared_kind_universe()) == DECLARED
