"""The capture DOOR is a PRODUCT behaviour — the half kept from the deleted #7949 pin suite.

`tests/test_7949_c2_door.py` and `tests/test_7949_capstone_verdict_check.py` were
deleted in #15731 under the owner's #14948 ruling (*"measuring the artifact is not
measuring the product — delete the pin, keep the measurement"*). Most of both files
were documentation-hash / exact-source-line / AST-shape / env-ledger pins, but three
of their assertions graded the product itself, and those are RESTORED here with every
artifact pin left behind:

1. **the lane selector's behaviour** — `v2` is the default and `m2` is the exact-match
   opt-in. This is what decides whether a capture runs the fleet's pipeline or the
   other one; a regression here rewrites every capture's graph without a test failing.
2. **the negative control, IN KIND not in size** — the same session through both lanes
   must build structurally DIFFERENT graphs (the door mints `:Object`s, the `m2` lane
   mints none). A control that shows no difference is evidence the CONTROL is wrong:
   it means the lane was bypassed or the mock seam went lane-blind.
3. **the witness bound** — the receipt's `stats["step_witness"]` forwards the VET
   pass's COUNTS and never its per-candidate `decisions` rows, which carry the
   candidates' own text. The receipt is serialized on the hosted lane, so this is a
   data-exposure invariant, not a formatting one (#10214).

⛔ Deliberately absent: the exact censuses (`Point=27` / `Point=149`), the registration
reads that bound those numbers to `docs/evidence/7949-capstone/`, and `path:line`
citations of `hosted_api`/`sdk`. Those measured the ARTIFACT — the archival numbers stay
in `docs/evidence/7949-capstone/` as evidence, and nothing here re-pins them.

The lever scrub is KEPT, and it is not an artifact pin: an inherited lever moves the
population the negative control measures and reds it with a message asserting "the door's
census moved" — a false red pointing at the wrong thing (#10983 review, round 12). See
`_SCRUBBED_LEVERS`.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_LANE_ENV = "TORTOISE_SESSION_EXTRACTOR"

#: Every environment lever that can move the population the two-lane control measures.
#:
#: The deleted `tests/test_7949_c2_door.py` DERIVED this set from the probe's own
#: `DOOR_KEYS` and `SEAM_LEDGER` (union, deduped), so a lever added to the probe could not
#: fall outside the control's isolation. The probe is archived for the NUMBERS, not for the
#: levers — the tables are still in it — but a control this file owns should not import an
#: archived probe to find out what to scrub, so the union is written out. If a lever is
#: added there, add it here: an inherited `=1`/`=0` moves the census this control compares
#: and reds it with a message about the door.
_SCRUBBED_LEVERS = (
    # the probe's `DOOR_PINNED_OFF` — pinned to UNSET, which is the shipped default
    "TORTOISE_SESSION_EXTRACTOR",
    "TORTOISE_EXTRACTOR",
    "TORTOISE_LABEL_ORDER",
    "TORTOISE_LABEL_ORDER_SEED",
    "TORTOISE_SESSION_LLM_MOCK",
    "TORTOISE_EXTRACTOR_PROMPT",
    "TORTOISE_EXTRACT_MODEL",
    "TORTOISE_EXTRACTOR_MAX_TOKENS",
    "TORTOISE_EXTRACTOR_ESCALATION_TOKENS",
    "TORTOISE_REFERENTIALITY",
    "TORTOISE_CONTEXT_ENRICH",
    "TORTOISE_CHANGE_FEED",
    "TORTOISE_SUBJECT_TAU_HI",
    "TORTOISE_SUBJECT_TAU_LO",
    "TORTOISE_RENARRATE_KEEP_RATE",
    "TORTOISE_S3_DISPATCH_JEV",
    "TORTOISE_PARTIAL_GAP_FILL",
    "TORTOISE_S4_EMBED_JSON",
    "TORTOISE_S3_DISPATCH_ESCALATE",
    # …its `DOOR_PINNED_ON` — default-ON keys, where UNSET restores the shipped default
    "TORTOISE_S4_DELTA",
    "TORTOISE_JSON_MODE",
    "TORTOISE_IDENTIFIER_TOKENS",
    "TORTOISE_UNDERSCORE_TERMS",
    "TORTOISE_STATE_VALUE_VERBATIM",
    # …and the `SEAM_LEDGER` flags a behaviour seam reads on the write path (the rest are
    # already in the two lists above)
    "TORTOISE_VET",
    "TORTOISE_CLASSIFY_LATER",
    "TORTOISE_S2_DECISION_SEAM",
    "TORTOISE_VALUE_GATE",
)


def _scrub_levers(monkeypatch) -> None:
    """Isolate this control from the operator's shell (pytest's own guidance).

    `os.environ` is process-global state, so its isolation belongs to the test: the two
    lanes are compared on the population they BUILD, and a lever inherited from the shell
    moves that population under a message that would blame the door or the lane selector.
    `monkeypatch` restores every key at teardown.
    """
    for key in _SCRUBBED_LEVERS:
        monkeypatch.delenv(key, raising=False)


_LABELS = ("Object", "Point", "Event", "Session", "Operator")


def _census(sdk) -> dict[str, object]:
    """This capture's population, read off the graph the SDK just built."""
    g = sdk._get_proj().g
    counts = {}
    for label in _LABELS:
        res = g.query(f"MATCH (n:{label}) RETURN count(n)").result_set
        counts[label] = res[0][0] if res else 0
    names = sorted(row[0] for row in (g.query("MATCH (n:Object) RETURN n.name").result_set or []))
    return {"counts": counts, "objects": names}


def _extractor_result() -> dict:
    """`extract_session_v2`'s return shape, with the leak the witness must not forward.

    Mirrors the real VET surface `_run_vet_pass` produces: its counts under `stats`
    plus a `decisions` block that carries one row PER CANDIDATE with that candidate's
    own text. The text is present here on purpose, so a witness that forwards the
    surface reds instead of passing on a thin fixture.
    """
    return {
        "stats": {"edus": 12, "chunks": 1,
                  "llm": {"by_stage": {"s1": {"calls": 1}, "s2": {"calls": 1}}},
                  "s4_merge": {"s2_items": 15, "kept_from_s2": 15,
                               "merged_items": 15, "s4_items": 2,
                               "corrected_by_s4": 0,
                               "verbatim_reemissions": 0, "added_by_s4": 0}},
        "story_arc": "A narrative.",
        "embed_list": {"entities": [1], "events": [1], "points": [1], "operators": [1]},
        "vet": {"enabled": True,
                "s2": {"stats": {"candidates": 3, "discarded": 0,
                                 "by_outcome": {"KEEP": 3}, "arbiter": "none"},
                       "batch": {"size": 3},
                       "decisions": {"pt_0": {"section": "points", "index": 0,
                                              "text": "Ana Ruiz owns the rollout "
                                                      "of the Postgres record",
                                              "outcome": "KEEP", "rule_id": None,
                                              "reason": None}}},
                "union": {}},
        "classify_later": {"enabled": True, "s2": {"assigned": 3}, "union": {}},
        "search": {"mode": "docker", "degraded": False, "reason": None,
                   "queries_run": 15, "entities": [{"id": "o_1"}],
                   "points": [], "events": []},
        "payload": {"points": []},
    }


def test_the_capture_lane_defaults_to_v2_and_m2_is_the_opt_in(monkeypatch):
    """The door every capture takes: `v2` unless the env var is EXACTLY `m2`."""
    from tortoise.hosted_api import _capture_lane

    monkeypatch.delenv(_LANE_ENV, raising=False)
    assert _capture_lane() == "v2", (
        "an unset lane now selects something other than the fleet's default door — "
        "every capture would silently run a pipeline the fleet does not build")
    for value, expected in (("m2", "m2"), ("M2", "v2"), ("m2 ", "v2"), ("v1", "v2")):
        monkeypatch.setenv(_LANE_ENV, value)
        assert _capture_lane() == expected, (
            f"{_LANE_ENV}={value!r} selects {_capture_lane()!r}, not {expected!r} — the "
            "selector is an EXACT-match opt-in, and a loose comparison would route a "
            "mis-set variable to the m2 lane")


def test_the_two_lanes_build_structurally_different_graphs(monkeypatch):
    """The negative control, kept IN KIND: the door mints `:Object`s, `m2` mints none.

    ⛔ The exact published censuses are NOT asserted here (#15731 deleted the pin that
    bound them to the registration). What is asserted is the property the measurement
    existed for: the two lanes are not the same pipeline, so a number taken on one is
    not a number about the other.
    """
    from tests.eval.write_path.corpus import load_fixture, session_ids
    from tortoise.sdk import TortoiseSDK

    sid = session_ids()[0]
    conversation = load_fixture(sid)["conversation"]
    assert conversation, f"fixture {sid} carries no conversation"

    _scrub_levers(monkeypatch)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    measured: dict[str, dict] = {}
    for lane in ("v2", "m2"):
        monkeypatch.delenv(_LANE_ENV, raising=False)
        if lane == "m2":
            monkeypatch.setenv(_LANE_ENV, "m2")
        sdk = TortoiseSDK(os.path.join(tempfile.mkdtemp(), "door.db"))
        try:
            receipt = sdk._capture_session(conversation, session_id=sid)
            assert receipt.get("ok") is True, receipt.get("errors")
            measured[lane] = _census(sdk)
        finally:
            sdk.close()

    door, other = measured["v2"], measured["m2"]
    assert door["counts"]["Point"] > 0 and other["counts"]["Point"] > 0, (
        "a lane wrote no points at all, so this control compares two empty graphs and "
        f"proves nothing: v2={door['counts']} m2={other['counts']}")
    assert door["counts"]["Object"] >= 1, (
        f"the default lane wrote no :Object at all: {door['counts']}")
    assert other["counts"]["Object"] == 0, (
        f"the `m2` lane now mints :Object records: {other['counts']} — the lanes were "
        "believed to differ IN KIND on this session (m2 builds none); if that moved, "
        "the lane selector or the lane's own extractor changed behaviour")
    assert door["objects"], (
        "the door minted no named :Object, so the two arms cannot be told apart by content")
    assert door["counts"] != other["counts"], (
        "THE NEGATIVE CONTROL SHOWS NO DIFFERENCE — the two lanes produced the same "
        "graph, so either the lane selector has been bypassed or the mock seam has gone "
        f"lane-blind:\n  v2 (the door): {door}\n  m2 (the other): {other}")
    assert door["objects"] != other["objects"], (
        f"the two lanes minted the same :Object names: {door['objects']}")


def test_the_step_witness_forwards_counts_and_never_candidate_text():
    """The witness helper carries COUNTS, never a per-candidate `decisions` row.

    ⛔ **Scope of this arm, stated because its predecessor measured more than this one can:**
    it calls the helper (`tortoise.sdk._capture_step_witness`) on a hand-built extractor result
    and never constructs a receipt or a capture, so it pins the HELPER's shape only. The arm that
    pinned the PRODUCTION assembly — that `_extract_session_v2` actually puts this helper's output
    on the receipt (`test_the_production_capture_path_puts_the_witness_on_the_receipt`) — was
    deleted with the `#7949`/`#9075` suite by `#15731`. The wiring is still covered, but
    INCIDENTALLY rather than by a named assertion: `tests/test_15428_capture_consolidation_diagnostic.py`
    reads `receipt["stats"]["step_witness"]["consolidation"]` off a real capture, so reverting the
    meta fold to `"stats": out.get("stats")` reds there (as a `KeyError`). What is NOT covered any
    more is the deleted arm's own positive assertions on a real receipt.

    `_run_vet_pass` returns `{"stats", "batch", "decisions"}`, and `decisions` holds one
    row per candidate with that candidate's own text. The receipt is the object
    `capture_session` returns and the hosted response body, so forwarding the surface
    would grow the witness with candidate count x text length — the content `payload`
    and `embed_list` were kept off it to avoid.
    """
    from tortoise.sdk import _capture_step_witness

    out = _extractor_result()
    assert out["vet"]["s2"]["decisions"], "the fixture must carry the leak"
    witness = _capture_step_witness(out, committed=15)
    assert witness["vet"]["enabled"] is True, witness["vet"]
    assert witness["vet"]["s2"]["candidates"] == 3, (
        f"the witness lost the VET pass's own counts: {witness['vet']}")
    assert "decisions" not in witness["vet"]["s2"], (
        f"the witness forwarded the per-candidate surface instead of its counts: {witness['vet']}")
    rendered = json.dumps(witness)
    assert "Ana Ruiz owns the rollout" not in rendered, (
        "the witness carried extracted candidate text — a per-candidate surface was "
        f"forwarded: {witness['vet']}")
    assert '"payload"' not in rendered, (
        "the witness forwarded the Layer-1 payload")
