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

from copy import deepcopy

import pytest

from tortoise.admission import (
    DECLARED,
    LAYER_LABELS,
    NIL_KINDS,
    NOT_DECLARED,
    NOT_TYPED,
    _number_present,  # the tier-4 guard, asserted directly
    admission_test,
    admit_entities,
    build_raw_source_index,
    classify_kind,
    declared_kind_universe,
    verify_entity_in_source,
    verify_quote_in_source,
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
        assert stats["entities_demoted"] == 5
        assert (stats["not_typed"] + stats["not_declared"]
                == stats["entities_demoted"])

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


# ── #15710: raw-source grounding and the telemetry boundary ────────────────
#
# These arms are deliberately COARSE: one behaviour each (an output, not a
# design), so a better implementation of the same behaviour keeps them green.


def _raw(*turns: str) -> list[dict]:
    return [{"role": "user", "text": text} for text in turns]


def _batch(entities, points=(), events=(), operators=()):
    return {
        "entities": [{"name": n, "kind": k} for n, k in entities],
        "points": [dict(p) for p in points],
        "events": [dict(e) for e in events],
        "operators": [dict(o) for o in operators],
        "relations": [],
    }


class TestRawSourceGrounding:
    def test_a_phantom_entity_is_demoted_and_a_real_one_kept(self) -> None:
        """The failure the issue was filed for: an LLM hallucination typed into a
        declared kind used to be admitted unconditionally. World-knowledge bleed,
        an invented wrapper around a real noun, and prompt-example bleed are all
        blocked; the entity the document actually names survives."""
        result = admit_entities(
            _batch([
                ("Acme", "core:organization"),
                ("Kubernetes", "core:organization"),       # world-knowledge
                ("Acme Deployment Team", "core:team"),     # invented wrapper
                ("Halcyon", "product-strategy:product"),   # prompt-example bleed
            ]),
            edus=_raw("Acme asked for a private deployment in their own region."))
        assert [e["name"] for e in result["entities"]] == ["Acme"]
        verdicts = {e["name"]: e["verdict"] for e in result["demoted"]}
        assert verdicts == {
            "Kubernetes": "ungrounded_entity",
            "Acme Deployment Team": "ungrounded_entity",
            "Halcyon": "ungrounded_entity",
        }
        assert result["stats"]["ungrounded_entity"] == 3
        # ⛔ A positive grounding finding is EVIDENCE, not uncertainty: the test
        # must not abstain to suppress it.
        assert result["applied"] is True

    def test_a_legitimate_implicit_claim_keeps_a_grounded_quote(self) -> None:
        """Classification is ours; grounding is about raw backing. The claim's
        CONTENT is a synthesis (past tense, inferred cause) — that is legitimate
        and must be KEPT, because its supporting quote exists verbatim in the raw
        source. A fabricated quote, and one that moves a number, are blocked."""
        raw = _raw("Sarah owns the rollout.",
                   "She said the migration slips a sprint because the schema "
                   "froze.")
        result = admit_entities(_batch(
            [("Sarah", "core:naturalPerson")],
            points=[
                {"content": "The migration slipped a sprint because the schema "
                            "froze.",
                 "quote": "She said the migration slips a sprint because the "
                          "schema froze.",
                 "about_entities": ["Sarah"]},
                {"content": "The board approved the acquisition.",
                 "quote": "the board approved the acquisition",
                 "about_entities": ["Sarah"]},
                {"content": "Latency dropped.",
                 "quote": "p99 latency was 120 ms after the fix.",
                 "about_entities": ["Sarah"]},
            ]),
            edus=raw)
        assert [e["name"] for e in result["entities"]] == ["Sarah"]
        admitted = [p["content"] for p in result["admitted_points"]]
        assert admitted == ["The migration slipped a sprint because the schema "
                            "froze."]
        reasons = {d["reason"] for d in result["demoted"]
                   if d["section"] == "points"}
        assert "ungrounded_quote" in reasons
        assert "quote_number_mismatch" in reasons
        assert result["stats"]["points_admitted"] == 1

    def test_a_qualified_or_alias_entity_is_not_a_phantom(self) -> None:
        """The over-block this gate could cause: a nominalised qualified phrase
        (`one-year schema freeze` for a raw "frozen for a year") and a
        store-canonical alias (`Acme Corp` from a raw `Acme`, recorded by Stage
        1) are the same entity, not inventions."""
        raw = _raw("Acme asked for a private deployment.",
                   "They want the schema frozen for a year.")
        result = admit_entities(
            _batch([
                ("one-year schema freeze", "core:Project"),
                ("Acme Corp", "core:organization"),
            ]),
            edus=raw,
            alias_origins={"acme corp": ("Acme",)})
        assert {e["name"] for e in result["entities"]} == {
            "one-year schema freeze", "Acme Corp"}
        assert result["stats"]["ungrounded_entity"] == 0

    def test_no_raw_source_skips_grounding_cleanly(self) -> None:
        """⛔ The back-compat contract: a planner caller that passes no `edus`
        gets the pre-#15710 kind-only behaviour, never a failure-by-absence."""
        result = admit_entities(_batch([("Kubernetes", "core:organization")]))
        assert [e["name"] for e in result["entities"]] == ["Kubernetes"]
        assert result["stats"]["ungrounded_entity"] == 0

    def test_a_session_over_the_prompt_cap_degrades_honestly(self) -> None:
        """Over `_SOURCE_TRANSCRIPT_CAP` the transcript is omitted from the
        prompt, so a verbatim quote cannot be expected. The paraphrase is then
        accepted WITH a recorded reason instead of silently blocked — and the
        phantom check still runs."""
        raw = _raw("The team decided to migrate the EP tests to live points "
                   "rather than change production semantics.")
        result = admit_entities(
            _batch([("production semantics", "core:Project")],
                   points=[{"content": "We migrate the EP tests to live points "
                                       "instead of changing production semantics.",
                            "quote": "migrate the EP tests to live points rather "
                                     "than change production semantics",
                            "about_entities": ["production semantics"]}]),
            edus=raw,
            transcript_in_prompt=False)
        assert result["stats"]["transcript_in_prompt"] is False
        assert len(result["admitted_points"]) == 1
        assert result["stats"]["ungrounded_quote"] == 0


class TestStandaloneTelemetry:
    def test_telemetry_does_not_mint_a_standalone_point(self) -> None:
        """The owner ruling: operational minutiae is neither an entity nor a
        `Point` unless it is the REASON something else holds. The bare status
        line is demoted; the same telemetry cited as a reason is kept."""
        raw = _raw("build #812 passed 214 tests at 14:32:07. We shipped v2.4 "
                   "because build #812 passed 214 tests. build #813 failed "
                   "because lint ok.")
        result = admit_entities(_batch(
            [("Tortoise", "product-strategy:product")],
            points=[
                {"content": "build #812 passed 214 tests at 14:32:07.",
                 "quote": "build #812 passed 214 tests at 14:32:07.",
                 "about_entities": ["Tortoise"]},
                {"content": "We shipped v2.4 because build #812 passed 214 "
                            "tests.",
                 "quote": "We shipped v2.4 because build #812 passed 214 tests.",
                 "about_entities": ["Tortoise"]},
                # ⛔ a FAKE causal wrapper around pure telemetry has no
                # non-telemetry clause, so it is still blocked.
                {"content": "build #813 failed because lint ok.",
                 "quote": "build #813 failed because lint ok.",
                 "about_entities": ["Tortoise"]},
            ]),
            edus=raw)
        admitted = [p["content"] for p in result["admitted_points"]]
        assert admitted == ["We shipped v2.4 because build #812 passed 214 tests."]
        assert result["stats"]["standalone_minutiae_points"] == 2
        assert any(d["verdict"] == "standalone_minutiae"
                   and d["section"] == "points" for d in result["demoted"])

    def test_a_durable_value_that_looks_like_telemetry_is_kept(self) -> None:
        """The hard-negative list: a personal best, an SLO and a real latency
        number are business knowledge, not build noise. Blocking them would be
        the over-correction the ruling warns about."""
        from tortoise.admission import is_minutiae_entity, is_standalone_minutiae_point

        for text in ("5K time is 27:12",
                     "p95 latency SLO is 250 ms",
                     "the incident degraded checkout for 12:00:00"):
            assert not is_minutiae_entity(text), text
        for content in ("my personal best 5K time is 27:12",
                        "the p95 SLO is 250 ms across all paid seats",
                        "the outage caused a 12% churn regression"):
            assert not is_standalone_minutiae_point({"content": content}), content

    def test_a_bare_telemetry_surface_is_not_an_entity(self) -> None:
        """A timestamp or a test-count typed into a DECLARED kind is still
        telemetry — the entity layer must not mint it."""
        from tortoise.admission import is_minutiae_entity

        for surface in ("14:32:07", "214 tests", "build #812", "TICKET-4471",
                        "lint ok", "210 ms"):
            assert is_minutiae_entity(surface), surface
        assert not is_minutiae_entity("Acme Corp")

    def test_a_version_designator_is_an_entity_not_telemetry(self) -> None:
        """⛔ The telemetry heuristic must not eat the ``X-N`` ENTITY shape.

        ``_SIGNAL_TICKET`` matched ``\\d{1,7}``, so a GROUNDED, declared-kind
        ``GPT-4`` / ``Windows-11`` was demoted as a "bare telemetry surface" —
        the exact shape this product's own domain is made of (model names,
        standards, versions, SKUs). An issue key USUALLY carries a
        three-or-more-digit ordinal and a version designator in this product's
        domain usually does not, so the family is narrowed to ``\\d{3,7}``.

        The standard designators are structurally indistinguishable from an
        issue key (``ISO-27001`` IS ``letters-digits``), so they are kept by the
        STRUCTURAL durable-subject arm instead — a designator followed by an
        ordinal — and not by making ``ticket_ref`` supporting-only, which would
        flip ``TICKET-4471`` to an entity and break the owner ruling.

        ⛔ DELIBERATE RESIDUAL, named so nobody re-derives it as a bug: a 3+ digit
        version designator (``Windows-2000``, ``Ubuntu-2404``, ``GPT-100``) is
        still indistinguishable from an issue key and is still demoted, while a
        1-2 digit issue key (``PR-42``, ``ENG-12``) is now kept. No digit shape
        separates the two; the residual is taken because losing a `GPT-4`-shaped
        ENTITY is the destructive direction and a leaked ticket line is not.
        """
        from tortoise.admission import is_minutiae_entity

        for surface in ("GPT-4", "SOC-2", "Windows-11", "iPhone-15",
                        "OAuth-2.0", "ISO-27001", "ISO-9001", "RFC-7231",
                        "GDPR-2016", "EN-62304"):
            assert not is_minutiae_entity(surface), surface

        raw = _raw("We evaluated GPT-4 and ISO-27001 compliance, and rolled "
                   "Windows-11 out to the fleet.")
        result = admit_entities(_batch([
            ("GPT-4", "product-strategy:product"),
            ("ISO-27001", "core:Project"),
            ("Windows-11", "product-strategy:product"),
        ]), edus=raw)
        # ⛔ The nodes are the product: a grounded, declared-kind name must not
        # be lost to a free-text heuristic. This is the arm that would have
        # caught the defect — no existing arm used an `X-N` entity.
        assert {e["name"] for e in result["entities"]} == {
            "GPT-4", "ISO-27001", "Windows-11"}, result["demoted"]
        assert result["stats"]["minutiae_entity"] == 0, result["stats"]

    def test_an_issue_key_is_still_bare_telemetry(self) -> None:
        """The other half, which keeps the narrowing honest instead of a blanket
        exemption: an issue key IS telemetry, and a grounded declared-kind
        ``TICKET-4471`` is still demoted."""
        from tortoise.admission import is_minutiae_entity

        for surface in ("TICKET-4471", "ABC-1234", "build #812", "14:32:07",
                        "214 tests", "lint ok", "210 ms"):
            assert is_minutiae_entity(surface), surface

        raw = _raw("Tortoise queued TICKET-4471 behind ABC-1234.")
        result = admit_entities(_batch([
            ("TICKET-4471", "core:Project"),
            ("ABC-1234", "core:Project"),
            ("Tortoise", "product-strategy:product"),
        ]), edus=raw)
        assert [e["name"] for e in result["entities"]] == ["Tortoise"], (
            result["demoted"])
        assert result["stats"]["minutiae_entity"] == 2, result["stats"]

    def test_spanish_en_is_not_a_standard_designator(self) -> None:
        """⛔ The over-block the structural arm must not create. Adding the
        designator words to a bare-word alternation makes ``\\ben\\b`` a
        keep-signal — and El Dato is a Spanish-language product, so every
        telemetry sentence containing "en" would stop being demoted. The arm
        therefore requires the designator to be JOINED to an ordinal
        (``EN-62304``), never bare plus a space."""
        from tortoise.admission import is_minutiae_entity

        for content in ("deploy en Chile 14:32:07",
                        "lanzamiento en Peru 214 tests",
                        "en staging build #812",
                        "lanzamiento en 2016, build #812",
                        "deploy en 250 ms"):
            assert is_minutiae_entity(content), content

    def test_a_telemetry_event_is_judged_without_its_own_escape(self) -> None:
        """⛔ Hatch (c) is an OTHER-item escape. Judging each event against the
        list that CONTAINS it made the hatch a tautology for events: every
        ``decision``/``approval`` event satisfied its own escape, so the event
        arm of the telemetry boundary could never fire. And a demoted event must
        land in its own bucket, not in the points-labelled counter."""
        raw = _raw("build #812 passed 214 tests at 14:32:07.")
        result = admit_entities(_batch(
            [("Tortoise", "product-strategy:product")],
            events=[{"content": "build #812 passed 214 tests at 14:32:07.",
                     "quote": "build #812 passed 214 tests at 14:32:07.",
                     "eventKind": "decision",
                     "about_entities": ["Tortoise"]}],
        ), edus=raw)
        assert result["admitted_events"] == [], result["admitted_events"]
        assert result["stats"]["standalone_minutiae_events"] == 1, result["stats"]
        assert result["stats"]["standalone_minutiae_points"] == 0, result["stats"]
        assert any(d["section"] == "events"
                   and d["verdict"] == "standalone_minutiae"
                   for d in result["demoted"]), result["demoted"]

        # ⛔ …and a POINT may not be rescued by an event this same pass demotes:
        # hatch (c) is an escape onto a SURVIVING decision Event. Excluding the
        # event's own escape while still handing points `kept_events` would
        # report one telemetry demotion and admit the identical telemetry as a
        # Point — the receipt contradicting itself.
        result = admit_entities(_batch(
            [("Tortoise", "product-strategy:product")],
            points=[{"content": "build #812 passed 214 tests at 14:32:07.",
                     "quote": "build #812 passed 214 tests at 14:32:07.",
                     "about_entities": ["Tortoise"]}],
            events=[{"content": "build #812 passed 214 tests at 14:32:07.",
                     "quote": "build #812 passed 214 tests at 14:32:07.",
                     "eventKind": "decision",
                     "about_entities": ["Tortoise"]}],
        ), edus=raw)
        assert result["admitted_points"] == [], result["admitted_points"]
        assert result["stats"]["standalone_minutiae_points"] == 1, result["stats"]
        assert result["stats"]["standalone_minutiae_events"] == 1, result["stats"]

    def test_two_telemetry_decision_events_cannot_mutually_rescue(self) -> None:
        """⛔ #15751 (owner ruling Option A): hatch (c) requires a SUBSTANTIVE
        decision/approval Event. Two telemetry decision events sharing a
        non-minutiae entity must both demote regardless of batch order (and must
        not rescue a companion telemetry Point), while a real substantive
        decision Event still rescues companion telemetry in either order."""
        from tortoise.admission import is_standalone_minutiae_point

        ev1 = {"content": "build #812 passed 214 tests at 14:32:07.",
               "quote": "build #812 passed 214 tests at 14:32:07.",
               "eventKind": "decision",
               "about_entities": ["Tortoise"]}
        ev2 = {"content": "build #813 passed 215 tests at 14:33:07.",
               "quote": "build #813 passed 215 tests at 14:33:07.",
               "eventKind": "humanApproval",
               "about_entities": ["Tortoise"]}
        pt_tel = {"content": "build #812 passed 214 tests at 14:32:07.",
                  "quote": "build #812 passed 214 tests at 14:32:07.",
                  "about_entities": ["Tortoise"]}
        substantive = {"content": "Approved shipping v2.4 to production.",
                       "quote": "Approved shipping v2.4 to production.",
                       "eventKind": "decision",
                       "about_entities": ["Tortoise"]}
        raw = _raw(
            "build #812 passed 214 tests at 14:32:07. "
            "build #813 passed 215 tests at 14:33:07. "
            "Approved shipping v2.4 to production.")

        # Both orders of two telemetry decision events + companion telemetry Point
        # demote everything (no mutual rescue, order-independent).
        for pair in ([ev1, ev2], [ev2, ev1]):
            res = admit_entities(_batch(
                [("Tortoise", "product-strategy:product")],
                points=[pt_tel],
                events=pair,
            ), edus=raw)
            assert res["admitted_events"] == [], res["admitted_events"]
            assert res["admitted_points"] == [], res["admitted_points"]
            assert res["stats"]["standalone_minutiae_events"] == 2, res["stats"]
            assert res["stats"]["standalone_minutiae_points"] == 1, res["stats"]

        # A substantive decision Event DOES rescue companion telemetry in either order.
        for ordered in ([substantive, ev1], [ev1, substantive]):
            res = admit_entities(_batch(
                [("Tortoise", "product-strategy:product")],
                points=[pt_tel],
                events=ordered,
            ), edus=raw)
            assert len(res["admitted_events"]) == 2, res["admitted_events"]
            assert len(res["admitted_points"]) == 1, res["admitted_points"]
            assert res["stats"]["standalone_minutiae_events"] == 0, res["stats"]
            assert res["stats"]["standalone_minutiae_points"] == 0, res["stats"]

        # Direct helper calls cannot launder telemetry via another telemetry
        # decision event or via an empty-content decision event.
        empty_ev = {"content": "", "eventKind": "decision",
                    "about_entities": ["Tortoise"]}
        assert is_standalone_minutiae_point(ev1, events=[ev1, ev2, empty_ev]) is True
        assert is_standalone_minutiae_point(ev1, events=[substantive]) is False

    def test_a_quote_may_not_truncate_a_number(self) -> None:
        """⛔ Tier 4's number guard was a SUBSTRING test, so a quote that cuts a
        number short grounded: `25 ms` matched a raw `250 ms` and the fuzzy pass
        moved the number it promises never to move. Digits are part of the number,
        and so are the separators ``_NUMBER_RE`` keeps inside one (``1,000``)."""
        index = build_raw_source_index(_raw(
            "p99 latency was 250 ms after the fix and the team was happy about "
            "it. The nightly job scored 1,000 events."))
        assert verify_quote_in_source(
            "p99 latency was 25 ms after the fix ...", "p99 dropped",
            index) == (False, "quote_number_mismatch")
        # …the number the source actually carries still grounds…
        assert verify_quote_in_source(
            "p99 latency was 250 ms after the fix ...", "p99 dropped",
            index)[0] is True
        # …and a fragment of a comma-grouped number is not a number either.
        assert verify_quote_in_source(
            "the nightly job scored 000 events ...", "the job scored",
            index) == (False, "quote_number_mismatch")

        # ⛔ AND THE BOUNDARY MUST NOT OVER-BLOCK. A number the source DOES carry,
        # followed by punctuation, is not a fragment of a longer one: refusing it
        # demotes a legitimate claim, which is the cost this gate exists to avoid
        # (the [VGATE] verifier measured two of these three as
        # `quote_number_mismatch` against the first version of the guard).
        # ⛔ THE GUARD IS ASSERTED DIRECTLY, on purpose: routed through
        # `verify_quote_in_source` these docs are verbatim token slices, so TIER 2
        # returns `quote_tokens` before tier 4 ever consults the number guard and
        # the arm stays green against a guard that refuses every
        # punctuation-following number (`#15747` re-review, P2 — measured).
        for text in (
            "the team raised 42000 dollars in the round",
            "the team raised 42000, dollars in the round",
            "the team raised 42000. The round was long",
            "the team raised 42000: the round was long",
        ):
            assert _number_present("42000", text) is True, text
        # …while a fragment of a longer number is still refused, every way round.
        assert _number_present("25", "p99 was 250 ms") is False
        assert _number_present("000", "scored 1,000 events") is False
        assert _number_present("1,000", "scored 1,000,000 events") is False
        # …and a real continuation still blocks: `1,000` inside `1,000,000`.
        assert verify_quote_in_source(
            "the nightly job scored 1,000 events in total ...", "the job scored",
            build_raw_source_index(_raw(
                "the nightly job scored 1,000,000 events in total.")),
        ) == (False, "quote_number_mismatch")

    def test_an_untyped_batch_keeps_its_entities_when_a_claim_is_demoted(
            self) -> None:
        """⛔ The entity layer abstains on an ABSENT PREMISE — not one entity types
        into a declared kind — while the claim layer's decisions stand. The flag
        that decided this was seeded from the CLAIM demotion list, so one
        unrelated ungrounded claim turned the abstention into "every mention
        demoted, `not_typed`" and deleted an entity layer the test had just called
        unjudgeable. Calling `_keep_all` over every layer instead is the same
        defect from the other side: it restores the claim this run just demoted.
        """
        result = admit_entities(_batch(
            [("Acme", "Object"), ("TICKET-4471", "other")],
            points=[{"content": "Halcyon cut the release window in half.",
                     "quote": "Halcyon cut the release window in half.",
                     "about_entities": ["Acme"]}],
        ), edus=_raw("Acme ships the nightly build. build #812 passed 214 tests."))
        assert [e["name"] for e in result["entities"]] == ["Acme",
                                                          "TICKET-4471"]
        assert result["stats"]["entities_demoted"] == 0, result["stats"]
        assert result["stats"]["not_typed"] == 0, result["stats"]
        assert "not one entity" in str(result["stats"]["abstained"])
        # …and the claim finding was NOT suppressed by abstaining.
        assert result["applied"] is True
        assert [d["section"] for d in result["demoted"]] == ["points"]
        assert result["admitted_points"] == [], result["admitted_points"]


def test_the_measure_tool_counts_a_telemetry_point(tmp_path) -> None:
    """⛔ ``is_standalone_minutiae_point`` reads ``content``, and a RECORDED point
    row carries ``text``/``props``. Passed the row straight through, the function
    normalized ``""`` and returned ``False`` at its first line, so the measure
    tool's ``minutiae Points`` column was structurally 0 for every tier and would
    have printed the same 0 with the boundary stubbed out (#15747 review, P2).
    The arm drives the tool's own measurement path, so it reds if the call site
    reverts — asserting on the adapter alone would not."""
    import json

    from tools.measure_grounding_15710 import _measure_tier

    telemetry = "build #812 passed 214 tests at 14:32:07"
    record = {
        "tier": "T-minutiae", "profile": "core", "docs": ["d1"],
        "entities": [],
        "receipts": [{"result": {"points": [
            {"id": "pt_1", "kind": "Point", "text": telemetry,
             "props": {"quote": telemetry}},
        ]}}],
    }
    path = tmp_path / "tier-core-t_minutiae.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    corpus = {"T-minutiae": {
        "docs": {"d1": [{"role": "user", "text": telemetry + "."}]},
        "gold_entities": [], "gold_claims": [], "non_entities": [],
    }}
    row = _measure_tier(path, corpus)
    assert row["points"] == 1, row
    assert row["standalone_minutiae_points"] == 1, row


def test_tier4_phrase_threshold_and_stopwords_align_with_noise_scorer() -> None:
    """Tier-4 phrase grounding requires 0.80 (not 0.75) and shares the noise
    scorer's content-token stoplist."""
    index = build_raw_source_index(_raw("alpha gamma beta delta"))
    # 3 of 4 content tokens = 0.75: below the 0.80 bar now.
    assert verify_entity_in_source("alpha beta gamma omega", index)[0] is False
    # 4 of 5 = 0.80 with the head token present and SOURCE ORDER: admitted.
    # A scrambled order (`alpha beta gamma delta omega`) is refused by #14691.
    assert verify_entity_in_source(
        "alpha gamma beta delta omega", index)[0] is True
    assert verify_entity_in_source(
        "alpha beta gamma delta omega", index)[0] is False

    source = build_raw_source_index(_raw("alpha gamma beta"))
    # "after" is a score stopword -> filtered, leaving the 2/2 phrase grounded.
    assert verify_entity_in_source("alpha beta after", source)[0] is True
    # "own" is NOT a score stopword -> counted, so 2/3 falls below the bar.
    assert verify_entity_in_source("alpha beta own", source)[0] is False

    # A quantity word is ignored for ORDER, not deleted from the phrase: a
    # short head beside it still grounds (`one-year rule` from `a year ... rule`).
    year_source = build_raw_source_index(
        _raw("the schema is frozen for a year under the new rule"))
    assert verify_entity_in_source("one-year rule", year_source)[0] is True
    assert verify_entity_in_source(
        "one-year rule",
        build_raw_source_index(
            _raw("the rule requires a one-year schema freeze")))[0] is True
    # An earlier unrelated mention of the first token must not anchor the span
    # bound and reject a valid local ordered phrase.
    span_source = build_raw_source_index(_raw(
        "The schema rules apply widely. " + "alpha beta " * 8
        + "The schema freeze is in the rule book."))
    assert verify_entity_in_source(
        "schema freeze rule", span_source)[0] is True


@pytest.mark.parametrize("head, plural_head, kind", [
    ("rule", "rules", "core:rule"),
    ("policy", "policies", "core:standard"),
    ("guideline", "guidelines", "core:standard"),
    ("protocol", "protocols", "core:workflow"),
    ("procedure", "procedures", "core:workflow"),
])
def test_invented_wrapper_heads_demoted_unless_stated_in_source(
    head: str, plural_head: str, kind: str,
) -> None:
    """#14691 T5: synthetic wrapper nouns (singular or plural) are demoted when the
    head never appears in source, while source-stated singular or plural heads admit."""
    sing_name = f"capital spend approval {head}"
    plur_name = f"capital spend approval {plural_head}"
    ungrounded = admit_entities(
        _batch([
            ("Dev Patel", "core:naturalPerson"),
            ("capital spending approvals", "core:workflow"),
            (sing_name, kind),
            (plur_name, kind),
        ]),
        edus=_raw(
            "Dev Patel (Finance Director): Dev Patel owns capital spending approvals. "
            "No capital spend is approved unless Dev Patel approves it."
        ),
    )
    admitted_names = {e["name"] for e in ungrounded["entities"]}
    assert sing_name not in admitted_names, ungrounded
    assert plur_name not in admitted_names, ungrounded
    assert {"Dev Patel", "capital spending approvals"} <= admitted_names, ungrounded
    demoted_names = {d.get("name") for d in ungrounded["demoted"]}
    assert {sing_name, plur_name} <= demoted_names, ungrounded["demoted"]

    # Plural and singular forms in source must each ground both singular and
    # plural wrapper names via the stemmer (no false demotion from silent-e `-es` stripping).
    plural_in_source = admit_entities(
        _batch([
            ("Dev Patel", "core:naturalPerson"),
            (sing_name, kind),
            (plur_name, kind),
        ]),
        edus=_raw(f"Dev Patel owns {plural_head} for capital spend approval."),
    )
    assert {sing_name, plur_name} <= {e["name"] for e in plural_in_source["entities"]}, (
        plural_in_source
    )

    singular_in_source = admit_entities(
        _batch([
            ("Dev Patel", "core:naturalPerson"),
            (sing_name, kind),
            (plur_name, kind),
        ]),
        edus=_raw(f"Dev Patel owns a {head} for capital spend approval."),
    )
    assert {sing_name, plur_name} <= {e["name"] for e in singular_in_source["entities"]}, (
        singular_in_source
    )


def test_admission_demotes_session_placeholders_and_indicator_readings():
    """(1) Fail if grounded noise mints entities or its evidence is lost.
    (2) All names occur verbatim. Swarm names a product, not a generic agent.
    """
    noise = {
        "the user": "core:naturalPerson", "the main session": "core:team",
        "The User": "core:naturalPerson", "the  main session": "core:team",
        "parent agent": "core:role", "background worker": "core:role",
        "swarm": "core:agent", "conversion rate = 12.5%": "core:indicator",
        "latency fell to 42 ms": "core:indicator",
        "queue depth = 42": "core:indicator",
        "Requests under 250 ms": "core:indicator",
        "Latency wobbled above 250 ms": "core:indicator",
        "76%": "core:indicator", "38/50": "core:indicator",
        "p95 latency 4.2 s": "core:indicator",
        "delivery time = 2 days": "core:indicator",
        "conversion at 12.5%": "core:indicator",
        "Response time 2 days": "core:indicator",
        "Last 30 days": "core:indicator", "Next 2 weeks": "core:indicator",
        "Last 7 days": "core:indicator", "Past 24 hours": "core:indicator",
        "30 days": "core:indicator", "MTTR 2 hours": "core:indicator",
        "Median wait 45 seconds": "core:indicator",
        "Churn hit 4.2% in Q3": "core:indicator",
    }
    real = {
        "User Research": "core:team", "Atlas background worker": "core:role",
        "conversion rate": "core:indicator", "p95 latency": "core:indicator",
        "Q4 conversion rate": "core:indicator",
        "p95 latency target 250 ms": "core:indicator",
        "99.9% uptime": "core:indicator",
        "24/7 support uptime": "core:indicator",
        "Error rate under 1%": "core:indicator",
        "Customers with account age >= 30 days": "core:indicator",
        "Trials <= 7 days": "core:indicator",
        "Retention at 30 days": "core:indicator",
        "Orders with delivery time 2 days": "core:indicator",
        "Retention by cohort age 30 days": "core:indicator",
        "Tickets older than 24 hours": "core:indicator",
        "Orders shipped within 2 days": "core:indicator",
        "Revenue per 30 days": "core:indicator",
        "Customers inactive for 30 days": "core:indicator",
        "Discount 25%": "core:target", "Background Worker": "core:Project",
        "Swarm": "core:product", "the team": "core:team", "the owner": "core:role",
    }
    batch = {"entities": [{"name": n, "kind": k} for n, k in (noise | real).items()]}
    reading = {"content": "conversion rate = 12.5%", "value": 12.5, "unit": "%",
               "about_entities": ["conversion rate = 12.5%"]}
    batch["events"] = [deepcopy(reading)]
    edus = [{"role": "user", "text": "We tracked " + ", ".join(noise | real)}]
    result = admit_entities(batch, edus=edus, source="session:topics")
    assert {e["name"] for e in result["entities"]} == set(real)
    assert result["stats"]["session_placeholder"] == 7
    assert {e["name"] for e in result["demoted"] if e["source"] == "session:topics"} == set(noise)
    assert result["admitted_events"] == [reading]
    mention = next(e for e in result["demoted"] if e["name"] == reading["content"])
    assert mention["quote"] == reading["content"]
    assert mention["supports"][0]["section"] == "events"
    document = admit_entities(batch, edus=edus, source="guide.md")
    assert "the user" in {e["name"] for e in document["entities"]}


def test_indicator_window_qualifier_must_belong_to_the_grounded_mention():
    """A shortened name can omit a window preposition present in its source."""
    batch = {"entities": [{"name": name, "kind": "core:indicator"} for name in
                          ("Retention 30 days", "MTTR 2 hours", "Last 7 days")]}
    text = ("We track Retention at 30 days. We observed MTTR 2 hours. "
            "We adopted Last 7 days as our primary metric.")
    result = admit_entities(batch, edus=[{"role": "user", "text": text}], source="session:topics")
    assert [e["name"] for e in result["entities"]] == ["Retention 30 days"]
    assert {e["name"] for e in result["demoted"]} == {"MTTR 2 hours", "Last 7 days"}


def test_slot_only_mentions_retain_evidence_for_the_matching_entity():
    """Collect evidence before the writer prunes references to demoted entities."""
    name = "conversion rate = 12.5%"
    quote = f"We measured {name} yesterday"
    ref = {"name": name, "kind": "indicator", "confidence": 0.9}
    subject = {"name": "the user", "kind": "core:naturalPerson"}
    event = {"id": "ev_reading", "content": "Conversion was measured", "quote": quote,
             "slots": {"object": [ref], "subject": [{**subject, "confidence": 0.9}]}}
    batch = {
        "entities": [{"name": name, "kind": "core:indicator"}, subject],
        "points": [{"content": "Unrelated", "slots": {
            "object": [{**ref, "kind": "dev:indicator"}, {**ref, "name": "other"}],
            "event": [ref]}}],
        "events": [deepcopy(event)],
    }
    result = admit_entities(batch, edus=_raw(quote, "the user"), source="session:topics")
    assert result["admitted_events"] == [event]
    assert {m["name"] for m in result["demoted"]} == {name, "the user"}
    for mention in result["demoted"]:
        assert mention["quote"] == quote
        assert mention["supports"] == [
            {"section": "events", "content": event["content"], "point_id": event["id"]}]
