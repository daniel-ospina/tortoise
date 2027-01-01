"""#15628 — write-time cross-capture contradiction detection.

The write-time gap was structural: `dispatch_connections` (and its NAND candidate
generators) only ever walked the current creation batch, so a retrieved prior row
from an earlier capture could never enter the NLI triage even when the S3 union
held it. These tests pin the behaviour at the coarsest useful grain: a bounded
new-to-prior candidate set reaches the existing triage/confirmation path, the
prior stays out of the creation batch, the conflict raises the existing
cross-capture competing-evidence NAND, and the negative controls add no false
conflicts.
"""
from __future__ import annotations

import pytest

from tortoise import extractor_v2 as v2
from tortoise.connection_dispatch import (
    MAX_CROSS_CAPTURE_PAIRS,
    MAX_PAIRS_PER_FAMILY,
    MAX_PRIOR_CANDIDATES_PER_ASSERTION,
    dispatch_connections,
)

RESOLVED = {"derived": {"points": 1}, "ran": {"points": 1}, "failed": {"points": 0}}


def _prior(pid: str, content: str, entity: str, *, source: str = "doc-a") -> dict:
    return {
        "id": pid,
        "content": content,
        "kind": "statement",
        "about_entities": [entity],
        "source_ref": source,
    }


def _point(content: str, entity: str, *, source: str = "doc-b") -> dict:
    return {
        "content": content,
        "about_entities": [entity],
        "quote": content,
        "pointKind": "statement",
        "source_ref": source,
    }


def _batch(content: str, entity: str, *, source: str = "doc-b") -> dict:
    return {
        "entities": [{"name": entity, "kind": ""}],
        "points": [_point(content, entity, source=source)],
        "events": [],
        "operators": [],
        "relations": [],
    }


def _escalate(answer, calls: list | None = None):
    def fn(item_id: str, text: str, offered):
        if calls is not None:
            calls.append({"item_id": item_id, "text": text})
        value = answer(text) if callable(answer) else answer
        return value if value in offered else None

    return fn


def _run_through_write(embed: dict, search: dict, *, escalate) -> tuple[dict, dict]:
    out = dispatch_connections(embed, escalate=escalate, priors=search)
    written = {
        **embed,
        "operators": list(embed.get("operators") or []) + list(out["operators"]),
        "supersede_pairs": list(embed.get("supersede_pairs") or [])
        + list(out["supersede_pairs"]),
    }
    result = v2.execute_embed(
        written,
        {
            "points": list(search.get("points") or ()),
            "events": list(search.get("events") or ()),
            "query_coverage": RESOLVED,
        },
        session_id="s2",
        session_date="2026-02-15",
    )
    return out, result


@pytest.mark.parametrize("entity", ["Fenwicklow", "Tortoise"])
def test_cross_capture_contradiction_is_detected_for_invented_and_real_names(entity):
    prior = _prior(
        "pt_prior_retention",
        f"{entity} retention window is 30 days.",
        entity,
    )
    new_content = f"{entity} retention window is not 30 days."
    batch = _batch(new_content, entity)
    out, result = _run_through_write(
        batch,
        {"points": [prior], "events": []},
        escalate=_escalate(
            lambda text: "contradiction" if "not 30 days" in text else "neutral"),
    )

    assert out["operators"] == [{
        "src": new_content,
        "dst": "pt_prior_retention",
        "op_type": "NAND",
    }]
    assert out["nand"][0]["cross_capture"] is True
    assert out["nand"][0]["prior_id"] == "pt_prior_retention"

    conflicts = result["payload"]["conflicts"]
    assert len(conflicts) == 1, conflicts
    assert conflicts[0]["dst"] == "pt_prior_retention"
    assert conflicts[0]["src"] != "pt_prior_retention"
    assert conflicts[0]["src"].startswith("pt_")
    # The prior row is an endpoint, never re-created as a new payload point.
    assert [p["content"] for p in result["payload"]["points"]] == [new_content]
    assert result["supersessions"] == []


def test_omitted_prior_in_retrieved_union_adds_no_conflict():
    batch = _batch("Fenwicklow retention window is not 30 days.", "Fenwicklow")
    calls: list = []
    out = dispatch_connections(
        batch,
        escalate=_escalate("contradiction", calls),
        priors={"points": [], "events": []},
    )
    assert out["operators"] == []
    assert out["nand"] == []
    assert calls == [], "an omitted prior must not be synthesised as a candidate"
    assert out["stats"]["cross_capture"]["cross_capture_pairs"] == 0


def test_unrelated_claims_add_zero_false_conflicts():
    # Different entity: not even a candidate.
    batch = _batch("Fenwicklow retention window is not 30 days.", "Fenwicklow")
    calls: list = []
    out = dispatch_connections(
        batch,
        escalate=_escalate("contradiction", calls),
        priors={"points": [_prior("pt_other", "Zorblat ships on Tuesdays.", "Zorblat")]},
    )
    assert out["operators"] == [] and calls == []

    # Same entity, unrelated compatible facts: the candidate is compared and the
    # triage answers neutral; no conflict is written.
    calls = []
    out = dispatch_connections(
        _batch("Fenwicklow bills monthly in euros.", "Fenwicklow"),
        escalate=_escalate("neutral", calls),
        priors={"points": [
            _prior("pt_unrelated",
                   "Fenwicklow stores audit logs in eu-west-1.", "Fenwicklow")]},
    )
    assert len(calls) == 1, "the same-entity prior should have been compared"
    assert out["operators"] == []
    assert out["nand"][0]["verdict"] == "neutral"


def test_compatible_update_and_repeated_evidence_add_zero_false_conflicts():
    entity = "Fenwicklow"
    # Compatible state update, same standing source: replacement rides CORRECTS,
    # never a conflict NAND.
    prior = _prior("pt_prior_30", "Fenwicklow retention window is 30 days.", entity,
                   source="doc-a")
    new_content = "Fenwicklow now retains logs for 60 days."
    out, result = _run_through_write(
        _batch(new_content, entity, source="doc-a"),
        {"points": [prior], "events": []},
        escalate=_escalate("replacement"),
    )
    assert out["operators"] == []
    assert result["payload"].get("conflicts") in (None, [])
    assert out["supersede_pairs"] == [{
        "superseded_content": prior["content"],
        "supersedes_by_content": new_content,
        "reason": out["supersede_pairs"][0]["reason"],
        "superseded_prior_id": "pt_prior_30",
    }]
    assert [r["superseded"] for r in result["supersessions"]] == ["pt_prior_30"]

    # Repeated evidence: an exact repeat is not even a pair; a punctuation/case
    # variant is generated and decided by the exact-identity Guard 1 (entailment,
    # no model call) — asserting the band keeps a skip-candidates mutation from
    # passing this control vacuously.
    calls = []
    out = dispatch_connections(
        _batch("Fenwicklow retention window is 30 days.", entity, source="doc-a"),
        escalate=_escalate("contradiction", calls),
        priors={"points": [prior], "events": []},
    )
    assert out["operators"] == [] and not out["supersede_pairs"]
    assert calls == [] and out["nand"] == []

    calls = []
    out = dispatch_connections(
        _batch("fenwicklow retention window is 30 days", entity, source="doc-a"),
        escalate=_escalate("contradiction", calls),
        priors={"points": [prior], "events": []},
    )
    assert out["operators"] == [] and not out["supersede_pairs"]
    assert calls == []
    assert out["nand"], "the normalized repeat must reach the identity guard"
    assert out["nand"][0]["cross_capture"] is True
    assert out["nand"][0]["band"] == "identity", out["nand"][0]
    assert out["nand"][0]["verdict"] == "entailment", out["nand"][0]


def test_cross_source_replacement_keeps_both_claims_as_competing_evidence():
    prior = _prior("pt_prior_src", "Fenwicklow retention window is 30 days.",
                   "Fenwicklow", source="doc-a")
    new_content = "Fenwicklow now retains logs for 60 days."
    out, result = _run_through_write(
        _batch(new_content, "Fenwicklow", source="doc-b"),
        {"points": [prior], "events": []},
        escalate=_escalate("replacement"),
    )
    assert out["supersede_pairs"] == []
    assert out["operators"] == [{
        "src": new_content,
        "dst": "pt_prior_src",
        "op_type": "NAND",
    }]
    assert out["nand"][0].get("provenance_downgraded") is True
    assert len(result["payload"]["conflicts"]) == 1
    assert result["payload"]["conflicts"][0]["dst"] == "pt_prior_src"
    assert result["supersessions"] == []


def test_within_batch_recall_is_preserved_and_not_crowded_out_by_priors():
    entity = "Fenwicklow"
    # 8 same-entity points = 28 within-batch pairs, past the 24-pair family cap.
    # Every pair is offered to a contradiction-answering model; the within-batch
    # pairs must consume the budget first and cross-capture candidates must not
    # displace any of them.
    points = [
        _point(f"Fenwicklow retention window is {days} days.",
               entity, source="doc-new")
        for days in range(1, 9)
    ]
    batch = {
        "entities": [{"name": entity, "kind": ""}],
        "points": points,
        "events": [],
        "operators": [],
        "relations": [],
    }
    priors = [
        _prior(f"pt_prior_{i}",
               f"Fenwicklow retention window is not {20 + i} days.",
               entity)
        for i in range(10)
    ]
    calls: list = []
    out = dispatch_connections(
        batch,
        escalate=_escalate("contradiction", calls),
        priors={"points": priors, "events": []},
    )
    nli_calls = [c for c in calls if c["item_id"].startswith("nli:")]
    assert out["stats"]["nand"]["pairs"] <= MAX_PAIRS_PER_FAMILY
    assert len(nli_calls) <= MAX_PAIRS_PER_FAMILY
    assert out["stats"]["cross_capture"]["verdicts"] == 0, (
        "within-batch pairs must reach the shared triage budget first")
    assert out["stats"]["cross_capture"]["cross_capture_pairs"] <= MAX_CROSS_CAPTURE_PAIRS
    assert all(not v.get("cross_capture") for v in out["nand"])
    assert len(out["operators"]) == MAX_PAIRS_PER_FAMILY


def test_prior_rows_stay_out_of_creation_batch_and_require_resolved_id():
    entity = "Fenwicklow"
    prior = _prior("pt_prior_keep", "Fenwicklow retention window is 30 days.", entity)
    batch = _batch("Fenwicklow retention window is not 30 days.", entity)
    before = [dict(p) for p in batch["points"]]
    out = dispatch_connections(
        batch,
        escalate=_escalate("contradiction"),
        priors={"points": [prior], "events": []},
    )
    assert batch["points"] == before and len(batch["points"]) == 1
    assert out["operators"] == [{
        "src": "Fenwicklow retention window is not 30 days.",
        "dst": "pt_prior_keep",
        "op_type": "NAND",
    }]

    # No resolved id -> skipped as a candidate, named in the receipt.
    no_id = {k: v for k, v in prior.items() if k != "id"}
    calls: list = []
    out2 = dispatch_connections(
        batch,
        escalate=_escalate("contradiction", calls),
        priors={"points": [no_id], "events": []},
    )
    assert out2["operators"] == [] and calls == []
    assert out2["stats"]["cross_capture"]["prior_rows_unresolved"] == 1
    assert any("no resolved id" in w for w in out2["warnings"])


def test_bounded_candidate_set_finds_the_conflict_inside_a_192_row_union():
    entity = "Fenwicklow"
    priors = [
        _prior(
            f"pt_filler_{i}",
            f"Zorblat division {i} ships its newsletter on Tuesdays.",
            entity,
        )
        for i in range(191)
    ]
    target = _prior(
        "pt_target",
        "Fenwicklow retention window is 30 days.",
        entity,
    )
    # The original report's shape: the true prior sits deep in the union.
    union = [*priors[:32], target, *priors[32:]]
    new_content = "Fenwicklow retention window is not 30 days."
    calls: list = []
    out = dispatch_connections(
        _batch(new_content, entity),
        escalate=_escalate(
            lambda text: (
                "contradiction"
                if "is 30 days" in text and "not 30 days" in text
                else "neutral"
            ),
            calls,
        ),
        priors={"points": union, "events": []},
    )
    stats = out["stats"]["cross_capture"]
    assert stats["prior_rows"] == 192
    assert stats["cross_capture_candidates"] <= MAX_PRIOR_CANDIDATES_PER_ASSERTION
    assert stats["cross_capture_pairs"] <= MAX_CROSS_CAPTURE_PAIRS
    assert len([c for c in calls if c["item_id"].startswith("nli:")]) <= (
        MAX_PRIOR_CANDIDATES_PER_ASSERTION)
    assert out["operators"] == [{
        "src": new_content,
        "dst": "pt_target",
        "op_type": "NAND",
    }]


def test_unattached_prior_row_anchors_on_the_resolved_entity_mention():
    # A prior row from an un-enriched search result carries {id, content, kind}
    # only. It is still a candidate when the new assertion's resolved entity name
    # appears in its content; an unrelated un-attached prior is not.
    entity = "Fenwicklow"
    prior = {
        "id": "pt_unattached",
        "content": "Fenwicklow retention window is 30 days.",
        "kind": "statement",
        "source_ref": "doc-a",
    }
    new_content = "Fenwicklow retention window is not 30 days."
    calls: list = []
    out = dispatch_connections(
        _batch(new_content, entity),
        escalate=_escalate(
            lambda text: "contradiction" if "not 30 days" in text else "neutral",
            calls,
        ),
        priors=[prior],
    )
    assert out["stats"]["cross_capture"]["prior_rows_unattached"] == 1
    assert out["operators"] == [{
        "src": new_content,
        "dst": "pt_unattached",
        "op_type": "NAND",
    }]

    calls = []
    unrelated = {
        "id": "pt_unattached_other",
        "content": "Zorblat ships its newsletter on Tuesdays.",
        "kind": "statement",
        "source_ref": "doc-a",
    }
    out = dispatch_connections(
        _batch(new_content, entity),
        escalate=_escalate("contradiction", calls),
        priors=[unrelated],
    )
    assert out["operators"] == [] and calls == []


def test_prior_event_rows_are_not_cross_capture_point_candidates():
    """A prior Event id is outside the pt_ conflict lane; it must be skipped so it
    cannot become a dropped operator or consume candidate slots."""
    entity = "Fenwicklow"
    event_prior = {
        "id": "ev_prior",
        "content": "Fenwicklow retention window is 30 days.",
        "kind": "event",
        "about_entities": [entity],
        "source_ref": "doc-a",
    }
    new_content = "Fenwicklow retention window is not 30 days."
    calls: list = []
    out = dispatch_connections(
        _batch(new_content, entity),
        escalate=_escalate("contradiction", calls),
        priors={"points": [], "events": [event_prior]},
    )
    assert out["operators"] == []
    assert out["nand"] == []
    assert calls == []
    assert out["stats"]["cross_capture"]["prior_assertions"] == 0

    # With a real point prior beside it, the event row neither appears nor starves
    # the point candidate.
    point_prior = _prior(
        "pt_point_prior", "Fenwicklow retention window is 30 days.", entity)
    out = dispatch_connections(
        _batch(new_content, entity),
        escalate=_escalate(
            lambda text: "contradiction" if "not 30 days" in text else "neutral"),
        priors={"points": [point_prior], "events": [event_prior]},
    )
    assert out["operators"] == [{
        "src": new_content,
        "dst": "pt_point_prior",
        "op_type": "NAND",
    }]
    assert all("ev_" not in str(op.get("dst")) for op in out["operators"])


@pytest.mark.parametrize(
    ("prior_row", "new_source", "expect_supersede"),
    [
        # Session stamps establish neither sameness nor difference (#14924).
        ({"id": "pt_sess", "content": "Fenwicklow retention window is 30 days.",
          "kind": "statement", "about_entities": ["Fenwicklow"],
          "source_ref": "session:s1"},
         "session:s2", True),
        # Document-mode capture stamp names the document: doc:<hash> matches the
        # prior Source's contentHash alias.
        ({"id": "pt_doc", "content": "Fenwicklow retention window is 30 days.",
          "kind": "statement", "about_entities": ["Fenwicklow"],
          "source_ref": "https://docs.example/guide",
          "source_identities": ["src_abc", "https://docs.example/guide",
                                "doc:1234abcd"]},
         "session:doc:1234abcd", True),
        # A different document hash is a different party -> conflict, not CORRECTS.
        ({"id": "pt_doc_other", "content": "Fenwicklow retention window is 30 days.",
          "kind": "statement", "about_entities": ["Fenwicklow"],
          "source_ref": "https://docs.example/guide",
          "source_identities": ["src_abc", "https://docs.example/guide"]},
         "session:doc:1234abcd", False),
    ],
    ids=["session-stamps", "doc-alias-match", "doc-alias-mismatch"],
)
def test_cross_capture_replacement_uses_party_provenance(
        prior_row, new_source, expect_supersede):
    entity = "Fenwicklow"
    new_content = "Fenwicklow now retains logs for 60 days."
    out, result = _run_through_write(
        _batch(new_content, entity, source=new_source),
        {"points": [prior_row], "events": []},
        escalate=_escalate("replacement"),
    )
    if expect_supersede:
        assert out["operators"] == [], out["operators"]
        assert out["supersede_pairs"] and (
            out["supersede_pairs"][0]["superseded_prior_id"] == prior_row["id"])
        assert result["payload"].get("conflicts") in (None, [])
        assert [r["superseded"] for r in result["supersessions"]] == [
            prior_row["id"]]
    else:
        assert out["supersede_pairs"] == []
        assert out["operators"] == [{
            "src": new_content,
            "dst": prior_row["id"],
            "op_type": "NAND",
        }]
        assert len(result["payload"]["conflicts"]) == 1
        assert result["supersessions"] == []


def test_cross_capture_multi_source_session_stamp_hint_matches_the_gate():
    """A raw session-stamp equality must not tell the model 'same source' while the
    cross-capture party gate refuses in a multi-source batch."""
    entity = "Fenwicklow"
    prior = _prior("pt_sess_multi",
                   "Fenwicklow retention window is 30 days.", entity,
                   source="session:s1")
    new_content = "Fenwicklow now retains logs for 60 days."
    batch = _batch(new_content, entity, source="session:s1")
    batch["points"].append(_point("Zorblat ships its newsletter on Tuesdays.",
                                  "Zorblat", source="doc-a"))
    batch["entities"].append({"name": "Zorblat", "kind": ""})
    calls: list = []
    out = dispatch_connections(
        batch,
        escalate=_escalate("replacement", calls),
        priors={"points": [prior], "events": []},
    )
    rec = next(v for v in out["nand"] if v.get("cross_capture"))
    assert rec["verdict"] == "contradiction", rec
    assert rec.get("provenance_downgraded") is True, rec
    assert "NEITHER side states a source" in rec["evidence"], rec["evidence"]
    assert "share a standing source" not in rec["evidence"], rec["evidence"]
    nli_texts = [c["text"] for c in calls if c["item_id"].startswith("nli:")]
    assert any("Neither side states a source" in t for t in nli_texts), nli_texts
    assert not any("SAME standing source/conversation." in t for t in nli_texts), nli_texts
