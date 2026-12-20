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
from tortoise.commit_ops import apply_payload_conflicts, remap_conflict_point_refs
from tortoise.commit_schema import (
    MAX_OPERATORS,
    ConflictRecord,
    compute_client_commit_id,
    validate_payload_dict,
)
from tortoise.ids import content_hash

CERT = "Northbridge customers prefer Stripe for payments"
NEG = "Northbridge customers do not prefer Stripe for payments"
REVERSAL = "We no longer prefer Stripe for payments; we now use Adyen."
PRIOR_ID = "pt_" + content_hash(CERT)[:62]
_ENTITIES = [{"name": "Northbridge", "kind": "core:other"}]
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
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(NEG, source_ref=source_b)],
         "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
        search=_search(coverage=coverage))
    assert out["supersessions"] == [], out["supersessions"]
    assert out["payload"]["supersessions"] == []
    assert out["payload"]["operators"] == []
    conflicts = out["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["src"] == _pid(NEG) and conflicts[0]["dst"] == PRIOR_ID, conflicts
    assert conflicts[0]["direction"] == "unidirectional", conflicts
    res, _ = validate_payload_dict(out["payload"])
    assert res.ok is True, res.errors


@pytest.mark.parametrize("inverted", [False, True], ids=["new-first", "prior-first"])
def test_the_other_emission_order_is_symmetric(inverted):
    src, dst = (CERT, NEG) if inverted else (NEG, CERT)
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(NEG)],
         "operators": [{"op_type": "NAND", "src": src, "dst": dst}]},
        search=_search())
    assert out["supersessions"] == []
    assert out["payload"]["operators"] == []
    conflicts = out["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["src"] == _pid(NEG) and conflicts[0]["dst"] == PRIOR_ID, conflicts
    res, _ = validate_payload_dict(out["payload"])
    assert res.ok is True, res.errors


def test_backfill_and_unordered_pairs_never_supersede_on_arrival_order():
    """World time and arrival order do not turn an implicit contradiction into
    a supersession: the NAND stays competing evidence in every direction."""
    for prior_when in ("2026-03-15", ""):
        out = _run(
            {"entities": _ENTITIES, "events": [],
             "points": [_statement(NEG, when="2026-02-15")],
             "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
            search=_search(when=prior_when))
        assert out["supersessions"] == [], (prior_when, out["supersessions"])
        assert out["payload"]["operators"] == []
        assert len(out["payload"]["conflicts"]) == 1
        assert validate_payload_dict(out["payload"])[0].ok is True
    # Undated on both sides: still no supersession.
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(NEG, when=None)],
         "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
        search=_search(when=""))
    assert out["supersessions"] == []
    assert out["payload"]["operators"] == []
    assert len(out["payload"]["conflicts"]) == 1
    assert validate_payload_dict(out["payload"])[0].ok is True


def test_explicit_same_person_reversal_supersedes_and_is_same_channel():
    """Explicit same-person reversal supersedes via the point-level ref and
    preserves history (CORRECTS record), with no competing NAND."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, supersedes=CERT, supersedes_kind="explicit_reversal")],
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
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="doc-b", supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search=_search(source_ref="doc-a"))
    assert out["supersessions"] == []
    assert out["payload"]["operators"] == []
    conflicts = out["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["src"] == _pid(REVERSAL) and conflicts[0]["dst"] == PRIOR_ID
    res, _ = validate_payload_dict(out["payload"])
    assert res.ok is True, res.errors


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
        {"entities": _ENTITIES, "events": [],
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
        {"entities": _ENTITIES, "events": [], "points": [],
         "operators": [], "retractions": [{"content": CERT}]},
        search=_search())
    assert out["supersessions"] == []
    assert [d["point_id"] for d in out["deletions"]] == [PRIOR_ID]


def test_declared_support_and_undeclared_reversal_close_nothing():
    for operators in ([{"op_type": "IMPL", "src": NEG, "dst": CERT}], []):
        out = _run(
            {"entities": _ENTITIES, "events": [],
             "points": [_statement(NEG)], "operators": operators},
            search=_search())
        assert out["supersessions"] == []
        assert not any(o["op_type"] == "CORRECTS"
                       for o in out["payload"]["operators"])


def _pid(content: str) -> str:
    return f"pt_{content_hash(content)[:62]}"


def test_point_level_supersede_refuses_a_different_document_prior():
    """#14924: a document-provenanced prior refuses a different document's
    explicit reversal. `source_identities` is the graph Source's alias set
    (`_enrich_point_priors`), so one document's id/url compares as one party."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="doc-b",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [{"id": PRIOR_ID, "content": CERT,
                            "kind": "statement", "when": "2026-01-15",
                            "source_ref": "https://docs.example/guide",
                            "source_identities": ["src_abc",
                                                  "https://docs.example/guide"]}],
                "query_coverage": RESOLVED})
    assert out["supersessions"] == []
    assert out["payload"]["operators"] == []
    conflicts = out["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["src"] == _pid(REVERSAL) and conflicts[0]["dst"] == PRIOR_ID
    res, _ = validate_payload_dict(out["payload"])
    assert res.ok is True, res.errors


def test_a_document_mode_capture_of_the_same_document_supersedes():
    """A document-mode capture stamps `session:doc:<contentHash16>`, which names
    the DOCUMENT: the prior Source's contentHash resolves to the same `doc:`
    identity, so the one party's explicit reversal is allowed."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="session:doc:1234abcd",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [{"id": PRIOR_ID, "content": CERT,
                            "kind": "statement", "when": "2026-01-15",
                            "source_ref": "https://docs.example/guide",
                            "source_identities": ["src_abc",
                                                  "https://docs.example/guide",
                                                  "doc:1234abcd"]}],
                "query_coverage": RESOLVED})
    assert len(out["supersessions"]) == 1, out["supersessions"]
    assert out["payload"]["operators"] == []


def test_a_different_document_capture_cannot_supersede_a_document_prior():
    """#14924: another document's capture (`session:doc:<other hash>`) states a
    different document party, so it cannot replace the prior's account."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="session:doc:1234abcd",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [{"id": PRIOR_ID, "content": CERT,
                            "kind": "statement", "when": "2026-01-15",
                            "source_ref": "https://docs.example/guide",
                            "source_identities": ["src_abc",
                                                  "https://docs.example/guide"]}],
                "query_coverage": RESOLVED})
    assert out["supersessions"] == [], out["supersessions"]
    assert out["payload"]["operators"] == []
    assert len(out["payload"]["conflicts"]) == 1
    assert validate_payload_dict(out["payload"])[0].ok is True


def test_a_session_capture_cannot_supersede_a_document_prior():
    """#14924 fail-safe: a party stated on ONE side only is not proof of
    sameness, so an unstated session capture cannot retire a document's claim."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="session:s2",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [{"id": PRIOR_ID, "content": CERT,
                            "kind": "statement", "when": "2026-01-15",
                            "source_ref": "https://docs.example/guide",
                            "source_identities": ["src_abc",
                                                  "https://docs.example/guide"]}],
                "query_coverage": RESOLVED})
    assert out["supersessions"] == [], out["supersessions"]
    assert out["payload"]["operators"] == []
    assert len(out["payload"]["conflicts"]) == 1
    assert validate_payload_dict(out["payload"])[0].ok is True


def test_session_stamps_do_not_establish_a_source_difference():
    """#14924: a session identifier alone establishes neither a shared speaker
    nor a different one — a cross-session explicit reversal still supersedes."""
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL, source_ref="session:s2",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [{"id": PRIOR_ID, "content": CERT,
                            "kind": "statement", "when": "2026-01-15",
                            "source_ref": "session:s1"}],
                "query_coverage": RESOLVED})
    assert len(out["supersessions"]) == 1, out["supersessions"]
    assert out["payload"]["operators"] == []


@pytest.mark.parametrize(
    ("candidate", "prior"),
    [
        ("The travel booking window is 7 days, not 14 days.",
         "The travel booking window is 14 days."),
        ("The retention window is 14 days; it is now 30 days.",
         "The retention window is 14 days."),
        ("Support responds in 24 hours; the SLA is now 8 hours.",
         "Support responds in 24 hours."),
        ("The plan costs 100 per month and is now 120 per month from May.",
         "The plan costs 100 per month."),
        ("The plan costs 100 per year.", "The plan costs 100 per month."),
        ("The limit is no longer 30 days.", "The limit is 30 days."),
    ],
    ids=["negated-old-value", "now-30-days", "now-8-hours", "per-month",
         "unit-change", "no-longer"],
)
def test_a_restated_prior_value_beside_a_changed_one_is_not_a_repeat(
        candidate, prior):
    """A correction that restates the old value AND states a new one is a
    change, not a repeat — the repeat guard must not swallow it."""
    assert v2._repeats_prior_value(candidate, prior) is False


def test_a_unit_bearing_restatement_is_a_repeat_whatever_its_anchor():
    """"…remains 14 days" restates "…is 14 days": the quantity carries the
    value, so a changed anchor word does not turn a repeat into a change."""
    assert v2._repeats_prior_value(
        "The travel booking window remains 14 days.",
        "The travel booking window is 14 days.") is True


def test_a_unit_spelling_restatement_is_a_repeat():
    """A restatement whose only difference is the unit's spelling ("14 day"
    for "14 days", "24 hrs" for "24 hours") repeats the same quantity; a
    different unit is still a change."""
    assert v2._repeats_prior_value(
        "The travel booking window is 14 day.",
        "The travel booking window is 14 days.") is True
    assert v2._repeats_prior_value(
        "Support responds in 24 hrs.",
        "Support responds in 24 hours.") is True
    assert v2._repeats_prior_value(
        "The travel booking window is 14 weeks.",
        "The travel booking window is 14 days.") is False


def test_consolidation_update_refuses_a_cross_source_candidate():
    """#14924/Decision A: the candidate's stated source rides into the
    consolidation decision, so a different-source UPDATE is refused."""
    prior = {"id": "pt_1", "content": "The limit is 30 days.",
             "about_entities": ["limit"], "when": "2026-01-01",
             "source_ref": "doc-a"}
    d = v2.classify_consolidation(
        {"content": "The limit is now 90 days.", "about_entities": ["limit"],
         "source_ref": "doc-b", "when": "2026-04-01"},
        [prior], entity_mentions=["limit"], current_date="2026-04-01")
    assert d.decision != "UPDATE", d


def test_consolidation_update_refuses_an_unstated_pair_in_a_multi_source_batch():
    """The #14924 fail-safe: in a multi-source batch an unstated pair refuses
    the UPDATE rather than assuming one capture."""
    prior = {"id": "pt_1", "content": "The limit is 30 days.",
             "about_entities": ["limit"], "when": "2026-01-01",
             "source_ref": "session:s1"}
    d = v2.classify_consolidation(
        {"content": "The limit is now 90 days.", "about_entities": ["limit"],
         "when": "2026-04-01"},
        [prior], entity_mentions=["limit"], current_date="2026-04-01",
        multi_source=True)
    assert d.decision != "UPDATE", d


def test_a_restated_value_beside_a_negated_other_is_still_a_repeat():
    """The mirror of the negated-old-value case: "…is 14 days, not 7 days"
    restates 14 — a negated value is not an asserted change."""
    assert v2._repeats_prior_value(
        "The travel booking window is 14 days, not 7 days.",
        "The travel booking window is 14 days.") is True


def test_a_negated_value_is_not_asserted_by_a_negator_word():
    """A negator that is not a stopword (`never`) must not end its own scope:
    the asserted reading is empty, so the polarity flip is a change."""
    assert v2._value_bindings(
        "The limit is never 30 days.", asserted_only=True) == ()
    assert v2._repeats_prior_value(
        "The limit is never 30 days.", "The limit is 30 days.") is False


@pytest.mark.parametrize(
    ("candidate", "prior"),
    [
        ("Correction: the meeting is at 3pm in room B.",
         "The meeting is at 3pm in room A."),
        ("The crate contains 2 cats.", "The crate contains 2 dogs."),
    ],
    ids=["room-a-to-b", "2-dogs-to-2-cats"],
)
def test_a_change_of_the_non_value_content_is_not_a_repeat(candidate, prior):
    """The value is restated but the claim's other content changed: a
    restatement of the number does not make the claim the same."""
    assert v2._repeats_prior_value(candidate, prior) is False


def test_a_one_sided_source_refuses_a_multi_source_update():
    """The #14924 fail-safe: a stated document party against an unstated
    candidate refuses the UPDATE — the mirror of connection_dispatch._same_source."""
    prior = {"id": "pt_1", "content": "The limit is 30 days.",
             "about_entities": ["limit"], "when": "2026-01-01",
             "source_ref": "doc-a",
             "source_identities": ["doc-a", "https://docs.example/a"]}
    d = v2.classify_consolidation(
        {"content": "The limit is now 90 days.", "about_entities": ["limit"],
         "when": "2026-04-01"},
        [prior], entity_mentions=["limit"], current_date="2026-04-01",
        multi_source=True)
    assert d.decision != "UPDATE", d


def test_a_document_capture_states_the_document_url():
    """A document-mode capture's party is its document URL (or the
    ``urn:tortoise:doc:<hash>`` fallback), not the per-content
    ``session:doc:<hash>``: a revised document (same URL, new content) is the
    same party and may supersede its own earlier claim."""
    embed = {"points": [{"content": REVERSAL, "pointKind": "statement",
                        "quote": REVERSAL}], "events": []}
    edus = [{"index": 0, "role": "user", "text": REVERSAL}]
    out = v2.stamp_batch_source_identity(
        embed, edus, session_id="doc:2222333344445555",
        source_url="https://docs.example/guide")
    assert out["points"][0]["source_ref"] == "https://docs.example/guide"
    assert v2._same_origin_source(
        out["points"][0],
        {"source_identities": ["src_abc", "https://docs.example/guide",
                               "doc:1111222233334444"]})


def test_a_revised_document_supersedes_its_own_prior():
    """Same document URL, changed content hash: the same party's explicit
    reversal supersedes."""
    prior = {"id": PRIOR_ID, "content": CERT, "kind": "statement",
             "when": "2026-01-15", "source_ref": "https://docs.example/guide",
             "source_identities": ["src_abc", "https://docs.example/guide",
                                   "doc:1111222233334444"]}
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(REVERSAL,
                               source_ref="https://docs.example/guide",
                               supersedes=CERT, supersedes_kind="explicit_reversal")],
         "operators": []},
        search={"points": [prior], "query_coverage": RESOLVED})
    assert len(out["supersessions"]) == 1, out["supersessions"]


@pytest.mark.parametrize(
    ("candidate", "prior"),
    [
        ("The limit is not over 30 days.", "The limit is over 30 days."),
        ("The limit is not more than 30 days.",
         "The limit is more than 30 days."),
        ("The limit cannot exceed 30 days.", "The limit exceeds 30 days."),
    ],
    ids=["not-over", "not-more-than", "cannot-exceed"],
)
def test_a_negator_scopes_across_the_modifier_to_its_value(candidate, prior):
    """The negator's scope reaches the value across the words between them in
    the same clause, so the polar flip is a change, not a repeat."""
    assert v2._repeats_prior_value(candidate, prior) is False


@pytest.mark.parametrize(
    ("candidate", "prior"),
    [
        ("The limit is 14 days, no wait, 30 days.",
         "The limit is 14 days."),
        ("The limit is 14 days, no cap, 30 days.", "The limit is 14 days."),
        ("The limit is 14 days - no wait, 30 days.",
         "The limit is 14 days."),
        ("The limit is 14 days (see note) - no wait, 30 days.",
         "The limit is 14 days."),
    ],
    ids=["no-wait", "no-cap", "dash", "parens-dash"],
)
def test_a_clause_break_ends_the_negation_scope(candidate, prior):
    """A negator in one clause does not swallow the next clause's value, so
    the explicit correction to 30 days is a change, not a repeat."""
    assert v2._repeats_prior_value(candidate, prior) is False


@pytest.mark.parametrize(
    "candidate",
    [
        "There is no change, the window is 30 days.",
        "There is no change - the window is 30 days.",
        'There is no change," the window is 30 days.',
    ],
    ids=["comma", "dash", "quoted-comma"],
)
def test_a_negator_in_another_clause_leaves_the_value_asserted(candidate):
    """"There is no change, the window is 30 days." restates 30 days — the
    `no` belongs to the other clause, not to the value."""
    assert v2._repeats_prior_value(
        candidate, "The window is 30 days.") is True


def test_validate_payload_dict_conflicts_contract():
    base_out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(NEG)],
         "operators": [{"op_type": "NAND", "src": NEG, "dst": CERT}]},
        search=_search())
    payload = base_out["payload"]
    src_id = payload["points"][0]["id"]
    ok_res, parsed = validate_payload_dict(payload)
    assert ok_res.ok is True and parsed is not None
    assert len(parsed.conflicts) == 1

    def _rehash(pl: dict) -> dict:
        pl = dict(pl)
        pl["client_commit_id"] = compute_client_commit_id(
            pl["session_id"], pl["points"], pl["entities"], pl["operators"],
            pl["summary"], pl["story_arc"], pl.get("events", []),
            pl.get("supersessions", []), pl.get("conflicts", []))
        return pl

    # Non-emitted src rejected
    bad = _rehash({**payload, "conflicts": [{"src": "pt_missing", "dst": PRIOR_ID}]})
    r_bad, _ = validate_payload_dict(bad)
    assert not r_bad.ok and "conflicts[0].src" in r_bad.errors

    # Self-conflict rejected
    self_bad = _rehash({**payload, "conflicts": [{"src": src_id, "dst": src_id}]})
    r_self, _ = validate_payload_dict(self_bad)
    assert not r_self.ok and "conflicts[0].dst" in r_self.errors

    # Non-pt_ endpoint rejected
    ev_bad = _rehash({**payload, "conflicts": [{"src": src_id, "dst": "ev_1234"}]})
    r_ev, _ = validate_payload_dict(ev_bad)
    assert not r_ev.ok

    # Non-ACCEPTED_DIRECTION_VALUES rejected; valid spellings accepted
    dir_bad = _rehash({**payload, "conflicts": [{"src": src_id, "dst": PRIOR_ID, "direction": "mutual"}]})
    r_dir_bad, _ = validate_payload_dict(dir_bad)
    assert not r_dir_bad.ok
    for valid_dir in ("bidirectional", "->"):
        dir_ok = _rehash({**payload, "conflicts": [{"src": src_id, "dst": PRIOR_ID, "direction": valid_dir}]})
        r_dir_ok, _ = validate_payload_dict(dir_ok)
        assert r_dir_ok.ok is True, (valid_dir, r_dir_ok.errors)

    # Count cap enforced
    many = [{"src": src_id, "dst": f"pt_{i:04d}"} for i in range(MAX_OPERATORS + 1)]
    cap_bad = _rehash({**payload, "conflicts": many})
    r_cap, _ = validate_payload_dict(cap_bad)
    assert not r_cap.ok and "conflicts" in r_cap.errors


def test_commit_id_backward_compat_and_conflicts_sensitivity():
    args = ("s1", [], [], [], "sum", "arc", [], [])
    cid_omitted = compute_client_commit_id(*args)
    cid_empty = compute_client_commit_id(*args, [])
    cid_nonempty = compute_client_commit_id(
        *args, [{"src": "pt_a", "dst": "pt_b", "direction": "unidirectional"}])
    assert cid_omitted == cid_empty
    assert cid_nonempty != cid_empty


def test_a_conflict_direction_is_a_write_accepted_token():
    """Every direction a ConflictRecord accepts is one `create_operator`
    accepts: a token it refuses is swallowed as "operator write skipped", so
    the conflict edge would validate at Layer-1 and silently never land."""
    from typing import get_args

    from tortoise.live import ACCEPTED_DIRECTION_VALUES
    accepted = set(get_args(ConflictRecord.model_fields["direction"].annotation))
    assert accepted and accepted <= ACCEPTED_DIRECTION_VALUES


def test_remap_and_apply_payload_conflicts_delegates_to_operators(monkeypatch):
    rec = {"src": "pt_payload", "dst": "pt_prior", "direction": "unidirectional", "label": "c"}
    remapped = remap_conflict_point_refs([rec], {"pt_payload": "pt_graph", "pt_prior": "pt_wrong"})
    assert remapped == [{"src": "pt_graph", "dst": "pt_prior", "direction": "unidirectional", "label": "c"}]

    captured = {}

    def _fake_apply(proj, sdk, ops):
        captured["ops"] = ops
        return ["op_1"]

    import tortoise.commit_ops as co
    monkeypatch.setattr(co, "apply_payload_operators", _fake_apply)
    created = apply_payload_conflicts(None, None, remapped)
    assert created == ["op_1"]
    assert captured["ops"] == [{
        "src": "pt_graph", "dst": "pt_prior", "op_type": "NAND",
        "direction": "unidirectional", "label": "c",
    }]


@pytest.mark.parametrize(
    "supersedes_kind",
    [None, "implicit_contradiction", "unknown_kind"],
    ids=["omitted", "implicit", "unknown"],
)
def test_point_supersede_ref_requires_explicit_reversal_kind(supersedes_kind):
    """Decision A (#14198): point-level supersedes refuses anything not
    classified as explicit_reversal and preserves competing NAND evidence."""
    extra = {"supersedes": CERT}
    if supersedes_kind is not None:
        extra["supersedes_kind"] = supersedes_kind
    out = _run(
        {"entities": _ENTITIES, "events": [],
         "points": [_statement(NEG, **extra)],
         "operators": []},
        search=_search())
    assert out["supersessions"] == [], out["supersessions"]
    assert out["payload"]["operators"] == []
    conflicts = out["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["src"] == _pid(NEG) and conflicts[0]["dst"] == PRIOR_ID
    res, _ = validate_payload_dict(out["payload"])
    assert res.ok is True, res.errors


def test_remap_conflict_refuses_self_nand_collapse_with_advisory():
    adv: list[dict] = []
    warns: list[str] = []
    out = remap_conflict_point_refs(
        [{"src": "pt_dup", "dst": "pt_prior", "direction": "unidirectional"}],
        {"pt_dup": "pt_prior"},
        advisories=adv,
        warn=warns.append,
    )
    assert out == [], out
    assert warns and "self-NAND" in warns[0], warns
    assert adv and adv[0]["code"] == "conflict_self_edge_skipped", adv


def test_apply_payload_conflicts_warns_and_advises_on_missing_dst(tmp_path):
    from tortoise.commit_ops import apply_payload_conflicts
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "missing_dst.db"))
    try:
        src_id = sdk._create_point("statement", NEG)["id"]
        adv: list[dict] = []
        warns: list[str] = []
        created = apply_payload_conflicts(
            sdk._get_proj(), sdk,
            [{"src": src_id, "dst": "pt_does_not_exist", "direction": "unidirectional"}],
            advisories=adv,
            warn=warns.append,
        )
        assert created == [], created
        assert warns and "pt_does_not_exist" in warns[0], warns
        assert adv and adv[0]["code"] == "conflict_target_missing", adv
        assert "pt_does_not_exist" in adv[0]["missing"], adv
    finally:
        sdk.close()


def test_ingest_v2_write_payload_materializes_conflicts_as_nand_idempotently(tmp_path):
    """#14198 / Decision A: the eval write lane consumes payload["conflicts"],
    writes 1 NAND edge to the prior point (0 supersessions), and is idempotent."""
    from tools.longmem_eval.ingest_v2 import _write_payload
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "lme.db"))
    try:
        prior_id = _pid(CERT)
        new_id = _pid(NEG)
        _write_payload(
            sdk,
            {"entities": [], "events": [], "operators": [], "supersessions": [],
             "points": [{"id": prior_id, "content": CERT, "pointKind": "statement",
                         "quote": CERT, "source_turn_id": 0}]},
            sid="s1", qid="q1", si=0, evidence_turns=[], session_date="2026-01-15",
            turns=[], ev_sessions=set(), n_turns=1)

        conflict_payload = {
            "entities": [], "events": [], "operators": [], "supersessions": [],
            "points": [{"id": new_id, "content": NEG, "pointKind": "statement",
                        "quote": NEG, "source_turn_id": 0}],
            "conflicts": [{"src": new_id, "dst": prior_id, "direction": "unidirectional"}],
        }
        s2 = _write_payload(
            sdk, conflict_payload, sid="s2", qid="q1", si=1,
            evidence_turns=[], session_date="2026-02-15", turns=[],
            ev_sessions=set(), n_turns=1)
        assert s2["operators"] == 1, s2
        assert s2["supersessions_written"] == 0, s2

        found = sdk._find_operator("NAND", [new_id, prior_id])
        assert found and found.get("kind") == "exact", found

        s2_replay = _write_payload(
            sdk, conflict_payload, sid="s2", qid="q1", si=1,
            evidence_turns=[], session_date="2026-02-15", turns=[],
            ev_sessions=set(), n_turns=1)
        assert s2_replay["operators"] == 0, s2_replay
        found_after = sdk._find_operator("NAND", [new_id, prior_id])
        assert found_after and found_after.get("id") == found.get("id"), found_after
    finally:
        sdk.close()
