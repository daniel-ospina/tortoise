"""#14198 — negation and noun substitution are ONE CLAIM WITH A DIFFERENT VALUE,
so the older claim's interval is CLOSED instead of left as a rival with no marker.

WHY THIS FILE EXISTS
--------------------
`docs/architecture/SCALING-ROADMAP.md` §6.1 and `PLAN-private-beta-and-scale.md`
D7 record the same measured gap: a numeric or date change mints `REVISES` →
`CORRECTS`, while a negation or a noun substitution leaves **two live claims and
no edge**. `_boundary` reported both as IDENTITY differences
(`negation`+`scope`, `substituted_content`), and `classify_consolidation`'s
UPDATE rung gated on `not identity`, so the ladder could not reach UPDATE for
them at all.

That is what this change reads. `_value_slot` asks the narrower question — *is
this one claim in two values?* — for a POLARITY FLIP (exactly one side carries
one negator; the claims with negators removed are equal) and for a SAME-SLOT
SUBSTITUTION (identical frame and content arity at identical offsets; the
differing tokens are exclusive to their side, non-nominal and non-modal, and
are not one word in two spellings). The UPDATE rung subtracts ONLY the
dimensions the read explains, so every other identity difference still refuses.

⛔ WHAT IS *NOT* CHANGED, AND THE PROOF IS HERE RATHER THAN IN PROSE. `_boundary`,
`fold_allowed`, `supersede_allowed`, `_identity_differences` and `_near_dup_merge`
are untouched, so every pair below still refuses a FOLD from every site: the
older claim is CLOSED (the `CORRECTS`/`validTo`/`expiredAt` arm #14794 landed),
never FUSED and never deleted. Closure retains both claims — §2.0 — while fusion
destroys one, which is what D12/§16.4 forbids. Each positive case asserts the
fold refusal alongside the closure for exactly this reason.

The negatives are the line the read must not cross: a changed SUBJECT, an
EXCHANGE of two slots' contents, one word in two spellings, a MODAL swap, a
one-sided broadening, a marker whose SCOPE moved, a CONDITION, a LANGUAGE, and
a pair sharing no frame. Each is a shape this module already refuses, and none
of them may become a closure.

Run:  TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest tests/test_14198_value_slot.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.ids import content_hash

#: The issue's own reproduction (its 2026-12-09 launch comment), plus the three
#: other measured pair shapes. The last column is the slot `_value_slot` must
#: report — `None` for the two shapes the PRE-EXISTING value dimension already
#: resolved (`number`, `date`), which is what the fourth column pins: this change
#: must not be the thing that makes them work, and it must not stop them.
SHAPES = [
    ("numeric", "the retention window is 30 days",
     "the retention window is 90 days", None),
    ("date", "the audit deadline is March 3",
     "the audit deadline is June 30", None),
    ("negation", "the reserve is 30 days",
     "the reserve is not 30 days", "negation"),
    ("substitution", "Kestrel deploys to staging",
     "Kestrel deploys to production", "substitution"),
    ("state", "the Robin index is enabled",
     "the Robin index is disabled", "substitution"),
]

#: Shapes the value-slot read must NOT explain — each one already has a
#: recorded reason to stay two claims. The tuple is (prior, candidate, why).
NOT_A_VALUE_SLOT = [
    ("Alice approved the plan", "Bob approved the plan",
     "a changed SUBJECT is a different claim"),
    ("ColdPath Logistics is our delivery partner",
     "NordicFreight is our delivery partner",
     "the doc-01/doc-05 reversal: no shared frame to be one claim in"),
    ("we shipped 3 crates to 2 stores", "we shipped 3 stores to 2 crates",
     "an EXCHANGE of two slots, not a value in one (#5131)"),
    ("we re-sign the contract", "we resign the contract",
     "one word in two spellings — the hyphen is the meaning"),
    ("we run a co-op", "we run a coop",
     "one word in two spellings"),
    ("we may ship friday", "we can ship friday",
     "a MODAL is an operator over the claim, not a value in a slot"),
    ("The deploy failed for Alice", "The deploy failed",
     "a one-sided difference is a BROADENING (#5080)"),
    ("the cache is not the problem, the lock is",
     "the cache is the problem, the lock is not",
     "the negator SCOPE moved — both sides negate"),
    ("we ship if the build passes", "we ship unless the build passes",
     "a CONDITION is not a value"),
    ("the deploy failed", "der deploy ist fehlgeschlagen",
     "a LANGUAGE difference is not a value"),
    ("the gym is open at 6", "the yoga studio opens at 7",
     "no shared frame at all"),
    # ⛔ The two refusals the guards at `_value_slot`'s tail make that NOTHING else
    # witnessed until #15678's review: each mutation (delete the guard) left the whole
    # suite green, so either could have been removed as dead code and the pair it
    # protects would have terminalised a claim whose OBJECT changed.
    ("we shipped it to staging", "we shipped them to staging",
     "a PRONOUN is not a value — the referent is what changed (`_ENTITY_PRONOUNS`)"),
    ("Plover is owned by the Platform team",
     "Plover is owned by the Billing team",
     "a NAMED token is an ENTITY in the slot, not a value (`_proper_nouns`)"),
    # ⛔ And the contiguity half of "one slot": a COUNT of differing tokens admitted
    # this pair while its two differences sit in two separate slots — two facts about
    # one frame, so closing the older claim terminalises a claim that is still true.
    ("we shipped the blue box to the east hub",
     "we shipped the red box to the west hub",
     "TWO slots differ — two claims, not one value in two"),
]


def _decide(prior: str, candidate: str, *, entity: str | None = None,
            date: str = "2026-12-09"):
    from tortoise import extractor_v2 as v2

    mentions = [entity] if entity else []
    return v2.classify_consolidation(
        {"content": candidate, "about_entities": mentions},
        [{"id": "pt_prior", "content": prior, "kind": "statement"}],
        entity_mentions=mentions, current_date=date)


@pytest.mark.parametrize(("shape", "prior", "candidate", "expected_slot"), SHAPES)
def test_a_value_change_in_the_slot_is_an_update_and_still_never_a_fold(
        shape, prior, candidate, expected_slot):
    """All four measured shapes resolve, and none of them can be FUSED.

    One assertion per SHAPE: the decision is the functionality, and the fold
    refusal is the D12 guard the closure must not weaken. The slot column is
    asserted too, because it is the predicate the ladder consulted — deleting
    the arm leaves `negation`/`substitution`/`state` back at `ADD`, and widening
    it would give `numeric`/`date` a second reason to update that the pre-#14198
    ladder never needed.
    """
    from tortoise import extractor_v2 as v2

    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "UPDATE", (shape, d.decision, d.near_miss)
    assert d.reason == "value_change", (shape, d.reason)
    slot, explains = v2._value_slot(prior, candidate)
    assert slot == expected_slot, (shape, slot, expected_slot)
    if slot is not None:
        assert v2._boundary(prior, candidate)[1] <= explains, (
            shape, "the read may only explain an identity difference it read")
    # D12/§16.4: closure RETAINS the older claim; a fusion would destroy it.
    assert not v2.fold_allowed(prior, candidate), (shape, "FOLDED a rival")
    if expected_slot is not None:
        # The identity-differing shapes: the published never-across predicate
        # keeps its own D12 answer (it asks the FUSION question, not this one),
        # and the ladder's narrower read is what lets the interval close.
        assert not v2.supersede_allowed(prior, candidate), (
            shape, "the published never-across predicate must keep its answer")


@pytest.mark.parametrize(("prior", "candidate", "why"), NOT_A_VALUE_SLOT)
def test_a_shape_the_slot_read_does_not_explain_stays_two_rivals(
        prior, candidate, why):
    """`ADD` — both claims survive — for every shape with a recorded reason.

    ⛔ The mutant this reddens (acceptance 2 of the issue): delete the
    `tokens_a[0][1] != tokens_b[0][1]` subject check and the first row becomes
    `UPDATE`; delete the `only_a`/`only_b` exclusivity check and the crates row
    becomes `UPDATE`; delete `_MODAL_OPERATORS` and the hedge row does. Each was
    run and observed (the PR comment carries the table).
    """
    from tortoise import extractor_v2 as v2

    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "ADD", (why, d.decision)
    assert v2._value_slot(prior, candidate)[0] is None, why
    assert not v2.fold_allowed(prior, candidate), why


# ── END TO END: the decision reaches the closure the write path performs ─────
# A classifier verdict that no producer acts on closes nothing. These two
# captures carry NO declared operator at all — the model says only that the
# reserve's window changed — so the ONLY thing that can close doc-01's claim is
# the ladder reading the content. That is the acceptance the issue asks for
# ("capture → the older claim's interval closed, i.e. CORRECTS present"),
# at the grain this repo can run offline.

RESERVE = "the reserve retention window is 30 days"
RESERVE_REVERSED = "the reserve retention window is not 30 days"
RESERVE_WHEN = "2026-02-03"
REVERSED_WHEN = "2026-03-05"


def _pid(content: str) -> str:
    """The graph id the write path mints for a claim (`pt_` + a 62-char hash)."""
    return f"pt_{content_hash(content)[:62]}"


def _question() -> dict:
    return {
        "question_id": "q14198-slot",
        "haystack_session_ids": ["doc-01", "doc-05"],
        "haystack_dates": [RESERVE_WHEN, REVERSED_WHEN],
        "haystack_sessions": [
            [{"role": "user", "content": f"Record — {RESERVE}",
              "has_answer": True}],
            [{"role": "user", "content": f"Correction — {RESERVE_REVERSED}",
              "has_answer": True}],
        ],
    }


def _model():
    """A model that asserts CONTENT and declares NO operator.

    ⛔ No `NAND`, no `supersedes` ref, no `IMPL`: the only channel that can
    close anything here is `classify_consolidation`.
    """
    def respond(system: str, user: str) -> str:
        if "STORY SUMMARIZER" in system:
            # ⛔ The STORY is what the mapper's prompt carries (the transcript
            # is NOT in it — measured), so the two captures are told apart HERE.
            return (RESERVE_REVERSED if RESERVE_REVERSED in user
                    else RESERVE)
        if "GAP REVIEWER" in system:
            return json.dumps({"entities": [], "events": [], "points": [],
                               "operators": [], "retractions": [],
                               "chain_notes": [], "link_before_create": []})
        if "GRAPH MAPPER" in system:
            # ⛔ Not `"not" in user`: the word also lives inside "Note", so
            # both sessions once emitted the reversed claim and the pair
            # folded as an identical re-assertion instead of the case
            # under test (measured).
            reversed_s = RESERVE_REVERSED in user
            content = RESERVE_REVERSED if reversed_s else RESERVE
            return json.dumps({
                "entities": [{"name": "reserve", "kind": "core:system",
                              "lifecycle": "created", "supersedes": None}],
                "events": [],
                "operators": [],
                "points": [{"content": content, "pointKind": "statement",
                            "about_entities": ["reserve"], "tier": "B",
                            "when": REVERSED_WHEN if reversed_s
                            else RESERVE_WHEN,
                            "quote": content,
                            "search_keys": ["retention window"]}],
            })
        raise AssertionError(f"unexpected system prompt: {system[:60]}")

    class _M:
        def complete(self, *, system: str, user: str) -> str:
            return respond(system, user)

    return _M()


def _fake_search(sdk, embed_list, story, **kw):
    rows = sdk._tortoise_fts_query(query=None, kind="statement",
                                   entity_type="point", limit=20,
                                   include_terminal=False)
    return {"mode": "real", "degraded": False, "reason": None,
            "entities": [], "events": [],
            "points": [{"id": r["id"], "content": r["content"],
                        "kind": "statement",
                        "when": r.get("valid_from") or r.get("when") or ""}
                       for r in rows],
            "queries_run": 1,
            "query_coverage": {"derived": {"points": 20}, "ran": {"points": 20},
                               "failed": {"points": 0}}}


@pytest.fixture
def make_graph(tmp_path, monkeypatch):
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2
    from tortoise.sdk import TortoiseSDK

    made: list = []

    def _make():
        monkeypatch.setattr("tortoise.extractor_v2.search_graph", _fake_search)
        sdk = TortoiseSDK(str(tmp_path / "t14198-slot.db"))
        made.append(sdk)
        return sdk, ingest_haystack_v2(sdk, _question(), model=_model())

    yield _make
    for sdk in made:
        sdk.close()


def test_a_negation_with_no_declaration_closes_the_older_claim(make_graph):
    """doc-05 restates doc-01's claim with the opposite pole; nothing declares
    it. The older interval is closed, both claims are retained, and "what is
    true now" has one answer.

    REDS BEFORE THIS CHANGE: the ladder read the pair as two different claims
    (`_boundary` identity = {negation, scope}), returned `ADD`, and no
    supersession was written — `supersessions_written == 0` and BOTH points
    live, which is exactly the state the issue measured.
    """
    sdk, stats = make_graph()
    assert stats["supersessions_written"] == 1, (
        "the restated claim closed nothing — the pair is back to two rivals")

    scan = lambda include_terminal=False: sdk._tortoise_fts_query(  # noqa: E731
        query=None, kind="statement", entity_type="point", limit=20,
        include_terminal=include_terminal)

    # (1) the older claim is RETAINED and CLOSED, closed at the newer's start.
    ended = [r for r in scan(include_terminal=True) if r["id"] == _pid(RESERVE)]
    assert ended, "the contradicted claim must still be readable (§2.0)"
    old = ended[0]
    assert old["status"] in ("outdated", "superseded"), old["status"]
    assert old.get("valid_to") == REVERSED_WHEN, (
        "the older world-time interval must end where the newer one starts")
    assert old["expired_at"], "the ingestion-time expiry must be stamped"
    assert old["valid_from"] == RESERVE_WHEN

    # (2) the newer claim keeps its interval OPEN.
    live = [r for r in scan() if r["id"] == _pid(RESERVE_REVERSED)]
    assert live, "the newer claim is the current one and must be retrievable"
    assert live[0].get("valid_to") in (None, ""), "the newer interval stays open"

    # (3) "what is true now" gets ONE answer; "what did we believe before" still
    # returns the old one through the CORRECTS chain — which is also the proof
    # the edge exists.
    current_ids = {r["id"] for r in scan()}
    assert _pid(RESERVE) not in current_ids
    assert _pid(RESERVE_REVERSED) in current_ids
    hist = sdk.get_historical_knowledge(_pid(RESERVE_REVERSED), "2026-02-20")
    assert hist["found"] is True
    assert hist["valid_point"]["id"] == _pid(RESERVE)
    assert [e["id"] for e in hist["chain"]] == [
        _pid(RESERVE_REVERSED), _pid(RESERVE)]
