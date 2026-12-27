"""Layer-1 contract tests for the commit endpoint (epic #909 slice 5a, #952).

Covers: §4.5 constraint-table positives/negatives (422 field reasons, 400
class reserved for missing required fields), canonicalization determinism,
L1/L2 reconciliation + the DE2E-7 budget fixtures (Sessions A/B/C), the
supersede-only exemption (R-14), replay duplicate detection, and the
:CommitRecord store (MERGE serialization point — concurrency test is
skip-guarded on live FalkorDB, DE2E-7 negative case a).
"""
from __future__ import annotations  # noqa: I001

import pytest

from tortoise.commit_schema import (
    CommitPayload,
    CommitRecordState,
    Layer1Result,
    MAX_OPERATORS,
    MAX_PAYLOAD_POINTS,
    atomicity_violations,
    canonical_payload,
    compute_client_commit_id,
    is_first_adjudication,
    is_l1_replay,
    plan_commit,
    point_content_id,
    reconcile_payload,
    validate_payload_dict,
    GraphState,
)

# ── Payload factory ───────────────────────────────────────────────────────

_TELEMETRY = {
    "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok"},
    "model": {"provider": "anthropic", "id": "claude-3-7", "cfg_hash": "h1"},
    "counts": {"kept": 5, "candidate": 10, "segment": 12, "window": 3,
               "empty_windows": 0},
    "keep_ratio": 0.5,
    "dedup_hits": 0,
    "frontier_calls": 1,
    "llm_cost_usd": 0.02,
    "extraction_ms": 1234,
    "retry_count": 0,
    "last_error_code": None,
    "confidence_histogram": [0, 0, 0, 0, 0, 0, 0, 1, 2, 2],
}


def _point(i: int, **overrides) -> dict:
    p = {
        "id": f"pt_{i:064d}",
        "content": f"point {i}",
        "pointKind": "decision",
        "reason": "NEW",
        "confidence": 0.9,
        "c_cal": 0.8,
        "about_entities": ["Alpha"],
        "source_ref": "session.md",
        "quote": "",
        "status": "live",
    }
    p.update(overrides)
    return p


def _raw_payload(n_points: int = 1, *, session_id: str = "s1",
                 operators=None, **overrides) -> dict:
    """Raw §6.1 dict with an EMPTY client_commit_id (finalize computes it)."""
    payload = {
        "schema_version": "1",
        "session_id": session_id,
        "client_commit_id": "",
        "captured_at": "2026-08-11T10:00:00Z",
        "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "summary text",
        "story_arc": "arc text",
        "provenance_refs": [{"path": "session.md", "spans": ["0-10"]}],
        "sources": [],
        "entities": [{"name": "Alpha", "kind": "Project",
                      "passes_frequency_gate": True}],
        "points": [_point(i) for i in range(n_points)],
        "operators": operators or [],
        "telemetry": _TELEMETRY,
    }
    payload.update(overrides)
    return payload


def _finalize(raw: dict) -> dict:
    """Compute the canonical client_commit_id over the (possibly mutated)
    payload — mirrors the client's serializer (W-3). E5 (#1537): supersessions
    are part of the canonical once non-empty (site-2 shape, DD-4); an empty
    list leaves the pre-#1350 id untouched."""
    raw["client_commit_id"] = compute_client_commit_id(
        raw["session_id"], raw["points"], raw["entities"], raw["operators"],
        raw["summary"], raw["story_arc"], raw.get("events", []),
        raw.get("supersessions", []))
    return raw


def _check(raw: dict) -> tuple[Layer1Result, CommitPayload | None]:
    """Finalize + run the full Layer-1 gate."""
    return validate_payload_dict(_finalize(raw))


def _valid(n_points: int = 1, **overrides) -> CommitPayload:
    result, payload = _check(_raw_payload(n_points, **overrides))
    assert result.ok, f"fixture payload must validate: {result.errors}"
    return payload


# ── #5202: entities[].kind is a closed-vocab section ─────────────────────────

class TestEntityKindGate5202:
    """The FOURTH kind-bearing section. `entities[].kind` is what the hosted
    door persists verbatim as the Object's `objectKind`, so it gets the same
    closed-vocab check as points/events/sources — and the vocabulary's
    declared spelling is case-SENSITIVE, because a cased variant of a
    canonical kind is the defect (`core:workItem` beside `core:WorkItem`)."""

    def test_declared_spellings_are_admitted(self):
        result, _ = _check(_raw_payload(entities=[
            {"name": "Alpha", "kind": "core:WorkItem",
             "passes_frequency_gate": True},
            {"name": "Alpha", "kind": "Project",
             "passes_frequency_gate": True},
            {"name": "Alpha", "kind": "core:team",
             "passes_frequency_gate": True},
            {"name": "Alpha", "kind": "dev:epic",
             "passes_frequency_gate": True},
        ]))
        assert result.ok, result.errors

    def test_case_variant_and_undeclared_kinds_are_refused(self):
        result, _ = _check(_raw_payload(entities=[
            {"name": "Alpha", "kind": "core:workItem",
             "passes_frequency_gate": True},
            {"name": "Alpha", "kind": "dev:tool",
             "passes_frequency_gate": True},
            {"name": "Alpha", "kind": "totally:madeUp",
             "passes_frequency_gate": True},
        ]))
        assert not result.ok
        assert set(result.errors) == {
            "entities[0].kind", "entities[1].kind", "entities[2].kind"}
        assert result.code == "calibration_mismatch"

    def test_a_hand_built_vocab_without_object_kinds_stays_permissive(self):
        """A compile always fills object_kinds; a hand-built Vocab that omits
        it must not reject every entity kind (the pre-#5202 callers)."""
        from tortoise.commit_schema import Vocab
        hand = Vocab(point_kinds=frozenset({"decision"}),
                     source_kinds=frozenset({"session"}))
        assert hand.object_kinds == frozenset()
        result, _ = validate_payload_dict(
            _finalize(_raw_payload(entities=[
                {"name": "Alpha", "kind": "totally:madeUp",
                 "passes_frequency_gate": True}])), vocab=hand)
        assert result.ok, result.errors


# ── Layer-1: 400 class (missing required fields) ──────────────────────────

class TestRequiredFields:
    """400 is RESERVED for missing required payload fields (issue #952 cap
    resolution; plan §4.5)."""

    @pytest.mark.parametrize("field", [
        "schema_version", "session_id", "client_commit_id", "captured_at",
        "extractor", "points", "telemetry",
    ])
    def test_missing_required_field_is_400_class(self, field):
        raw = _raw_payload()
        del raw[field]
        result, payload = validate_payload_dict(raw)
        assert not result.ok
        assert result.code == "missing_required_fields"
        assert any(field in reason for reason in result.errors["required"])
        assert payload is None

    def test_null_required_field_is_400_class(self):
        raw = _raw_payload()
        raw["session_id"] = None
        result, _ = validate_payload_dict(raw)
        assert result.code == "missing_required_fields"

    def test_non_object_body(self):
        result, _ = validate_payload_dict(["not", "a", "dict"])
        assert not result.ok
        assert "payload" in result.errors


# ── Layer-1: 422 class (shape + semantic violations, §4.5 table) ──────────

class TestLayer1Shape:
    """Pydantic shape violations → 422 field reasons."""

    def test_content_over_1000(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, content="x" * 1001)]))
        assert not result.ok
        assert result.errors["points[0].content"]

    def test_quote_over_200(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, quote="q" * 201)]))
        assert not result.ok
        assert result.errors["points[0].quote"]

    def test_confidence_and_c_cal_are_plain_floats(self):
        # contract says float — no invented range
        assert _valid(points=[_point(0, confidence=1.05, c_cal=-0.2)]) \
            is not None

    def test_reason_cut_values_422(self):
        # CONNECTS/RESOLVES CUT in v1 — no defined server behavior (§6.1)
        result, _ = _check(_raw_payload(
            points=[_point(0, reason="CONNECTS")]))
        assert not result.ok
        assert result.errors["points[0].reason"]

    def test_bad_status_422(self):
        result, _ = _check(_raw_payload(points=[_point(0, status="retracted")]))
        assert not result.ok
        assert result.errors["points[0].status"]

    def test_non_pt_id_422(self):
        result, _ = _check(_raw_payload(points=[_point(0, id="op_123")]))
        assert not result.ok
        assert result.errors["points[0].id"]

    def test_bad_schema_version_422(self):
        result, _ = validate_payload_dict(_finalize(
            _raw_payload(schema_version="2")))
        assert not result.ok
        assert result.errors["schema_version"]

    def test_bad_captured_at_422(self):
        result, _ = _check(_raw_payload(captured_at="yesterday"))
        assert not result.ok
        assert result.errors["captured_at"]

    def test_histogram_must_have_10_buckets(self):
        raw = _raw_payload()
        raw["telemetry"] = {**_TELEMETRY, "confidence_histogram": [1, 2]}
        result, _ = validate_payload_dict(_finalize(raw))
        assert not result.ok
        assert result.errors["telemetry.confidence_histogram"]

    def test_unknown_extra_field_422(self):
        # extra="forbid" — the contract is exact; drift must not be silent
        result, _ = _check(_raw_payload(unexpected="nope"))
        assert not result.ok
        assert any(k.startswith("unexpected") for k in result.errors)

    def test_empty_payload_is_valid(self):
        # extract-nothing commit (DE2E-8): empty commit is normal and valid
        result, payload = _check(_raw_payload(
            n_points=0, entities=[], operators=[]))
        assert result.ok
        assert payload is not None


class TestE1DateFields:
    """E1 (#1533): additive-optional Point.when + CommitEvent.started_at —
    dated payloads validate (extra="forbid" would reject them otherwise),
    undated payloads validate byte-identical (defaults = absent)."""

    def test_dated_payload_validates(self):
        raw = _raw_payload(1)
        raw["points"][0]["when"] = "2026-08-01"
        raw["events"] = [{
            "id": "ev_" + "1" * 62,
            "eventKind": "decision",
            "content": "we decided X",
            "about_entities": ["Alpha"],
            "source_ref": "session.md",
            "captured_at": "2026-08-11T10:00:00Z",
            "started_at": "2026-08-01",
        }]
        result, payload = validate_payload_dict(_finalize(raw))
        assert result.ok, result.errors
        assert payload.points[0].when == "2026-08-01"
        assert payload.events[0].started_at == "2026-08-01"

    def test_dated_payload_rejects_junk_when(self):
        """max_length=40 caps the when slot — junk (over-long) is 422, not
        silently stored."""
        raw = _raw_payload(1)
        raw["points"][0]["when"] = "x" * 41
        result, _ = validate_payload_dict(_finalize(raw))
        assert not result.ok
        assert any("when" in k for k in result.errors)

    def test_when_rejects_non_iso(self):
        """Code-review fix: Point.when enforces the ISO date contract at
        Layer-1 (mirrors CommitEvent.started_at) so a direct client cannot
        store junk as p.when; "" (undated) still validates."""
        raw = _raw_payload(1)
        raw["points"][0]["when"] = "next tuesday"
        result, _ = validate_payload_dict(_finalize(raw))
        assert not result.ok
        assert any("when" in k for k in result.errors)
        # undated ("") and valid ISO still pass
        ok, _ = validate_payload_dict(_finalize(_raw_payload(1)))
        assert ok
        raw3 = _raw_payload(1)
        raw3["points"][0]["when"] = "2026-08-01T10:00:00"
        ok3, _ = validate_payload_dict(_finalize(raw3))
        assert ok3

    def test_started_at_rejects_non_iso(self):
        """Code-review fix: CommitEvent.started_at enforces the ISO date
        contract at Layer-1 (a direct client cannot store junk as e.startedAt)."""
        raw = _raw_payload(1)
        raw["events"] = [{
            "id": "ev_" + "2" * 62,
            "eventKind": "decision",
            "content": "we decided X",
            "about_entities": ["Alpha"],
            "source_ref": "session.md",
            "started_at": "next tuesday",
        }]
        result, _ = validate_payload_dict(_finalize(raw))
        assert not result.ok
        assert any("started_at" in k for k in result.errors)

        raw2 = _raw_payload(1)
        raw2["events"] = [{
            "id": "ev_" + "2" * 62,
            "eventKind": "decision",
            "content": "we decided X",
            "about_entities": ["Alpha"],
            "source_ref": "session.md",
            "started_at": "x" * 41,
        }]
        result2, _ = validate_payload_dict(_finalize(raw2))
        assert not result2.ok

    def test_undated_payload_validates_byte_identical(self):
        raw = _raw_payload(1)
        result, payload = validate_payload_dict(_finalize(raw))
        assert result.ok
        assert payload.points[0].when == ""
        assert payload.events == []


class TestLayer1Semantic:
    """Cross-field deterministic checks (plan §4.5 / §6.1 Layer-1 block)."""

    def test_unknown_point_kind_422_calibration_mismatch(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, pointKind="bogusKind")]))
        assert not result.ok
        assert result.errors["points[0].pointKind"]
        assert result.code == "calibration_mismatch"

    def test_pack_point_kinds_accepted(self):
        # closed vocab compiled from PackRegistry at RUNTIME: bare pack kind
        # + namespaced + core event kind. dev:bug moved to OBJECT kinds with
        # the problem family (0.3.0), and #7848 moved `requirement` to an
        # Object kind too — use a still-point dev kind here.
        assert _valid(points=[_point(0, pointKind="technicalDebt")])
        assert _valid(points=[_point(0, pointKind="dev:technicalDebt")])
        assert _valid(points=[_point(0, pointKind="event")])

    def test_unknown_source_kind_422(self):
        result, _ = _check(_raw_payload(
            sources=[{"sourceKind": "bogusKind", "url": "https://x",
                      "credibilityTier": "T2", "contentHash": "h"}],
            points=[_point(0, source_ref="https://x")]))
        assert not result.ok
        assert result.errors["sources[0].sourceKind"]
        assert result.code == "calibration_mismatch"

    def test_agent_session_source_kind_accepted(self):
        assert _valid(
            sources=[{"sourceKind": "agentSession", "url": "https://x",
                      "credibilityTier": "T3", "contentHash": "h"}],
            points=[_point(0, source_ref="https://x")])

    def test_missing_source_ref(self):
        result, _ = _check(_raw_payload(points=[_point(0, source_ref="")]))
        assert not result.ok
        assert result.errors["points[0].source_ref"]

    def test_dangling_source_ref(self):
        result, _ = _check(_raw_payload(points=[_point(0, source_ref="ghost")]))
        assert not result.ok
        assert "points[0].source_ref" in result.errors

    def test_source_ref_resolves_to_emitted_source(self):
        # source_ref ∈ {session source} ∪ emitted sources[] (§4.5)
        assert _valid(
            sources=[{"sourceKind": "github_issue", "url": "https://github.com/x",
                      "credibilityTier": "T2", "contentHash": "h"}],
            points=[_point(0, source_ref="https://github.com/x")])

    def test_about_entities_subset(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, about_entities=["Alpha", "Ghost"])]))
        assert not result.ok
        assert result.errors["points[0].about_entities"]

    def test_dangling_operator_src(self):
        pt0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        pt1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        result, _ = _check(_raw_payload(operators=[
            {"src": "pt_missing", "dst": pt1, "op_type": "IMPL"}]))
        assert not result.ok
        assert result.errors["operators[0].src"]
        assert result.errors["operators[0].dst"]  # pt_..01 not emitted either
        # src/dst must resolve against EMITTED point ids — a valid ref passes
        result, _ = _check(_raw_payload(n_points=2, operators=[
            {"src": pt0, "dst": pt1, "op_type": "IMPL"}]))
        assert result.ok

    def test_impl_operator_ok(self):
        assert _valid(n_points=2, operators=[
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "IMPL"}])

    def test_nand_direction_required(self):
        raw = _raw_payload(operators=[
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "NAND"}])
        result, _ = _check(raw)
        assert not result.ok
        assert result.errors["operators[0].direction"]

    def test_nand_direction_present_ok(self):
        assert _valid(n_points=2, operators=[
            {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
             "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
             "op_type": "NAND", "direction": "unidirectional"}])

    def test_mitigates_shape_violations(self):
        pt0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        pt1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        base_ops = [
            {"src": pt0, "dst": pt1, "op_type": "IMPL"},
        ]
        # target not emitted → semantic violation
        result, _ = _check(_raw_payload(n_points=2, operators=base_ops + [  # noqa: RUF005
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "target": {"src": pt1, "dst": pt0, "op_type": "IMPL"},
             "strength": 0.3}]))
        assert not result.ok
        assert result.errors["operators[1].target"]

        # target not IMPL → pydantic Literal (shape)
        result, _ = _check(_raw_payload(n_points=2, operators=base_ops + [  # noqa: RUF005
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "target": {"src": pt0, "dst": pt1, "op_type": "NAND"},
             "strength": 0.3}]))
        assert not result.ok
        assert result.errors["operators[1].target.op_type"]

        # strength out of range [0.10, 0.50] → shape (pydantic ge/le)
        result, _ = _check(_raw_payload(n_points=2, operators=base_ops + [  # noqa: RUF005
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "target": {"src": pt0, "dst": pt1, "op_type": "IMPL"},
             "strength": 0.05}]))
        assert not result.ok
        assert result.errors["operators[1].strength"]

        # strength missing → semantic
        result, _ = _check(_raw_payload(n_points=2, operators=base_ops + [  # noqa: RUF005
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "target": {"src": pt0, "dst": pt1, "op_type": "IMPL"}}]))
        assert not result.ok
        assert result.errors["operators[1].strength"]

        # target missing → semantic
        result, _ = _check(_raw_payload(n_points=2, operators=base_ops + [  # noqa: RUF005
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "strength": 0.3}]))
        assert not result.ok
        assert result.errors["operators[1].target"]

    def test_mitigates_valid(self):
        pt0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        pt1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        assert _valid(n_points=2, operators=[
            {"src": pt0, "dst": pt1, "op_type": "IMPL"},
            {"src": pt0, "dst": pt1, "op_type": "MITIGATES",
             "target": {"src": pt0, "dst": pt1, "op_type": "IMPL"},
             "strength": 0.5}])


class TestPayloadCaps:
    """Per-type caps are Layer-1 → 422 (issue #952 cap resolution; the 50
    budget ceiling counts NET-NEW → 402 — different number, §4.4)."""

    def test_51_point_payload_422(self):
        # DE2E-7: raw payload point count > MAX_PAYLOAD_POINTS → 422
        result, _ = _check(_raw_payload(n_points=MAX_PAYLOAD_POINTS + 1))
        assert not result.ok
        assert any("MAX_PAYLOAD_POINTS" in r
                   for r in result.errors["points"])

    def test_exactly_50_points_ok(self):
        result, _ = _check(_raw_payload(n_points=MAX_PAYLOAD_POINTS))
        assert result.ok

    def test_501_entities_422(self):
        result, _ = _check(_raw_payload(entities=[
            {"name": f"e{i}", "kind": "Project", "passes_frequency_gate": True}
            for i in range(501)]))
        assert not result.ok
        assert result.errors["entities"]

    def test_501_operators_422(self):
        pt0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        pt1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        result, _ = _check(_raw_payload(operators=[
            {"src": pt0 if i % 2 == 0 else pt1,
             "dst": pt1 if i % 2 == 0 else pt0,
             "op_type": "IMPL"} for i in range(501)]))
        assert not result.ok
        assert result.errors["operators"]

    def test_caps_independent_not_summed(self):
        # 40 points + 300 entities + 300 operators — each under its OWN cap
        # (40 ≤ 50, 300 ≤ 500, 300 ≤ 500); the caps are NOT summed, so the
        # combined 640 payload items are valid
        pt0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
        pt1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"
        result, _ = _check(_raw_payload(
            n_points=40,
            entities=(
                [{"name": "Alpha", "kind": "Project",
                  "passes_frequency_gate": True}]
                + [{"name": f"e{i}", "kind": "Project",
                    "passes_frequency_gate": True} for i in range(299)]
            ),
            operators=[{"src": pt0, "dst": pt1, "op_type": "IMPL"}
                       for _ in range(300)]))
        assert result.ok


class TestCommitIdMismatch:
    def test_recomputed_hash_mismatch(self):
        # the id is NOT opaque — the server recomputes it (§6.1)
        raw = _raw_payload()
        raw["client_commit_id"] = "deadbeef"
        result, _ = validate_payload_dict(raw)
        assert not result.ok
        assert result.errors["client_commit_id"]
        assert result.code == "commit_id_mismatch"

    def test_mismatch_precedes_calibration_code(self):
        raw = _raw_payload(points=[_point(0, pointKind="bogus")])
        raw["client_commit_id"] = "deadbeef"
        result, _ = validate_payload_dict(raw)
        assert result.code == "commit_id_mismatch"
        assert "points[0].pointKind" in result.errors

    def test_confidence_artifacts_do_not_break_id(self):
        # confidence/c_cal/status/reason EXCLUDED from the canonical hash —
        # a client may re-serialize with different LLM artifacts
        a = _raw_payload()
        b = _raw_payload(points=[_point(0, confidence=0.1, c_cal=0.2,
                                        status="draft", reason="REVISES")])
        assert compute_client_commit_id(
            a["session_id"], a["points"], a["entities"], a["operators"],
            a["summary"], a["story_arc"]) == compute_client_commit_id(
            b["session_id"], b["points"], b["entities"], b["operators"],
            b["summary"], b["story_arc"])


# ── Participant slots (#1418: object + event-as-content) ─────────────────────

_SLOTS = {
    # #5202: `team` is the declared bare spelling of the core Subject kind
    # `core:team`; `Team` is in no vocabulary. The fixture used the undeclared
    # capitalisation while `entities[].kind` went unchecked — Layer-1 now
    # gates that section, as it already did points/events/sources.
    "subject": [{"name": "Alpha", "kind": "team", "confidence": 0.8}],
    "object": [{"name": "Alpha", "kind": "Project", "confidence": 0.9}],
    "event": [{"name": "the Aug 3 meeting", "kind": "meeting",
                "confidence": 0.7}],
}

# emitted entities the _SLOTS subject/object refs must resolve against
_SLOT_ENTITIES = [
    {"name": "Alpha", "kind": "Project", "passes_frequency_gate": True},
    {"name": "Alpha", "kind": "team", "passes_frequency_gate": True},
]


class TestParticipantSlots:
    """#1418 — commit_schema ACCEPTS the S1 typed-slot contract from the
    #1370 re-validation (additive-optional, extra="forbid" shape)."""

    def test_point_accepts_slots(self):
        result, payload = _check(_raw_payload(
            entities=_SLOT_ENTITIES, points=[_point(0, slots=_SLOTS)]))
        assert result.ok, result.errors
        assert payload.points[0].slots.subject[0].confidence == 0.8

    def test_event_accepts_slots(self):
        raw = _raw_payload(entities=_SLOT_ENTITIES)
        raw["events"] = [{"id": "ev_" + "1" * 62, "eventKind": "meeting",
                           "content": "the Aug 3 meeting concluded X",
                           "confidence": 0.9, "about_entities": ["Alpha"],
                           "source_ref": "session.md", "slots": _SLOTS}]
        result, payload = _check(raw)
        assert result.ok, result.errors
        assert payload.events[0].slots.event[0].name == "the Aug 3 meeting"

    def test_additive_optional_old_payloads_validate(self):
        # pre-#1418 payloads (no slots) must validate unchanged AND keep the
        # same commit id (additive field must not change old ids)
        raw = _raw_payload()
        before = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"],
            raw.get("events", []))
        result, payload = _check(raw)
        assert result.ok
        assert payload.points[0].slots is None
        assert raw["client_commit_id"] == before

    def test_empty_slots_object_is_valid(self):
        result, _ = _check(_raw_payload(points=[_point(0, slots={})]))
        assert result.ok, result.errors

    def test_subject_object_slot_names_must_reference_entities(self):
        # mirrors the about_entities check — the "inherited" fail-closed
        # direction the #1370 re-validation names (typed slots reuse entity
        # names; names must resolve against emitted entities[])
        result, _ = _check(_raw_payload(points=[_point(
            0, slots={"subject": [{"name": "Ghost", "kind": "team",
                                    "confidence": 0.8}]})]))
        assert not result.ok
        assert result.errors["points[0].slots.subject"]

    def test_slot_kind_mismatch_422(self):
        # the D6 key is (name, kind) — a slot whose name exists but whose
        # kind doesn't match any emitted entity must not bind
        result, _ = _check(_raw_payload(points=[_point(0, slots=_SLOTS)]))
        assert not result.ok
        assert result.errors["points[0].slots.subject"]

    def test_slot_bare_kind_matches_namespaced_entity(self):
        # "plan" ≡ "core:plan" (namespace-preserving merge spelling)
        result, _ = _check(_raw_payload(entities=[
            {"name": "Alpha", "kind": "core:plan",
             "passes_frequency_gate": True}],
            points=[_point(0, slots={"object": [
                {"name": "Alpha", "kind": "plan", "confidence": 0.9}]})]))
        assert result.ok, result.errors

    def test_event_slot_not_entity_checked(self):
        # event-as-content: the write-path resolver owns event-slot
        # resolution (#1370); Layer-1 must NOT 422 on it
        result, _ = _check(_raw_payload(
            entities=_SLOT_ENTITIES, points=[_point(0, slots=_SLOTS)]))
        assert result.ok, result.errors

    def test_slot_confidence_out_of_range_422(self):
        result, _ = _check(_raw_payload(points=[_point(
            0, slots={"subject": [{"name": "Alpha", "kind": "team",
                                    "confidence": 1.5}]})]))
        assert not result.ok
        assert any(k.startswith("points[0].slots") for k in result.errors)

    def test_slot_unknown_role_key_422(self):
        # extra="forbid" — the role vocabulary is exactly subject/object/event
        result, _ = _check(_raw_payload(points=[_point(
            0, slots={"agent": [{"name": "Alpha", "kind": "Role",
                                  "confidence": 0.8}]})]))
        assert not result.ok
        assert any(k.startswith("points[0].slots") for k in result.errors)

    def test_slot_confidence_excluded_from_canonical(self):
        # per-slot confidence is an LLM artifact — same rule as confidence/
        # c_cal: it must NOT change the commit id
        a = _raw_payload(points=[_point(0, slots=_SLOTS)])
        b = _raw_payload(points=[_point(0, slots={
            "subject": [{"name": "Alpha", "kind": "team",
                          "confidence": 0.99}],
            "object": [{"name": "Alpha", "kind": "Project",
                          "confidence": 0.99}],
            "event": [{"name": "the Aug 3 meeting", "kind": "meeting",
                        "confidence": 0.99}]})])
        assert compute_client_commit_id(
            a["session_id"], a["points"], a["entities"], a["operators"],
            a["summary"], a["story_arc"], a.get("events", [])) == \
            compute_client_commit_id(
                b["session_id"], b["points"], b["entities"],
                b["operators"], b["summary"], b["story_arc"],
                b.get("events", []))

    def test_slot_name_change_changes_id(self):
        a = _raw_payload(points=[_point(0, slots=_SLOTS)])
        b = _raw_payload(points=[_point(0, slots={
            "subject": [{"name": "Beta", "kind": "team",
                          "confidence": 0.8}],
            "object": [{"name": "Alpha", "kind": "Project",
                          "confidence": 0.9}],
            "event": [{"name": "the Aug 3 meeting", "kind": "meeting",
                        "confidence": 0.7}]})])
        assert compute_client_commit_id(
            a["session_id"], a["points"], a["entities"], a["operators"],
            a["summary"], a["story_arc"], a.get("events", [])) != \
            compute_client_commit_id(
                b["session_id"], b["points"], b["entities"],
                b["operators"], b["summary"], b["story_arc"],
                b.get("events", []))


class TestAtomicity:
    def test_coordination_cue(self):
        assert atomicity_violations("we will ship A and B and C", "decision")

    def test_serial_list(self):
        assert atomicity_violations(
            "we chose option A, option B, option C", "decision")

    def test_numbered_list(self):
        assert atomicity_violations(
            "1) ship A 2) ship B", "decision")

    def test_two_commissive_predicates_on_decision(self):
        assert atomicity_violations(
            "we will ship A and we will ship B", "decision")

    def test_single_commissive_ok(self):
        assert not atomicity_violations("we will ship A", "decision")

    def test_non_decision_ignores_commissive_count(self):
        # commissive-predicate rule is decision-class only — but the
        # coordination-cue rule applies to ALL points, so avoid and/but/or
        assert not atomicity_violations(
            "we will ship A, we will ship B", "statement")
        assert atomicity_violations(
            "we will ship A, we will ship B", "decision")

    def test_clean_statement_ok(self):
        assert not atomicity_violations(
            "the migration reduced query latency by 40%", "observation")

    def test_compound_point_422_in_layer1(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, content="we will ship A and B and C")]))
        assert not result.ok
        assert result.errors["points[0].atomicity"]

    def test_common_and_phrase_is_flagged_by_design(self):
        # the deterministic E9 mirror is intentionally strict: any and/but/or
        # token flags the point client-side (the extractor should not emit
        # it); a truly clean single assertion passes
        assert atomicity_violations("research and development costs rose",
                                    "observation")
        assert not atomicity_violations(
            "research costs rose 12% in Q2", "observation")


# ── Canonicalization ──────────────────────────────────────────────────────

class TestCanonicalization:
    def test_same_input_same_hash(self):
        entity = {"name": "Alpha", "kind": "Project",
                  "passes_frequency_gate": True}
        a = canonical_payload("s1", [_point(0)], [entity], [], "sum", "arc")
        b = canonical_payload("s1", [_point(0)], [entity], [], "sum", "arc")
        assert a == b
        assert compute_client_commit_id("s1", [_point(0)], [entity], [],
                                        "sum", "arc") == \
            compute_client_commit_id("s1", [_point(0)], [entity], [],
                                     "sum", "arc")

    def test_key_order_independence(self):
        # dict key insertion order must not matter (sorted keys at every level)
        raw1 = _finalize(_raw_payload())
        shuffled = {k: raw1[k] for k in reversed(list(raw1.keys()))}
        raw2 = _finalize(shuffled)
        assert raw1["client_commit_id"] == raw2["client_commit_id"]

    def test_array_order_independence(self):
        pts = [_point(0), _point(1), _point(2)]
        id_a = compute_client_commit_id("s1", pts, [], [], "s", "a")
        id_b = compute_client_commit_id("s1", list(reversed(pts)), [], [],
                                        "s", "a")
        assert id_a == id_b

    def test_about_entities_order_independence(self):
        # about_entities is sorted in the canonical — order must not matter
        pt_a = _point(0, about_entities=["Alpha", "Beta"])
        pt_b = _point(0, about_entities=["Beta", "Alpha"])
        assert compute_client_commit_id("s1", [pt_a], [], [], "s", "a") == \
            compute_client_commit_id("s1", [pt_b], [], [], "s", "a")

    def test_float_rounding_3dp(self):
        op = {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
              "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
              "op_type": "MITIGATES",
              "target": {"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
                         "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
                         "op_type": "IMPL"},
              "strength": 0.123456}
        canon = canonical_payload("s1", [], [], [op], "s", "a")
        assert '"strength":0.123' in canon
        # 0.123456 and 0.123449 round identically → same canonical
        op2 = {**op, "strength": 0.123449}
        assert canonical_payload("s1", [], [], [op2], "s", "a") == canon

    def test_excluded_fields_not_in_canonical(self):
        pts = [_point(0)]
        canon = canonical_payload("s1", pts, [], [], "s", "a")
        assert "confidence" not in canon
        assert "c_cal" not in canon
        assert "status" not in canon
        assert "reason" not in canon
        assert "captured_at" not in canon

    def test_included_fields_change_hash(self):
        a = compute_client_commit_id("s1", [_point(0, content="X")], [], [],
                                     "s", "a")
        b = compute_client_commit_id("s1", [_point(0, content="Y")], [], [],
                                     "s", "a")
        assert a != b

    def test_models_and_dicts_canonicalize_identically(self):
        payload = _valid()
        canon_model = canonical_payload(
            payload.session_id, payload.points, payload.entities,
            payload.operators, payload.summary, payload.story_arc)
        raw = _raw_payload()
        canon_dict = canonical_payload(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"])
        assert canon_model == canon_dict

    def test_point_content_id(self):
        from tortoise.ids import content_hash
        assert point_content_id("hello") == f"pt_{content_hash('hello')}"
        assert point_content_id("hello") != point_content_id("world")


def _without_supersessions(raw: dict) -> str:
    """Pre-#1350 call shape — no supersessions arg."""
    return compute_client_commit_id(
        raw["session_id"], raw["points"], raw["entities"],
        raw["operators"], raw["summary"], raw["story_arc"],
        raw.get("events", []))


class TestE5Supersessions:
    """E5 (#1537) — point-level supersession records ride the EXISTING
    SupersessionRecord field (pt_ prefix dispatch at the write sites; DD-3):
    validate_layer1 (site 3) recomputes the client_commit_id over non-empty
    supersessions, so a payload carrying a point record passes the gate, and
    an EMPTY list keeps the pre-#1350 id (the additive contract)."""

    def test_validate_layer1_accepts_point_supersessions_commit_id(self):
        raw = _raw_payload(n_points=1)
        raw["supersessions"] = [
            {"superseded": "pt_old", "supersedes_by": "pt_new",
             "evidence": "fact-value contradiction (later session value "
                          "change)"}]
        result, model = _check(raw)
        assert result.ok, result.errors
        assert model is not None and len(model.supersessions) == 1
        assert model.supersessions[0].superseded == "pt_old"

    def test_empty_supersessions_keeps_preexisting_id(self):
        """Pre-#1350 additive contract: an EMPTY supersessions list must not
        change the commit id vs the pre-key call shape."""
        raw = _raw_payload(n_points=1)
        with_key = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"],
            raw.get("events", []), raw.get("supersessions", []))
        without_key = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"],
            raw.get("events", []))
        assert with_key == without_key

    def test_point_supersessions_change_the_id(self):
        """A changed point supersession changes the id (replay-safe) — the
        canonical includes the record once non-empty."""
        raw = _raw_payload(n_points=1)
        a = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"],
            raw.get("events", []),
            [{"superseded": "pt_a", "supersedes_by": "pt_b",
              "evidence": "e"}])
        b = compute_client_commit_id(
            raw["session_id"], raw["points"], raw["entities"],
            raw["operators"], raw["summary"], raw["story_arc"],
            raw.get("events", []),
            [{"superseded": "pt_a", "supersedes_by": "pt_c",
              "evidence": "e"}])
        assert a != b
        assert a != _without_supersessions(raw)


def _supersession(i: int, **overrides) -> dict:
    s = {"superseded": f"pt_old{i}", "supersedes_by": f"pt_new{i}",
         "evidence": "fact-value contradiction"}
    s.update(overrides)
    return s


class TestSupersessionBounds:
    """#2243 hardening: the supersession payload surface is BOUNDED — an
    oversized record batch is a clean 422 instead of amplifying the write
    path's one-WARN-per-record channel. The count cap mirrors the
    entities/operators per-type cap (MAX_OPERATORS).

    ⛔ ``superseded``/``supersedes_by`` are deliberately NOT capped: they
    carry entity NAMES, which are IDENTITY stored VERBATIM (#5370/#5390
    removed the fold's 200-char successor cap as lossy). That decision is
    PINNED by ``test_long_successor_name_is_valid`` below."""

    def test_evidence_over_200_422(self):
        # evidence is free text — capped at 200 mirroring Point.quote (:382),
        # so MBs of evidence inside the body cap cannot reach the WARN path.
        raw = _raw_payload()
        raw["supersessions"] = [_supersession(0, evidence="e" * 201)]
        result, _ = _check(raw)
        assert not result.ok
        assert result.errors["supersessions[0].evidence"]

    def test_evidence_at_200_ok(self):
        raw = _raw_payload()
        raw["supersessions"] = [_supersession(0, evidence="e" * 200)]
        result, model = _check(raw)
        assert result.ok, result.errors
        assert model is not None

    def test_501_supersessions_422(self):
        raw = _raw_payload()
        raw["supersessions"] = [
            _supersession(i) for i in range(MAX_OPERATORS + 1)]
        result, _ = _check(raw)
        assert not result.ok
        assert any("MAX_OPERATORS" in r
                   for r in result.errors["supersessions"])

    def test_exactly_max_supersessions_ok(self):
        # the boundary is inclusive — exactly MAX_OPERATORS records pass
        raw = _raw_payload()
        raw["supersessions"] = [
            _supersession(i) for i in range(MAX_OPERATORS)]
        result, _ = _check(raw)
        assert result.ok, result.errors

    def test_long_successor_name_is_valid(self):
        """#5370/#5390 PIN: Object names are IDENTITY, stored verbatim — the
        fold's 200-char cap was removed as LOSSY, so a >200-char successor
        name MUST keep validating (the reproduced repro used a 255-char
        name). A regression that adds max_length to supersedes_by (or
        superseded) fails here."""
        long_name = "gh-issue-title-" + "x" * 241  # 255 chars
        assert len(long_name) > 200
        raw = _raw_payload()
        raw["supersessions"] = [_supersession(
            0, superseded="pt_old", supersedes_by=long_name)]
        result, model = _check(raw)
        assert result.ok, result.errors
        assert model is not None
        assert model.supersessions[0].supersedes_by == long_name


# ── Per-request COLLECTION bounds (#4051 §3.3) ────────────────────────────

def _event(i: int, **overrides) -> dict:
    """A minimal valid ``CommitEvent``: content-addressed id, closed-vocab
    kind, and a ``source_ref`` that resolves to the session Source the
    default ``provenance_refs`` entry mints."""
    e = {"id": "ev_" + f"{i:062d}", "eventKind": "decision",
         "content": f"event {i}", "about_entities": [],
         "source_ref": "session.md", "captured_at": "2026-08-11T10:00:00Z"}
    e.update(overrides)
    return e


def _source(i: int) -> dict:
    return {"sourceKind": "github_issue", "url": f"https://github.com/x/{i}",
            "credibilityTier": "T2", "contentHash": "h"}


def _ref(i: int) -> dict:
    return {"path": f"doc{i}.md", "spans": ["0-10"]}


class TestCommitCollectionBounds:
    """#4051 (§3.3): every payload collection that grows stored data ONE ENTRY
    at a time is capped at Layer-1 → 422, exactly like ``points``/``entities``/
    ``operators``/``supersessions``.

    WHY. ``_execute_commit_writes`` mints one ``:Event`` + one ``produces``
    edge per ``events[]`` entry, one ``:Source`` per ``sources[]`` entry, and
    the session ``:Source`` whose stored ``provenance_spans`` property is
    every ``provenance_refs[].spans`` concatenated. None of the three had a
    count cap, so the only bound on how many nodes ONE request creates was the
    8 MiB request body — at the 1000-char event-content cap that is ~8k event
    nodes from a single legal request, at 300 requests/min/key.

    ⛔ These are REQUEST-SHAPE bounds (Layer-1 → 422), NOT retention bounds.
    What a tenant may KEEP is unchanged: sessions stay unlimited (#4010) and
    there is still no eviction window (#3853). A future reader must not
    "improve" these into a storage cap — that would be a reversal, not a fix.
    """

    @pytest.mark.parametrize("field,cap_name,make", [
        ("events", "MAX_EVENTS", _event),
        ("sources", "MAX_SOURCES", _source),
        ("provenance_refs", "MAX_PROVENANCE_REFS", _ref),
    ])
    def test_over_cap_422(self, field, cap_name, make):
        from tortoise import quota

        cap = getattr(quota, cap_name)
        raw = _raw_payload(n_points=0 if field == "provenance_refs" else 1)
        raw[field] = [make(i) for i in range(cap + 1)]
        result, _ = _check(raw)
        assert not result.ok
        assert any(cap_name in r for r in result.errors[field]), result.errors

    @pytest.mark.parametrize("field,make", [
        ("events", _event),
        ("sources", _source),
        ("provenance_refs", _ref),
    ])
    def test_exactly_at_cap_ok(self, field, make):
        from tortoise import quota

        cap = {"events": quota.MAX_EVENTS, "sources": quota.MAX_SOURCES,
               "provenance_refs": quota.MAX_PROVENANCE_REFS}[field]
        raw = _raw_payload(n_points=0 if field == "provenance_refs" else 1)
        raw[field] = [make(i) for i in range(cap)]
        result, model = _check(raw)
        assert result.ok, result.errors
        assert len(getattr(model, field)) == cap

    def test_the_gate_reads_the_constant(self, monkeypatch):
        """Non-vacuity for the cap: the check is gated on the QUOTA constant,
        not on a hard-coded 500. Lowering the constant moves the boundary.

        Without this, a cap could be satisfied by any number that happens to
        sit above the fixtures and no boundary would ever be exercised."""
        import tortoise.commit_schema as cs

        monkeypatch.setattr(cs, "MAX_EVENTS", 3)
        raw = _raw_payload()
        raw["events"] = [_event(i) for i in range(4)]
        result, _ = _check(raw)
        assert not result.ok
        assert any("MAX_EVENTS (3)" in r for r in result.errors["events"])

        raw["events"] = [_event(i) for i in range(3)]
        result, _ = _check(raw)
        assert result.ok, result.errors

    def test_a_capped_collection_is_still_an_ordinary_payload(self):
        """The caps do not change the EMPTY-collection contract: a payload
        that omits all three arrays validates byte-identically to before
        (additive, no migration — the #1350 additive shape)."""
        raw = _raw_payload(n_points=0, events=[], sources=[],
                           provenance_refs=[])
        result, model = _check(raw)
        assert result.ok, result.errors
        assert (model.events, model.sources, model.provenance_refs) == ([], [], [])


# ── L2 reconciliation + budget (DE2E-7 Sessions A/B/C) ────────────────────

def _ten_new_points() -> list[dict]:
    # 10 fresh points (ids 2..11 — distinct from any prior state ids)
    return [_point(i) for i in range(2, 12)]


def _payload_with(points, **kw) -> CommitPayload:
    """Build a parsed CommitPayload with the given point dicts."""
    raw = _raw_payload(n_points=0, entities=[], operators=[], **kw)
    raw["points"] = points
    return CommitPayload.model_validate(_finalize(raw))


class TestReconcile:
    def test_merge_same_id_same_content(self):
        payload = _payload_with([_point(0)])
        state = GraphState(points={"pt_0000000000000000000000000000000000000000000000000000000000000000": "point 0"})
        rec = reconcile_payload(payload, state)
        assert rec.points[0].action == "merge"
        assert rec.net_new == 0

    def test_supersede_candidate_on_changed_content(self):
        # same id + CHANGED content → supersede CANDIDATE: new content-
        # addressed id, supersede_point WRITE is #953's (PL2)
        payload = _payload_with([_point(0, content="new text")])
        state = GraphState(points={"pt_0000000000000000000000000000000000000000000000000000000000000000": "old text"})
        rec = reconcile_payload(payload, state)
        assert rec.points[0].action == "supersede"
        assert rec.points[0].supersede_id == point_content_id("new text")
        assert rec.net_new == 0  # R-14: supersede-only delta is exempt

    def test_new_point_counts(self):
        payload = _payload_with([_point(0)])
        rec = reconcile_payload(payload, GraphState())
        assert rec.points[0].action == "new"
        assert rec.net_new == 1

    def test_entities_and_operators_merge_keys(self):
        entities = [{"name": "Alpha", "kind": "Project",
                     "passes_frequency_gate": True}]
        ops = [{"src": "pt_0000000000000000000000000000000000000000000000000000000000000000",
                "dst": "pt_0000000000000000000000000000000000000000000000000000000000000001",
                "op_type": "IMPL"}]
        raw = _raw_payload(n_points=0, entities=entities, operators=ops)
        raw["points"] = [_point(0), _point(1)]
        payload = CommitPayload.model_validate(_finalize(raw))
        state = GraphState(
            entities={("Alpha", "Project")},
            operators={("pt_0000000000000000000000000000000000000000000000000000000000000000",
                        "pt_0000000000000000000000000000000000000000000000000000000000000001",
                        "IMPL")})
        rec = reconcile_payload(payload, state)
        assert rec.entities[0].action == "merge"
        assert rec.operators[0].action == "merge"
        assert rec.net_new == 2  # both points are new; entities/operators merge


class TestBudgetDE2E7:
    """The DE2E-7 budget fixtures: Sessions A/B/C + R-14 exemption."""

    def test_session_a_prior_20_plus_10_held(self):
        # Session A: prior commit of 20 → +10 → cumulative 30 → held[10]
        state = GraphState(value_nodes_created=20)
        payload = _payload_with(_ten_new_points())
        plan = plan_commit(payload, state, record=None)
        assert not plan.duplicate
        assert plan.first_adjudication
        assert plan.reconcile.net_new == 10
        assert plan.budget.outcome == "held"
        assert len(plan.budget.held_point_ids) == 10
        assert plan.budget.cumulative_after == 30

    def test_session_a_resubmission_writes_ceiling_only(self):
        # PL3 promotion: re-submission of a held commit is checked against
        # the 50-ceiling ONLY → 20+10=30 ≤ 50 → written (no infinite hold)
        state = GraphState(value_nodes_created=20)
        payload = _payload_with(_ten_new_points())
        held_record = CommitRecordState(
            client_commit_id="cid", session_id="s1", status="held",
            write_ops_billed=0)
        assert not is_l1_replay(held_record)
        assert not is_first_adjudication(held_record)
        plan = plan_commit(payload, state, record=held_record)
        assert plan.budget.outcome == "ok"
        assert plan.budget.held_point_ids == []
        assert plan.budget.cumulative_after == 30

    def test_session_b_prior_45_plus_10_402(self):
        # Session B: prior 45 → +10 → cumulative 55 → 402, nothing written
        state = GraphState(value_nodes_created=45)
        payload = _payload_with(_ten_new_points())
        plan = plan_commit(payload, state, record=None)
        assert plan.budget.outcome == "fail"
        assert plan.budget.held_point_ids == []

    def test_session_c_held_resubmission_exceeding_ceiling_stays_held(self):
        # Session C: held re-submission that would push cumulative past 50 →
        # 402; items remain held client-side (never dropped)
        state = GraphState(value_nodes_created=45)
        payload = _payload_with(_ten_new_points())
        held_record = CommitRecordState(
            client_commit_id="cid", session_id="s1", status="held",
            write_ops_billed=0)
        plan = plan_commit(payload, state, record=held_record)
        assert plan.budget.outcome == "fail"
        assert "ceiling" in (plan.budget.reason or "")

    def test_soft_warn_at_15(self):
        # soft 15 → WARN telemetry; items still written (crossing 15 = >15)
        state = GraphState(value_nodes_created=14)
        payload = _payload_with([_point(99), _point(98)])
        plan = plan_commit(payload, state, record=None)
        assert plan.budget.outcome == "ok"
        assert plan.budget.warn is True

    def test_at_15_no_warn(self):
        # warn fires strictly ABOVE the soft band (15 == soft → no warn)
        payload = _payload_with([_point(99)])
        plan = plan_commit(payload, GraphState(value_nodes_created=14),
                           record=None)
        assert plan.budget.outcome == "ok"
        assert plan.budget.warn is False
        plan2 = plan_commit(payload, GraphState(value_nodes_created=13),
                            record=None)
        assert plan2.budget.warn is False

    def test_supersede_only_delta_exempts_budget(self):
        # R-14 bump-then-re-capture: after a brief/calibration change,
        # re-extract an old session — supersede-only delta does NOT increment
        # net-new → budget does not exhaust
        state = GraphState(
            value_nodes_created=45,
            points={"pt_0000000000000000000000000000000000000000000000000000000000000000": "old X"})
        payload = _payload_with([_point(0, content="new Y")])
        plan = plan_commit(payload, state, record=None)
        assert plan.reconcile.net_new == 0
        assert plan.budget.outcome == "ok"
        assert plan.budget.cumulative_after == 45

    def test_merge_dedup_burns_zero(self):
        state = GraphState(
            value_nodes_created=49,
            points={"pt_0000000000000000000000000000000000000000000000000000000000000000": "point 0"})
        payload = _payload_with([_point(0)])
        plan = plan_commit(payload, state, record=None)
        assert plan.reconcile.net_new == 0
        assert plan.budget.outcome == "ok"
        assert plan.budget.cumulative_after == 49

    def test_episodic_session_flag_is_not_a_budget_exemption(self):
        """The Session's is_episodic flag is the QUOTA discriminator — NOT a
        budget exemption (review fix, PR #953: the previous exemption let a
        held re-submission bypass the ceiling — Session C, DE2E-7). Value
        points from the commit endpoint are non-episodic and always count."""
        state = GraphState(is_episodic=True, value_nodes_created=45)
        payload = _payload_with(_ten_new_points())
        plan = plan_commit(payload, state, record=None)
        assert plan.budget.outcome == "fail"  # 45 + 10 = 55 > 50 ceiling
        assert "ceiling" in (plan.budget.reason or "")

    def test_held_payload_reported_point_ids(self):
        state = GraphState(value_nodes_created=20)
        payload = _payload_with(_ten_new_points())
        plan = plan_commit(payload, state, record=None)
        assert plan.budget.held_point_ids == [p.id for p in payload.points]


class TestFailedWriteRetry4704:
    """#4704 — a payload whose counters are ALREADY DECLARED on the Session
    (``:CommitRecord.value_nodes_declared``) is adjudicated against the
    declared TOTAL, not against the retry's remainder.

    Reachability, stated so the numbers below are not mistaken for arbitrary:
    a first adjudication that is WRITTEN always satisfied ``prior + net_new
    <= 25`` (the hard band HOLDS above that), so re-counting the remainder
    cannot on its own cross the 50 ceiling inside that window. What it
    corrupts is the cumulative the retry reports and — at the soft band — the
    WARN verdict: the retry warned where the clean attempt had not, because
    it added a remainder on top of a prior that already contained the whole
    payload. The PERSISTED inflation (`value_nodes_created` re-applied, so
    every LATER commit adjudicated against an inflated ``prior_created`` —
    the issue's headline) is the write-side half, pinned end-to-end in
    ``tests/test_commit_endpoint.py``.
    """

    @staticmethod
    def _nine_points() -> list[dict]:
        # ids 2..10 — distinct from any prior state ids
        return [_point(i) for i in range(2, 11)]

    def test_clean_attempt_and_retry_agree_on_the_declared_total(self):
        payload = _payload_with(self._nine_points())
        # clean attempt: prior 6 + 9 = 15 → written (<= 25 hard band), no WARN
        clean = plan_commit(payload, GraphState(value_nodes_created=6),
                            record=None)
        assert clean.reconcile.net_new == 9
        assert clean.budget.outcome == "ok"
        assert clean.budget.cumulative_after == 15
        assert clean.budget.warn is False

        # that attempt declared its counters and THEN failed partway: 3 points
        # are on the graph (they reconcile to zero to the retry) and the
        # Session already holds prior + 9.
        landed = {p.id: p.content for p in payload.points[:3]}
        retry = plan_commit(
            payload, GraphState(value_nodes_created=15, points=landed),
            record=CommitRecordState(
                client_commit_id="cid", session_id="s1", status="partial",
                value_nodes_declared=9))
        # reconcile sees the REMAINDER (6), not the payload...
        assert retry.reconcile.net_new == 6
        # ...and the adjudication must still report the clean attempt's numbers
        assert retry.budget.outcome == "ok"
        assert retry.budget.cumulative_after == 15
        assert retry.budget.warn is False

    def test_declared_retry_does_not_weaken_the_ceiling(self):
        # a genuinely over-ceiling session must still 402 on the retry: the
        # declaration is subtracted and added back, so it launders nothing
        payload = _payload_with(self._nine_points())
        retry = plan_commit(
            payload, GraphState(value_nodes_created=55),
            record=CommitRecordState(
                client_commit_id="cid", session_id="s1", status="partial",
                value_nodes_declared=9))
        assert retry.budget.outcome == "fail"
        assert "ceiling" in (retry.budget.reason or "")

    def test_declared_retry_is_not_re_held(self):
        # PL3: a re-submission is a DEFERRAL, never a re-adjudication against
        # the hard-25 band — the declared retry's cumulative (30) is in that
        # band and must still be written
        payload = _payload_with(self._nine_points())
        retry = plan_commit(
            payload, GraphState(value_nodes_created=30),
            record=CommitRecordState(
                client_commit_id="cid", session_id="s1", status="partial",
                value_nodes_declared=9))
        assert retry.budget.outcome == "ok"
        assert retry.budget.cumulative_after == 30

    def test_undeclared_held_record_keeps_the_remainder_path(self):
        # a HELD record never declared anything (the held path writes no
        # counters — §4.1), so its re-submission must count the payload it is
        # about to write, exactly as before
        payload = _payload_with(self._nine_points())
        plan = plan_commit(
            payload, GraphState(value_nodes_created=20),
            record=CommitRecordState(
                client_commit_id="cid", session_id="s1", status="held"))
        assert plan.budget.cumulative_after == 29
        assert plan.budget.outcome == "ok"


class TestL1Replay:
    def test_fully_written_is_duplicate(self):
        record = CommitRecordState(
            client_commit_id="cid", session_id="s1", status="fully_written",
            write_ops_billed=1)
        assert is_l1_replay(record)
        state = GraphState(value_nodes_created=30)
        payload = _payload_with(_ten_new_points())
        plan = plan_commit(payload, state, record=record)
        assert plan.duplicate is True
        assert plan.reconcile is None
        assert plan.budget.outcome == "ok"
        assert "duplicate" in (plan.budget.reason or "")

    def test_held_is_not_replay(self):
        record = CommitRecordState(
            client_commit_id="cid", session_id="s1", status="held")
        assert not is_l1_replay(record)

    def test_partial_is_not_replay(self):
        record = CommitRecordState(
            client_commit_id="cid", session_id="s1", status="partial")
        assert not is_l1_replay(record)
        assert not is_first_adjudication(record)

    def test_no_record_is_first_adjudication(self):
        assert is_first_adjudication(None)


# ── :CommitRecord store (embedded; concurrency = live-only) ───────────────

@pytest.fixture
def store_sdk(tmp_path, monkeypatch):
    """Embedded tenant SDK on a fresh temp DB (conftest convention)."""
    import os  # noqa: F401

    from tortoise.sdk import TortoiseSDK
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "commit.db"))
    sdk = TortoiseSDK(str(tmp_path / "commit.db"), namespace="test_952")
    yield sdk
    sdk.close()


class TestCommitRecordStore:
    def test_acquire_creates_and_returns(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        record, created = store.acquire(
            "cid-1", session_id="s1", status="held", write_ops_billed=0)
        assert created is True
        assert record.client_commit_id == "cid-1"
        assert record.session_id == "s1"
        assert record.status == "held"
        assert record.write_ops_billed == 0
        assert record.written_at is not None

    def test_acquire_existing_returns_winner(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        store.acquire("cid-2", session_id="s1", status="held",
                      write_ops_billed=0)
        # concurrent identical commit → loser sees the winner's record
        record, created = store.acquire(
            "cid-2", session_id="s1", status="held", write_ops_billed=0)
        assert created is False
        assert record.status == "held"
        assert store.get("cid-2").status == "held"

    def test_get_missing_returns_none(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        assert store.get("nope") is None

    def test_update_transition_held_to_fully_written(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        store.acquire("cid-3", session_id="s1", status="held",
                      write_ops_billed=0)
        updated = store.update("cid-3", status="fully_written")
        assert updated.status == "fully_written"
        assert store.get("cid-3").status == "fully_written"

    def test_update_missing_returns_none(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        assert store.update("nope", status="fully_written") is None

    def test_value_nodes_declared_roundtrips(self, store_sdk):
        """#4704: the declaration is the retry's exactly-once key, so the
        store must surface it — NULL until the write phase stamps it (the
        stamp lands with the counters, in the writer's own statement)."""
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        record, created = store.acquire("cid-5", session_id="s1",
                                        status="partial")
        assert created is True
        assert record.value_nodes_declared is None
        assert store.get("cid-5").value_nodes_declared is None
        store_sdk._get_proj().g.query(
            "MATCH (r:CommitRecord {client_commit_id:'cid-5'}) "
            "SET r.value_nodes_declared = 7")
        assert store.get("cid-5").value_nodes_declared == 7
        assert store.update(
            "cid-5", status="fully_written").value_nodes_declared == 7

    def test_invalid_status_fails_fast(self, store_sdk):
        from tortoise.commit_idempotency import CommitRecordStore
        store = CommitRecordStore(store_sdk)
        with pytest.raises(ValueError):
            store.acquire("cid-4", session_id="s1", status="bogus")
        with pytest.raises(ValueError):
            store.update("cid-4", status="bogus")


class TestConcurrency:
    """DE2E-7 negative case (a): concurrent identical commits — the loser of
    the :CommitRecord MERGE sees duplicate:true. LIVE FalkorDB only
    (skip-guarded on embedded — redislite is not multi-connection-safe)."""

    def test_concurrent_identical_acquire_single_winner(self, tmp_path):
        from _live_utils import _skip_unless_live_uri
        _skip_unless_live_uri()

        import os  # noqa: F401
        from concurrent.futures import ThreadPoolExecutor

        from tortoise.commit_idempotency import CommitRecordStore
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK(namespace="test_commit_schema")
        try:
            store = CommitRecordStore(sdk)
            cid = "concurrent-cid"

            def hammer(_):
                record, created = store.acquire(  # noqa: RUF059
                    cid, session_id="s1", status="fully_written",
                    write_ops_billed=1)
                return created

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(hammer, range(16)))
            assert results.count(True) == 1, (
                f"exactly one MERGE winner expected, got {results.count(True)}"
            )
            assert results.count(False) == 15
            assert store.get(cid).status == "fully_written"
        finally:
            sdk.close()


# ── #1013: events[] — episodic records as Event nodes ──────────────────────

class TestEventsPayload:
    def test_events_accepted_with_valid_kind(self):
        raw = _raw_payload(0)
        raw["events"] = [{
            "id": "ev_" + "a" * 62, "eventKind": "occurrence",
            "content": "the run hung", "confidence": 0.9,
            "about_entities": [], "source_ref": "session.md",
        }]
        res, payload = _check(raw)  # noqa: RUF059
        assert res.ok, res.errors

    def test_events_bad_kind_rejected(self):
        raw = _raw_payload(0)
        raw["events"] = [{
            "id": "ev_" + "b" * 62, "eventKind": "banana",
            "content": "x", "source_ref": "session.md"}]
        res, _ = _check(raw)
        assert not res.ok
        assert any("events[0].eventKind" in k for k in res.errors)

    def test_events_dangling_entity_rejected(self):
        raw = _raw_payload(0)
        raw["events"] = [{
            "id": "ev_" + "c" * 62, "eventKind": "decision",
            "content": "decided X", "about_entities": ["Ghost"],
            "source_ref": "session.md"}]
        res, _ = _check(raw)
        assert not res.ok
        assert any("events[0].about_entities" in k for k in res.errors)

    def test_events_missing_source_ref_rejected(self):
        raw = _raw_payload(0)
        raw["events"] = [{
            "id": "ev_" + "d" * 62, "eventKind": "occurrence",
            "content": "x"}]
        res, _ = _check(raw)
        assert not res.ok
        assert any("events[0].source_ref" in k for k in res.errors)

    def test_events_need_ev_prefix_id(self):
        raw = _raw_payload(0)
        raw["events"] = [{
            "id": "pt_" + "e" * 62, "eventKind": "occurrence",
            "content": "x", "source_ref": "session.md"}]
        res, _ = _check(raw)
        assert not res.ok


# ── A1b (#1272): events are valid operator endpoints ────────────────────────

EV64 = "ev_" + "a" * 62
PT0 = "pt_0000000000000000000000000000000000000000000000000000000000000000"
PT1 = "pt_0000000000000000000000000000000000000000000000000000000000000001"


class TestEventOperatorEndpoints:
    """Owner ruling (2026-08-14): events MAY connect to points. Layer-1
    accepts op.src/op.dst in emitted_point_ids ∪ emitted_event_ids."""

    def _payload(self, operators, n_points=1):
        raw = _raw_payload(n_points, operators=operators)
        raw["events"] = [{
            "id": EV64, "eventKind": "decision",
            "content": "decided X", "about_entities": [],
            "source_ref": "session.md"}]
        return raw

    def test_point_to_event_impl_ok(self):
        # An argument point supporting a decision event (construct path).
        res, _ = _check(self._payload([
            {"src": PT0, "dst": EV64, "op_type": "IMPL"}]))
        assert res.ok, res.errors

    def test_event_to_point_nand_ok(self):
        # An event opposing a claim (ontology canonical example).
        res, _ = _check(self._payload([
            {"src": EV64, "dst": PT0, "op_type": "NAND",
             "direction": "unidirectional"}]))
        assert res.ok, res.errors

    def test_mitigates_targets_event_endpoint_edge(self):
        # MITIGATES targets an IMPL edge whose dst is an event (T1+T3 shape).
        # ⛔ ONE `op_type` on this operator, the MITIGATES one (#12265): this dict
        # carried a FIRST `"op_type": "IMPL"` that last-wins semantics silently
        # dropped — the survivor is the `MITIGATES` written after it — so the fixture
        # READ as if it authored an op_type that never reached the validator. Same
        # class as `#9314`'s declaration-dict pins.
        raw = self._payload([
            {"src": PT0, "dst": EV64, "op_type": "IMPL"},
            {"src": PT1, "dst": EV64,
             "target": {"src": PT0, "dst": EV64, "op_type": "IMPL"},
             "op_type": "MITIGATES", "strength": 0.3}],
            n_points=2)
        res, _ = _check(raw)
        assert res.ok, res.errors

    def test_dangling_event_endpoint_rejected(self):
        # An operator referencing a non-emitted event id must fail.
        raw = _raw_payload(1, operators=[
            {"src": PT0, "dst": "ev_" + "f" * 62, "op_type": "IMPL"}])
        raw["events"] = [{"id": EV64, "eventKind": "decision",
                           "content": "x", "source_ref": "session.md"}]
        res, _ = _check(raw)
        assert not res.ok
        assert "operators[0].dst" in res.errors


# ── E3 (issue #1535): additive Point fields + source_role rejection ────────

class TestE3PointFields:
    """E3: Point gains search_keys (<=4 x 1-60, deduped) and source_turn_id
    (int|None) under extra="forbid"; `source_role` must stay REJECTED (the
    2026-08-20 review-gate fix — speaker is derived, never written); the
    additive canonical pattern keeps legacy commit ids byte-identical."""

    def test_e3_fields_validate(self):
        result, _ = _check(_raw_payload(points=[
            _point(0, quote="my 5K best is 27:12",
                   search_keys=["personal best", "27:12"],
                   source_turn_id=0)]))
        assert result.ok, result.errors

    def test_search_keys_entry_over_60_rejected(self):
        # the Layer-1 gate REJECTS an over-long entry (no silent trim — the
        # extractor sanitizes; the schema enforces bounds)
        result, _ = _check(_raw_payload(points=[_point(0, search_keys=["x" * 61])]))
        assert not result.ok
        assert "points[0].search_keys" in str(result.errors)

    def test_search_keys_max_four(self):
        result, _ = _check(_raw_payload(
            points=[_point(0, search_keys=["a", "b", "c", "d", "e"])]))
        assert not result.ok
        assert "points[0].search_keys" in str(result.errors)

    def test_source_role_extra_field_422(self):
        # review-gate fix: source_role must stay rejected — speaker is derived
        result, _ = _check(_raw_payload(points=[_point(0, source_role="user")]))
        assert not result.ok
        assert "source_role" in str(result.errors)

    def test_speaker_extra_field_422(self):
        # review-gate fix, graph mirror: speaker must NEVER be written on an
        # extracted point (derived at read time) — extra="forbid" rejects it
        result, _ = _check(_raw_payload(points=[_point(0, speaker="user")]))
        assert not result.ok
        assert "speaker" in str(result.errors)

    def test_source_turn_id_non_negative(self):
        # the turn index is 0-based — a negative value must not reach the
        # graph (the eval ingest guards 0..1000; the Layer-1 gate is the
        # fail-closed boundary for the hosted commit path). The upper bound
        # is the extractor's concern (ge=0 is the schema's boundary).
        result, _ = _check(_raw_payload(points=[_point(0, source_turn_id=-1)]))
        assert not result.ok
        assert "points[0].source_turn_id" in str(result.errors)
        result_ok, _ = _check(_raw_payload(points=[_point(0, source_turn_id=0)]))
        assert result_ok.ok, result_ok.errors

    def test_e3_fields_do_not_change_legacy_commit_id(self):
        # #1350 additive pattern: absent keys keep the legacy id byte-identical;
        # present keys fold in and change it (that's the intended parity boundary)
        legacy = _finalize(_raw_payload(points=[_point(0)]))
        with_keys = _finalize(_raw_payload(
            points=[_point(0, search_keys=["k1"], source_turn_id=0)]))
        assert with_keys["client_commit_id"] != legacy["client_commit_id"]
        # the additive guard itself: a legacy-shaped point's canonical must NOT
        # contain the E3 keys at all (a removed guard → keys leak in → id drift)
        canon = canonical_payload("s1", [_point(0)], [], [], "s", "a")
        assert '"search_keys"' not in canon
        assert '"source_turn_id"' not in canon
        # the EXTRACTOR's real output shape: execute_embed always emits
        # explicit search_keys=[] and source_turn_id=None — those explicit
        # empties must fold in as ABSENT (same id as the truly-absent shape),
        # or every pre-E3 extractor commit would 400 with commit_id_mismatch
        ext = _finalize(_raw_payload(points=[_point(0, search_keys=[],
                                                    source_turn_id=None)]))
        assert ext["client_commit_id"] == legacy["client_commit_id"]
        ext_canon = canonical_payload(
            "s1", [_point(0, search_keys=[], source_turn_id=None)], [], [],
            "s", "a")
        assert '"search_keys"' not in ext_canon
        assert '"source_turn_id"' not in ext_canon

    def test_search_keys_order_insensitive_commit_id(self):
        # _point_canonical sorts search_keys — the commit id must not depend
        # on the model's array order (same keys, permuted → same id)
        a = _finalize(_raw_payload(points=[_point(
            0, search_keys=["27:12", "personal best"], source_turn_id=0)]))
        b = _finalize(_raw_payload(points=[_point(
            0, search_keys=["personal best", "27:12"], source_turn_id=0)]))
        assert a["client_commit_id"] == b["client_commit_id"]

    def test_search_keys_boundaries_validate(self):
        # exactly 4 entries and exactly 60 chars are VALID (only >4 / >60 fail)
        result, _ = _check(_raw_payload(points=[_point(
            0, search_keys=["a", "b", "c", "d"])]))
        assert result.ok, result.errors
        result2, _ = _check(_raw_payload(points=[_point(0, search_keys=["x" * 60])]))
        assert result2.ok, result2.errors

    def test_layer1_accepts_tier_marker(self):
        """E2 (D6): the Tier-A marker is a registered Point field under
        extra="forbid" — a Tier-A payload validates and round-trips (the
        classification hint survives the Layer-1 gate)."""
        raw = _finalize(_raw_payload(points=[_point(0, tier="A")]))
        result, payload = validate_payload_dict(raw)
        assert result.ok, result.errors
        assert payload.points[0].tier == "A"

    def test_tier_not_in_canonical(self):
        """E2 (D6): tier is a classification hint, NOT part of the content-
        addressed canonical — a payload with a tier marker keeps the SAME
        client_commit_id as the identical payload without it (idempotency
        and parity unaffected; absence = Tier-B default)."""
        legacy = _finalize(_raw_payload(points=[_point(0)]))
        with_tier = _finalize(_raw_payload(points=[_point(0, tier="A")]))
        assert with_tier["client_commit_id"] == legacy["client_commit_id"]
        canon = canonical_payload("s1", [_point(0, tier="A")], [], [], "s", "a")
        assert '"tier"' not in canon
