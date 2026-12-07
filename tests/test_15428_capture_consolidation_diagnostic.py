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
