"""#15428 — a capture receipt must say WHY two contradictory claims were not related.

The defect the issue reports is not that the classifier decided *"unrelated"*: it
is that **the answer is not recoverable after the fact**. Two contradictory
claims are stored, both live, with `relationships: []` on both — and that
observable is IDENTICAL whether

  * the prior was **never retrieved** (S3 handed the classifier nothing), or
  * the prior **was** retrieved and the value-difference test declined (`ADD`).

Every investigation of #15428 guessed between those two, and two of the guesses
on the issue were wrong because the guess could not be checked. What makes it
checkable is small and was already computed on every capture: the size of the
prior set `classify_consolidation` was handed, and its `DecisionRecord` per
candidate (`decision`, `reason`, `overlap`). Both were discarded at the receipt.

So this file pins the two things that turn the question into a read:

1. **the wiring** — a real capture (`sdk._capture_session` → `extract_session_v2`
   → receipt) carries the block at all. Without it the seam is absent and a
   reader is back to guessing;
2. **the discrimination** — with no priors the receipt says `priors.points: 0`
   and carries no decision, and with priors it says `priors.points: N` beside
   the decision that was taken. Those two receipts must not read alike, or the
   diagnostic has not met the issue's target ("each silent run must say *why*").

Also pinned, because it is a bound rather than a nicety: the rows carry the
decision, its reason code, the overlap and the matched id — **never the
candidate's text**, and `query_results` rides by COUNT only (its producer's keys
are `<leg>:<query text>`). The receipt is serialized on the hosted lane.

Run: `TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
tests/test_15428_capture_consolidation_diagnostic.py -q`
(embedded lane — no graph server needed).
"""

from __future__ import annotations

import json

import pytest


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)


def _fake_model(embed: dict):
    """A deterministic v2 stand-in (S1 story → S2 embed list → S4 nothing)."""

    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Fenwicklow deploys to staging."
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": []})
            return json.dumps(embed)

    return _Model


def test_a_capture_receipt_carries_the_consolidation_diagnostic(monkeypatch,
                                                               tmp_path):
    """⛔ Acceptance, end to end through the real pipeline.

    FAILS while the receipt stops at the point count: the run adjudicated a
    candidate and the receipt cannot say so, nor how many priors it was judged
    against — the shape that made #15428 un-investigable. Reachable in this
    fixture: the embed list below carries exactly one point, so a run that
    adjudicated nothing is a wiring defect, not an empty input.
    """
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setattr(sdk_mod, "_V2SessionMock", _fake_model({
        "entities": [],
        "events": [],
        "points": [{"content": "Fenwicklow deploys to staging.",
                    "pointKind": "statement",
                    "about_entities": [],
                    "quote": "Fenwicklow deploys to staging."}],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }))
    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
    receipt = sdk._capture_session([{"role": "user",
                                    "content": "Fenwicklow deploys to staging."}])
    assert receipt.get("errors") == [], receipt.get("errors")

    diag = receipt["stats"]["step_witness"]["consolidation"]
    # The prior set the classifier was handed, as a REPORTED number (this lane
    # is embedded, so the search cannot run — the count is 0 and the search block
    # says why, which is the whole point: 0 here is a measurement, not silence).
    assert diag["priors"]["points"] == 0, diag
    assert receipt["stats"]["step_witness"]["search"]["mode"], (
        "a zero prior count must be readable beside the lookup's own state")
    # …and the candidate that WAS adjudicated is on the record with its verdict.
    rows = diag["candidates"]
    assert [r["surface"] for r in rows] == ["point"], rows
    assert rows[0]["decision"] in {"ADD", "UPDATE", "NOOP", "MERGE"}, rows
    assert "prior_id" in rows[0] and "overlap" in rows[0], rows
    assert diag["decisions"].get(rows[0]["decision"]) == 1, diag


def test_the_two_silent_shapes_do_not_read_alike():
    """⛔ The issue's own acceptance: `priors=0` (retrieval) vs
    `priors=N, decision=ADD reason=…` (decision) must be distinguishable from
    the receipt alone.

    FAILS while the receipt carries neither — those two runs are the same
    receipt today, which is exactly why #15428 needed a human re-deriving the
    answer twice by measurement and got it wrong once.
    """
    from tortoise.sdk import _capture_stats_with_step_witness

    def _receipt(priors: dict, candidates: list[dict]) -> dict:
        return _capture_stats_with_step_witness(
            {"stats": {}, "search": {}, "payload": None,
             "consolidation": {"priors": priors, "candidates": candidates}},
            committed=0)["step_witness"]

    # (a) retrieval: the classifier was handed an EMPTY prior set.
    retrieval = _receipt({"points": 0, "entities": 3, "events": 0}, [])
    # (b) decision: the prior was in front of it and it still said ADD.
    decision = _receipt({"points": 1, "entities": 3, "events": 0}, [{
        "surface": "point", "decision": "ADD", "reason": "",
        "overlap": 0.21, "prior_id": "",
        # A field the extractor must never leak onto a receipt: the candidate's
        # own text (the same bound the VET surface is projected through).
        "content": "Fenwicklow deploys to production.",
    }])

    assert retrieval["consolidation"]["priors"]["points"] == 0
    assert retrieval["consolidation"]["decisions"] == {}
    assert retrieval["consolidation"]["candidates"] == []
    assert decision["consolidation"]["priors"]["points"] == 1
    assert decision["consolidation"]["decisions"] == {"ADD": 1}
    assert decision["consolidation"]["candidates"][0]["decision"] == "ADD"
    assert retrieval != decision
    # The bound: no candidate text reaches the receipt.
    assert "content" not in decision["consolidation"]["candidates"][0]
    assert "Fenwicklow" not in json.dumps(decision)


def test_the_per_leg_query_split_is_written_not_inferred():
    """#14691's report had to INFER the point leg's share of the shared query
    budget from the map's ordering, because `search_graph` computes
    `query_coverage` and nothing stored it.

    FAILS while the receipt carries only the TOTAL `queries_run`: a run whose
    point leg never ran is then indistinguishable from one where it ran last —
    which is the budget question the next lane was told to answer by inference.
    """
    from tortoise.sdk import _capture_stats_with_step_witness

    witness = _capture_stats_with_step_witness({
        "stats": {}, "payload": None,
        "search": {"mode": "docker", "degraded": False, "queries_run": 15,
                   "entities": [], "points": [], "events": [],
                   "query_coverage": {"derived": {"object": 3, "point": 4},
                                      "ran": {"object": 3, "point": 1},
                                      "failed": {"object": 0, "point": 3}},
                   # The producer's keys are `<leg>:<query text>` — they must
                   # not ride the receipt, only their counts.
                   "query_results": {"ran": ["point:Fenwicklow deploys…"],
                                     "failed": ["point:Zorblat ships…"]}},
    }, committed=0)["step_witness"]

    assert witness["search"]["query_coverage"]["ran"]["point"] == 1
    assert witness["search"]["query_coverage"]["failed"]["point"] == 3
    assert witness["search"]["query_results"] == {"ran": 1, "failed": 1}
    assert "Zorblat" not in json.dumps(witness), (
        "query keys carry the extraction's own text — counts only")


# ── #15628: the six-pair harness, and the near-miss that makes it readable ──
#
# #15628 was filed on one instrument reading: *"192 candidate statements were
# returned … the comparison step then looked at only 2 of those 192 … both of
# those two were scored as unrelated (zero overlap)"*. Two things in the code
# say that reading could not be taken at face value:
#
#  1. `classify_consolidation` scans the WHOLE prior set per candidate — there is
#     no cap on `priors` (only the RENDER of the prompt is capped, and the
#     classifier never reads the render). So "looked at 2 of 192" cannot be the
#     prior set: it is a count of ROWS (`candidates`, `#15428`) — one per
#     adjudicated candidate PER SURFACE (`point`, `operator_endpoint`) — and not a
#     count of the statements the capture extracted. A candidate the point loop
#     SKIPS mints no row at all (its drop doors `continue` before the row is
#     appended, e.g. the intra-batch duplicate door), so the point rows are at
#     most the extracted statements and the row total says nothing on its own
#     about how many statements there were.
#  2. On `ADD` the row's `overlap` is the RECORD DEFAULT (0.0), not a
#     measurement — so "both scored as unrelated (zero overlap)" is what every
#     ADD row says, including an ADD whose closest prior overlapped 0.86.
#
# What the receipt could NOT say is the one thing the issue turns on: was the
# conflicting prior ABSENT from the set (retrieval) or PRESENT and refused
# (decision)? These tests pin the answer for the pair shapes the repo already
# measures (#14198), plus a #5006 attachment refusal that an earlier version of
# the refusal-code helper reported as `value_same` (review of #15632, P2).


_NEAR_PRIOR = {"id": "pt_prior", "content": "Fenwicklow retention window is 30 days.",
               "when": "2026-12-01", "about_entities": ["Fenwicklow"]}
# An id-bearing prior the candidate shares no entity or value with — used to give
# the set TWO members, this one FIRST, so "the best prior the set offered" is
# discriminated from "the first prior the loop happened to visit".
_UNRELATED_PRIOR = {"id": "pt_unrelated",
                    "content": "Zorblat ships the newsletter on Tuesdays.",
                    "when": "2026-12-01", "about_entities": ["Zorblat"]}
# A prior whose two SLOTS hold the tokens the candidate's two slots hold the
# other way round: `_role_inversion` refuses it (#5131), and `_value_slot`
# refuses it too — a token both sides carry is an exchange, not a substitution.
_EXCHANGE_PRIOR = {"id": "pt_prior",
                   "content": "Fenwicklow ships 3 crates to 2 stores.",
                   "when": "2026-12-01", "about_entities": ["Fenwicklow"]}


def _pair_exchange(content: str):
    from tortoise import extractor_v2 as v2

    return v2.classify_consolidation({"content": content}, [_EXCHANGE_PRIOR],
                                     entity_mentions=["Fenwicklow"],
                                     current_date="2026-12-09")


def _pair(content: str, date: str = "2026-12-09"):
    from tortoise import extractor_v2 as v2

    return v2.classify_consolidation({"content": content}, [_NEAR_PRIOR],
                                     entity_mentions=["Fenwicklow"],
                                     current_date=date)


def test_the_pair_shapes_decide_and_record_why():
    """The issue's own target 4, at the coarsest grain that is functional.

    Pair shapes against ONE prior, each in its own classifier call: the ones the
    ladder RELATES — a numeric change, a NEGATION and a NOUN SUBSTITUTION (the
    last two are #14198's own acceptance, and they were `ADD` before it), and an
    identical re-assertion (NOOP) — plus the ones it refuses at high overlap (a
    changed SUBJECT, which is a different claim rather than a new value, and two
    slots whose contents are EXCHANGED) — plus an ADD whose closest prior shares
    nothing with it, refused at ZERO overlap (a refusal, but not a close one).
    No count: this docstring carried one and it went stale when the last shape
    was added. ⚠️ The ABSENCE shape — no
    prior compared at all, `near_miss is None` — is pinned separately in
    `test_an_empty_prior_set_does_not_read_as_a_refusal`. One assertion per
    SHAPE, not per gate: what is pinned is the outcome and the code that
    explains it, never how the ladder is built.

    ⚠️ #14198 re-pointed this harness's two CLOSE-REFUSAL carriers. The
    negation and the `days`→`weeks` substitution it used to carry are now
    `UPDATE` by that issue's decision, so they carry the acceptance instead
    and the refusals are carried by shapes the value-slot read does not reach
    (`_value_slot` returns None for both): a different SUBJECT, and two slots
    whose contents are EXCHANGED (#5131 — an argument moved, not a value
    replaced).

    ⛔ Review of #15632 (P3): every case here compares against ONE prior, so the
    max-selection that picks the BEST one was exercised only with a set of size
    one and could regress to "keep the first prior scanned" with this file green.
    The last blocks below hand it two priors with the unrelated one FIRST, then
    three with an unrelated prior trailing as well — so "first prior scanned
    wins" and "last prior scanned wins" each redden.
    """
    update = _pair("Fenwicklow retention window is 90 days.")
    assert update.decision == "UPDATE", update.decision
    assert update.prior_id == "pt_prior"
    assert update.near_miss is None, "a decision that matched needs no near-miss"

    fold = _pair("Fenwicklow retention window is 30 days.")
    assert fold.decision == "NOOP", fold.decision
    assert fold.near_miss is None, "a fold matched too"

    # #14198's two shapes — the ones that used to be two live rivals with no
    # marker. They are the DECISION now, and they publish no near-miss because
    # nothing was refused.
    negation = _pair("Fenwicklow retention window is not 30 days.")
    substitution = _pair("Fenwicklow retention window is 30 weeks.")
    for row in (negation, substitution):
        assert row.decision == "UPDATE", (row.decision, row.near_miss)
        assert row.prior_id == "pt_prior"
        assert row.near_miss is None, "a decision that matched needs no near-miss"

    # The close REFUSALS — shapes `_value_slot` does not explain.
    other_subject = _pair("Zorblat retention window is 30 days.")
    exchanged = _pair_exchange("Fenwicklow ships 3 stores to 2 crates.")
    far = _pair("Zorblat ships the newsletter on Tuesdays.")
    for row in (other_subject, exchanged, far):
        assert row.decision == "ADD", row.decision
        assert row.near_miss is not None, "an ADD over a prior set must say why"

    # The near-miss is a MEASUREMENT: the two close refusals are close, and the
    # pair that shares nothing with its prior is refused at ZERO overlap. Before
    # #15628 all four printed `overlap=0.0`. ⚠️ `far` is a REFUSAL at 0.0, not an
    # absence — and NOT an entity-gate one: `_entity_gate` returns True for this
    # pair, and the code it carries is `identity`, minted by `_boundary`'s
    # substitution dimension (`substituted_content`; see `_identity_differences`).
    # The absence shape (`near_miss is None`) is a different test.
    assert other_subject.near_miss["overlap"] >= 0.6, other_subject.near_miss
    assert exchanged.near_miss["overlap"] >= 0.6, exchanged.near_miss
    assert far.near_miss["overlap"] == 0.0, far.near_miss
    assert other_subject.near_miss != far.near_miss, (
        "a close refusal and a zero-overlap one must not serialise identically")

    # A #5006 attachment refusal — the same claim re-asserted with a WIDER entity
    # set — is refused by the fold's attachment guard, NOT by the value test.
    # Review of #15632 (P2): an earlier version reported this as `value_same`,
    # which sent the next lane after the value dimension on a pair whose value is
    # identical.
    from tortoise.extractor_v2 import _NEAR_MISS_CODES, classify_consolidation

    same = "Alice owns the deploy key."
    wider = classify_consolidation(
        {"content": same, "about_entities": ["alice", "bob"]},
        [{"id": "pt_att", "content": same, "about_entities": ["alice"]}],
        entity_mentions=["alice", "bob"], current_date="2026-12-09")
    assert wider.decision == "ADD", wider.decision
    assert wider.near_miss["refused"] == "attachments", wider.near_miss
    assert wider.near_miss["overlap"] == 1.0, wider.near_miss

    # …and it names the rung that refused, from the extractor's closed set.
    for row in (other_subject, exchanged, far):
        assert row.near_miss["refused"] in _NEAR_MISS_CODES, row.near_miss
        assert row.near_miss["priors"] == 1, row.near_miss
    # ⛔ TWO priors, the unrelated one FIRST: the record carries the BEST prior's
    # overlap and the code of the gate that refused IT. A max-selection that kept
    # the first prior visited would report overlap 0.0 and `no_entity` here.
    two = classify_consolidation(
        {"content": "Zorblat retention window is 30 days."},
        [_UNRELATED_PRIOR, _NEAR_PRIOR],
        entity_mentions=["Fenwicklow"], current_date="2026-12-09")
    assert two.decision == "ADD", two.decision
    assert two.near_miss["priors"] == 2, two.near_miss
    assert two.near_miss["overlap"] == other_subject.near_miss["overlap"], (
        "the near-miss must carry the BEST prior's overlap, not the first "
        "one scanned", two.near_miss, other_subject.near_miss)
    assert two.near_miss["refused"] == "identity", two.near_miss
    # ⛔ Review of #15632 (P3, second round): the case above puts the best prior
    # LAST, so it kills "first prior scanned wins" but leaves a max-selection that
    # simply OVERWROTE on every visit ("last scanned wins") green. The same set
    # with an unrelated prior TRAILING as well puts the best prior in the MIDDLE:
    # an unconditional overwrite reports overlap 0.0 / `no_entity` here and reddens.
    three = classify_consolidation(
        {"content": "Zorblat retention window is 30 days."},
        [_UNRELATED_PRIOR, _NEAR_PRIOR,
         {**_UNRELATED_PRIOR, "id": "pt_unrelated_late"}],
        entity_mentions=["Fenwicklow"], current_date="2026-12-09")
    assert three.decision == "ADD", three.decision
    assert three.near_miss["priors"] == 3, three.near_miss
    assert three.near_miss["overlap"] == other_subject.near_miss["overlap"], (
        "the near-miss must carry the BEST prior's overlap, not the last one "
        "scanned", three.near_miss, other_subject.near_miss)
    assert three.near_miss["refused"] == "identity", three.near_miss
    # ⛔ Both close refusals above are the #5080 identity boundary — the
    # mechanism #14198 now reads a NARROWER question from
    # (`_value_slot`) without weakening it. Naming it here is the point of the
    # record; an implementation that stopped naming it would leave the next
    # investigation guessing again.
    assert other_subject.near_miss["refused"] == "identity", \
        other_subject.near_miss
    assert exchanged.near_miss["refused"] == "identity", exchanged.near_miss


def test_an_empty_prior_set_does_not_read_as_a_refusal():
    """`priors=0` (nothing to compare) and `priors=1, refused=…` (compared and
    declined) are different diagnoses — retrieval vs decision, the distinction
    #15428 exists for. `near_miss is None` is the first; a dict is the second."""
    from tortoise import extractor_v2 as v2

    empty = v2.classify_consolidation({"content": "Fenwicklow folds."}, [])
    assert empty.decision == "ADD"
    assert empty.near_miss is None, "no prior was compared — not a refusal"
    assert empty.evidence == "no prior match"

    refused = _pair("Fenwicklow retention window is 60 days.", date="2026-11-01")
    assert refused.decision == "ADD"
    assert refused.near_miss["refused"] == "not_later", refused.near_miss
    assert "no prior match" not in refused.evidence, (
        "the evidence string may not claim an absence when a prior was refused")

    # ⛔ The 0.0 branch: an ADD that DID compare priors may not claim "no prior
    # match" just because the best one scored zero — that is the same
    # absence/measurement confusion this whole record exists to remove.
    far = _pair("Zorblat ships the newsletter on Tuesdays.")
    assert far.near_miss is not None and far.near_miss["priors"] == 1
    assert "no prior match" not in far.evidence, far.evidence
    assert "overlap 0.00" in far.evidence, far.evidence


def test_the_near_miss_rides_the_receipt_without_carrying_text():
    """The #15428 bound still holds: the row carries numbers, codes and ids —
    never the candidate's or the prior's text, and a FOREIGN `near_miss` (a stub
    extractor, a replayed block, an older producer) is projected, not passed
    through."""
    from tortoise.sdk import _capture_stats_with_step_witness

    witness = _capture_stats_with_step_witness({
        "stats": {}, "search": {}, "payload": None,
        "consolidation": {"priors": {"points": 192}, "candidates": [{
            "surface": "point", "decision": "ADD", "reason": "",
            "overlap": 0.0, "prior_id": "",
            "near_miss": {"overlap": 0.857, "refused": "identity",
                          "priors": 192},
        }]},
    }, committed=0)["step_witness"]

    row = witness["consolidation"]["candidates"][0]
    assert row["near_miss"] == {"overlap": 0.857, "refused": "identity",
                                "priors": 192}, row

    # A foreign shape is projected member by member, and one whose members are
    # all unusable is DROPPED — a near-miss that was never measured must not
    # appear as one.
    foreign = _capture_stats_with_step_witness({
        "stats": {}, "search": {}, "payload": None,
        "consolidation": {"priors": {"points": 1}, "candidates": [{
            "surface": "point", "decision": "ADD", "near_miss": {
                "overlap": "high", "refused": "x" * 500,
                "priors": -3,
                "text": "Fenwicklow retention window is 30 days."},
        }]},
    }, committed=0)["step_witness"]
    row = foreign["consolidation"]["candidates"][0]
    assert "near_miss" not in row, row
    assert "Fenwicklow" not in json.dumps(foreign)

    # ⛔ MEMBERSHIP, NOT LENGTH: a short string that is not a code from the
    # producer's closed set is dropped too — a length cap alone would forward
    # any 40-character prose under a name a reader treats as a refusal code.
    not_a_code = _capture_stats_with_step_witness({
        "stats": {}, "search": {}, "payload": None,
        "consolidation": {"priors": {"points": 1}, "candidates": [{
            "surface": "point", "decision": "ADD",
            "near_miss": {"overlap": 0.5, "refused": "a fabricated reason",
                          "priors": 1},
        }]},
    }, committed=0)["step_witness"]
    assert "refused" not in not_a_code["consolidation"]["candidates"][0][
        "near_miss"], not_a_code


def test_the_near_miss_reaches_the_consolidation_row(monkeypatch):
    """The JOIN — the one thing that puts `near_miss` on a capture's diagnostic.

    ⛔ Review of #15632 (P1): the two `**({"near_miss": …} if … else {})` spreads
    at the row-minting sites were covered by NOTHING — deleting both left every
    test green, so the whole deliverable could vanish with CI green. This drives
    the real `extract_session_v2` point loop with a stubbed S3 so a prior exists,
    and asserts the EMITTED ROW carries the near-miss. Removing the POINT-loop
    spread reddens this and only this.

    ⚠️ The SECOND row-minting site — the `operator_endpoint` surface, whose row is
    built in exactly the same way — is covered by NOTHING in this repo, so its
    copy of the spread can still be deleted with the suite green. Disclosed
    rather than implied away: this test pins the point surface only.

    The embedded lane cannot reach here (it has no searchable backend, so
    `priors["points"]` is 0 and the falsy arm is taken) — which is exactly why
    the stub is `search_graph` itself rather than a fixture.
    """
    from tortoise import extractor_v2 as v2

    embed = {"entities": [], "events": [],
             "points": [{"content": "Fenwicklow is not a staging system in Frankfurt.",
                         "pointKind": "statement",
                         "about_entities": ["Fenwicklow"],
                         "quote": "Fenwicklow is not a staging system in Frankfurt."}],
             "operators": [], "chain_notes": [], "link_before_create": [],
             "relations": []}

    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "Fenwicklow deploys to staging."
            if "ENTITY RESOLUTION" in system:
                return json.dumps({"resolutions": [], "new": []})
            return json.dumps(embed)

    prior = {"id": "pt_prior", "content": "Fenwicklow is a staging system.",
             "kind": "statement"}
    monkeypatch.setattr(v2, "search_graph", lambda *a, **k: {
        "mode": "docker", "degraded": False, "reason": None,
        "entities": [], "points": [dict(prior)], "events": [], "queries_run": 1,
        "point_query_groups": [["pt_prior"]],
        "query_coverage": {"derived": {}, "ran": {}, "failed": {}},
        "query_results": {"ran": [], "failed": []},
        "structural_prior": {"entities": 0, "seeds_capped": False, "rows": 0,
                             "rows_capped": False, "error": None, "ran": True}})

    out = v2.extract_session_v2(
        _Model(), [{"role": "user",
                    "content": "Fenwicklow is not a staging system in Frankfurt."}],
        session_id="s-near-miss", session_date="2026-12-09")

    diag = out["consolidation"]
    assert diag["priors"]["points"] == 1, diag
    rows = [r for r in diag["candidates"] if r["surface"] == "point"]
    assert rows, diag
    row = rows[0]
    assert row["decision"] == "ADD", row
    assert "near_miss" in row, (
        "the row-minting site dropped the near-miss — the receipt is back to "
        f"being unreadable: {row}")
    assert row["near_miss"]["refused"] in v2._NEAR_MISS_CODES, row
    assert row["near_miss"]["priors"] == 1, row


def test_the_gates_and_the_band_are_named_by_a_case_here():
    """The three codes THIS file has no other case for (#15632 P2/re-review P3).

    A code a reader finds in `_NEAR_MISS_CODES` but can never see printed is a
    wrong map. This file produces `identity`, `not_later` and `attachments`
    elsewhere; the gates and the revision band needed cases of their own, and
    these are they. `value_difference` and `below_noop_band` are the fold rung's
    own refusals and are NOT established reachable here — that gap is disclosed
    in `extractor_v2._NEAR_MISS_CODES`, not papered over by the name above.
    """
    from tortoise.extractor_v2 import classify_consolidation as decide

    # (a) the entity gate: the candidate's mention is nowhere in the prior, and
    #     the two claims overlap too little to fold on the band alone
    no_entity = decide(
        {"content": "Alice owns the deploy key."},
        [{"id": "pt_a", "content": "Carol administers the signing key.",
          "about_entities": ["carol"]}],
        entity_mentions=["team"], current_date="2026-12-09")
    assert no_entity.near_miss["refused"] == "no_entity", no_entity.near_miss

    # (b) the attribute gate: both sides carry search_keys and they are disjoint
    no_attribute = decide(
        {"content": "Retention thirty days audit trail summary.",
         "about_entities": ["prod"], "search_keys": ["storage"]},
        [{"id": "pt_b", "content": "Retention is thirty days for audit logs.",
          "about_entities": ["prod"], "search_keys": ["retention"]}],
        entity_mentions=["prod"], current_date="2026-12-09")
    assert no_attribute.near_miss["refused"] == "no_attribute", \
        no_attribute.near_miss

    # (c) the revision band: the value moved but too little of the claim did
    band = decide(
        {"content": "Retention window is 30 days and applies to logs.",
         "about_entities": ["prod"]},
        [{"id": "pt_c", "content": "Retention window is 30 days.",
          "about_entities": ["prod"]}],
        entity_mentions=["prod"], current_date="2026-12-09")
    assert band.near_miss["refused"] == "band", band.near_miss
