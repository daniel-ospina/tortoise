"""#17918 — reversed-role negation must not announce a false NAND.

Reproduced on `6ecd4ebd725d`: `Alice does supervise Bob` followed by
`Bob does not supervise Alice` put the first point in
`connections.stored.contradicts` (relation NAND, score 3) and in `nudges`,
although both statements can hold. `_localised_refutation` compared UNORDERED
token sets and so lost who supervises whom.

The fix compares the cue-removed remainders IN ORDER. The lexical-overlap
heuristic is exactly what HANS (McCoy et al., ACL 2019, P19-1334) shows fails
once word order carries the argument structure; a pair whose remaining tokens
are in a different order is left to the semantic rung instead of being announced
as a contradiction here.
"""
from __future__ import annotations

import os
import shutil
import tempfile

import pytest

from tortoise.connection_dispatch import (
    _content_tokens,
    _localised_refutation,
    _refutation_cues_in,
    dispatch_connections,
    stated_opposition,
)
from tortoise.memory_consolidation import (
    _classify_reconciliation_pair,
    _confirm_reconciliation_verdict,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    """SDK with a temp embedded DB, closed and removed after the test."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_17918_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def _persisted_operator_counts(sdk: TortoiseSDK) -> tuple[int, int]:
    """``(operator points, IMPL/NAND/mitigated_by edges)`` in the graph."""
    ops = sdk._get_proj().g.query(
        "MATCH (n:Point) WHERE n.is_operator = true RETURN count(n)"
    ).result_set[0][0]
    edges = sdk._get_proj().g.query(
        "MATCH ()-[r]->() WHERE type(r) IN ['IMPL','NAND','mitigated_by'] "
        "RETURN count(r)"
    ).result_set[0][0]
    return ops, edges


# ── the reported defect, both orderings through the write door ────────────


@pytest.mark.parametrize(("first", "second"), [
    ("Alice does supervise Bob", "Bob does not supervise Alice"),
    ("Bob does not supervise Alice", "Alice does supervise Bob"),
    ("Bob does supervise Alice", "Alice does not supervise Bob"),
    ("Alice does not supervise Bob", "Bob does supervise Alice"),
])
def test_reversed_role_negation_suggests_no_nand(sdk, first, second):
    """Neither ordering of a reversed-role pair may suggest NAND — structured
    reply, legacy nudges, and persisted operator count."""
    sdk.create_entity("point", first, pointKind="statement")
    reply = sdk.create_entity("point", second, pointKind="statement")
    stored = reply["connections"]["stored"]
    assert stored["contradicts"] == [], (
        f"a reversed-role negation is not a contradiction: {stored['contradicts']}")
    assert not any(n["suggested_relation"] == "NAND" for n in reply["nudges"]), (
        f"legacy nudges announced a false NAND: {reply['nudges']}")
    # The shared-term candidate still surfaces, as the unasserted IMPL default.
    assert any(row["relation"] == "IMPL" for row in stored["supports"]), stored["supports"]
    assert _persisted_operator_counts(sdk) == (0, 0)


def test_true_same_direction_negation_still_announces_nand(sdk):
    """The fix must not disable the stated-opposition arm: same direction is
    still a NAND suggestion (advisory — no persisted operator is written)."""
    sdk.create_entity("point", "Alice does supervise Bob", pointKind="statement")
    reply = sdk.create_entity("point", "Alice does not supervise Bob",
                              pointKind="statement")
    stored = reply["connections"]["stored"]
    assert [row["relation"] for row in stored["contradicts"]] == ["NAND"]
    assert any(n["suggested_relation"] == "NAND" for n in reply["nudges"])
    assert _persisted_operator_counts(sdk) == (0, 0)


# ── contractions keep their negation cue ─────────────────────────────────


@pytest.mark.parametrize(("positive", "negative", "cue"), [
    ("Alice does supervise Bob", "Alice doesn't supervise Bob", "not"),
    ("The battery is replaceable", "The battery isn't replaceable", "not"),
    ("Alice can supervise Bob", "Alice cannot supervise Bob", "cannot"),
])
def test_contraction_negation_still_localises(positive, negative, cue):
    fired, cues = stated_opposition(positive, negative)
    assert fired is True, (positive, negative, cues)
    assert cue in cues
    # Symmetric: the cue may sit on either side of the pair.
    assert stated_opposition(negative, positive) == (True, cues)


def test_contraction_with_reversed_roles_suggests_no_nand(sdk):
    sdk.create_entity("point", "Alice does supervise Bob", pointKind="statement")
    reply = sdk.create_entity("point", "Bob doesn't supervise Alice",
                              pointKind="statement")
    stored = reply["connections"]["stored"]
    assert stored["contradicts"] == [], stored["contradicts"]
    assert not any(n["suggested_relation"] == "NAND" for n in reply["nudges"])


# ── the decider itself: ordered remainders, cues consumed whole ───────────


def test_localised_refutation_compares_remainders_in_order():
    def as_answer(text: str):
        seq = _content_tokens(text)
        return seq, _refutation_cues_in(seq)

    seq_a, cue_a = as_answer("Alice does supervise Bob")
    seq_b, cue_b = as_answer("Bob does not supervise Alice")
    assert _localised_refutation(seq_a, seq_b, cue_a, cue_b) == (False, frozenset())
    assert _localised_refutation(seq_b, seq_a, cue_b, cue_a) == (False, frozenset())

    seq_c, cue_c = as_answer("Alice does not supervise Bob")
    assert _localised_refutation(seq_a, seq_c, cue_a, cue_c) == (
        True, frozenset({"not"}))

    # `no longer` is ONE multi-token cue and still reduces to the same remainder.
    seq_d, cue_d = as_answer("the battery is replaceable")
    seq_e, cue_e = as_answer("the battery is no longer replaceable")
    assert _localised_refutation(seq_d, seq_e, cue_d, cue_e) == (
        True, frozenset({"no", "longer"}))

    # An empty remainder asserts nothing.
    assert _localised_refutation(["not"], [], frozenset({"not"}), frozenset()) == (
        False, frozenset())


# ── the semantic path and the retrospective caller stay intact ────────────


def test_reversed_role_pair_still_reaches_the_semantic_rung():
    """The deterministic decider refuses the pair; the separate semantic rung
    (the four-way NLI seam) still decides it when a model is available."""
    batch = {
        "entities": [{"name": "supervision", "kind": "core:standard"}],
        "points": [
            {"content": "Alice does supervise Bob",
             "about_entities": ["supervision"]},
            {"content": "Bob does not supervise Alice",
             "about_entities": ["supervision"]},
        ],
        "events": [], "operators": [], "relations": [],
    }
    asked: list[str] = []

    def escalate(item_id, text, offered):
        asked.append(item_id)
        return "contradiction" if "contradiction" in offered else None

    out = dispatch_connections(batch, escalate=escalate)
    assert any(item.startswith("nli:") for item in asked), asked
    assert [o["op_type"] for o in out["operators"]] == ["NAND"]


def test_memory_consolidation_callers_keep_their_contract():
    """The retrospective path reaches `stated_opposition` through
    `memory_consolidation._classify_reconciliation_pair` and
    `_confirm_reconciliation_verdict`: a true same-direction opposition still
    classifies and confirms, while the confirmation caller refuses a proposal for
    a reversed-role pair."""
    a = {"content": "Alice is supervising Bob"}
    b = {"content": "Alice is not supervising Bob"}
    verdict = _classify_reconciliation_pair(a, b, shared_anchor_names=set())
    assert verdict is not None
    assert verdict["verdict"] == "contradiction"
    assert verdict["band"] == "stated_opposition"
    confirmed = _confirm_reconciliation_verdict(
        verdict, a, b, shared_anchor_names=set())
    assert confirmed == verdict | {"confirmed": True}

    reversed_a = {"content": "Bob is not supervising Alice"}
    reversed_b = {"content": "Alice is supervising Bob"}
    stale_proposal = {
        "verdict": "contradiction",
        "band": "stated_opposition",
        "confidence": 0.96,
        "evidence": "stale proposal naming the reversed-role pair",
    }
    assert _confirm_reconciliation_verdict(
        stale_proposal, reversed_a, reversed_b,
        shared_anchor_names=set()) == {"verdict": "abstain", "confirmed": False}
