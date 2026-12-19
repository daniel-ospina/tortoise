"""#14198 / Decision A — contradiction versus explicit same-person reversal.

Decision A (owner comment 7678345438) supersedes the blanket dated-contradiction
closure: an implicit contradiction stays competing evidence (a NAND, both claims
live); only an explicit same-person correction or reversal supersedes, and it
preserves the replaced claim. Arrival order alone never settles a supersession.

These tests drive S5 (`execute_embed`) and the deterministic classifier with
controlled proposals — no model, no graph needed for the policy checks.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2
from tortoise.ids import content_hash

CERT = "Northbridge customers prefer Stripe for payments"
NEG = "Northbridge customers do not prefer Stripe for payments"
REVERSAL = "We no longer prefer Stripe for payments; we now use Adyen."
PRIOR_ID = "pt_" + content_hash(CERT)[:62]
PARTIAL = {"derived": {"points": 1}, "ran": {"points": 0}, "failed": {"points": 0}}
RESOLVED = {"derived": {"points": 1}, "ran": {"points": 1}, "failed": {"points": 0}}


def _statement(content: str, *, when: str | None = "2026-02-15",
               source_ref: str = "doc-a", **extra) -> dict:
    row = {"content": content, "pointKind": "statement",
           "about_entities": ["Northbridge"], "quote": content,
           "search_keys": ["payments"], "source_ref": source_ref}
    if when:
        row["when"] = when
    row = {**row, **extra}
    return row


def _search(*, when: str = "2026-01-15", source_ref: str = "doc-a",
            coverage: dict = RESOLVED) -> dict:
    return {"points": [{"id": PRIOR_ID, "content": CERT, "kind": "statement",
                        "when": when, "source_ref": source_ref}],
            "query_coverage": coverage}


def _run(embed: dict, *, search: dict, session_date: str = "2026-02-15") -> dict:
    return v2.execute_embed(embed, search, session_id="s2",
                            session_date=session_date)


@pytest.mark.parametrize("coverage", [RESOLVED, PARTIAL],
                         ids=["resolved", "partial"])
@pytest.mark.parametrize("source_b", ["doc-a", "doc-b"],
                         ids=["same-author", "different-author"])
def test_declared_cross_capture_contradiction_stays_competing_evidence(
        coverage, source_b):
    """A declared NAND is an implicit contradiction: it keeps the attack edge
    and never closes the prior claim's interval (no supersession)."""
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(NEG, source_ref=source_b)],
         "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
        search=_search(coverage=coverage))
    assert out["supersessions"] == [], out["supersessions"]
    assert out["payload"]["supersessions"] == []
    ops = out["payload"]["operators"]
    assert len(ops) == 1 and ops[0]["op_type"] == "NAND", ops
    assert {ops[0]["src"], ops[0]["dst"]} == {_pid(NEG), PRIOR_ID}, ops


@pytest.mark.parametrize("inverted", [False, True], ids=["new-first", "prior-first"])
def test_the_other_emission_order_is_symmetric(inverted):
    src, dst = (CERT, NEG) if inverted else (NEG, CERT)
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(NEG)],
         "operators": [{"op_type": "NAND", "src": src, "dst": dst}]},
        search=_search())
    assert out["supersessions"] == []
    ops = out["payload"]["operators"]
    assert len(ops) == 1 and ops[0]["op_type"] == "NAND", ops
    assert {ops[0]["src"], ops[0]["dst"]} == {_pid(NEG), PRIOR_ID}, ops


def test_backfill_and_unordered_pairs_never_supersede_on_arrival_order():
    """World time and arrival order do not turn an implicit contradiction into
    a supersession: the NAND stays competing evidence in every direction."""
    for prior_when in ("2026-03-15", ""):
        out = _run(
            {"entities": [], "events": [],
             "points": [_statement(NEG, when="2026-02-15")],
             "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
            search=_search(when=prior_when))
        assert out["supersessions"] == [], (prior_when, out["supersessions"])
        assert [o["op_type"] for o in out["payload"]["operators"]] == ["NAND"]
    # Undated on both sides: still no supersession.
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(NEG, when=None)],
         "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
        search=_search(when=""))
    assert out["supersessions"] == []
    assert [o["op_type"] for o in out["payload"]["operators"]] == ["NAND"]


def test_explicit_same_person_reversal_supersedes_and_is_same_channel():
    """Explicit same-person reversal supersedes via the point-level ref and
    preserves history (CORRECTS record), with no competing NAND."""
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(REVERSAL, supersedes=CERT)],
         "operators": []},
        search=_search())
    assert len(out["supersessions"]) == 1, out["supersessions"]
    rec = out["supersessions"][0]
    assert rec["superseded"] == PRIOR_ID and rec["supersedes_by"] == _pid(REVERSAL)
    assert out["payload"]["operators"] == []


def test_explicit_reversal_across_different_sources_is_refused_and_keeps_conflict():
    """#14924: one party cannot replace another party's account — the attempt
    becomes competing evidence instead."""
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(REVERSAL, source_ref="doc-b", supersedes=CERT)],
         "operators": []},
        search=_search(source_ref="doc-a"))
    assert out["supersessions"] == []
    ops = out["payload"]["operators"]
    assert len(ops) == 1 and ops[0]["op_type"] == "NAND", ops
    assert {ops[0]["src"], ops[0]["dst"]} == {_pid(REVERSAL), PRIOR_ID}


def test_repeat_does_not_supersede_even_with_a_supersedes_ref():
    """A correction that repeats the prior's own value is not a reversal."""
    prior = "The travel booking window is 14 days."
    correction = ("The travel booking window is 14 days; the printed seven was "
                  "a printing error and 14 has applied since January 1.")
    prior_id = "pt_14"
    search = {"points": [{"id": prior_id, "content": prior, "kind": "statement",
                          "when": "2026-01-01", "source_ref": "doc-a"}],
              "query_coverage": RESOLVED}
    out = _run(
        {"entities": [], "events": [],
         "points": [_statement(correction, when="2026-04-01", quote=correction,
                               source_ref="doc-a", supersedes=prior)],
         "operators": []},
        search=search, session_date="2026-04-01")
    assert out["supersessions"] == []
    assert any("repeat" in w for w in out["warnings"]), out["warnings"]


def test_writing_24_as_twenty_four_is_a_repeat_not_an_update():
    prior = "The crate contains twenty-four jars."
    cand = "The crate contains 24 jars."
    d = v2.classify_consolidation(
        {"content": cand, "about_entities": ["crate"]},
        [{"id": "pt_old", "content": prior, "when": "2026-01-01",
          "about_entities": ["crate"]}],
        entity_mentions=["crate"], current_date="2026-04-01")
    assert d.decision != "UPDATE", d
    assert d.decision == "NOOP", d


def test_explicit_retraction_is_a_deletion_and_keeps_the_claim_recorded():
    out = _run(
        {"entities": [], "events": [], "points": [],
         "operators": [], "retractions": [{"content": CERT}]},
        search=_search())
    assert out["supersessions"] == []
    assert [d["point_id"] for d in out["deletions"]] == [PRIOR_ID]


def test_declared_support_and_undeclared_reversal_close_nothing():
    for operators in ([{"op_type": "IMPL", "src": NEG, "dst": CERT}], []):
        out = _run(
            {"entities": [], "events": [],
             "points": [_statement(NEG)], "operators": operators},
            search=_search())
        assert out["supersessions"] == []
        assert not any(o["op_type"] == "CORRECTS"
                       for o in out["payload"]["operators"])


def _pid(content: str) -> str:
    return f"pt_{content_hash(content)[:62]}"
