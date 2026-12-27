"""#2683 (Slice A, epic #2080) — evidence-package assembly hermetic tests.

HERMETIC tests (no graph, no model, no IO): the product pure function
``tortoise/retrieval.py::package_evidence_pool`` collapses a distilled
point's OWN source raw chunks/turns into ONE package entry (point + ≤ one
verbatim ref), dedups cross-item near-dupe statements restating the same
fact to one slot, and orders the surviving packages by D3 hit-type tier
(statement Points, then turn Points, then raw chunks) with the #1763/#1945
value mark and then relevance order preserved WITHIN a tier. The arm's
EVAL-LANE WIRING (does ``retrieve_for_question`` actually hand the package to
``assemble_context``, and is the OFF path untouched?) is pinned by the docker
suite ``tests/test_evidence_assembly_wiring_2683.py`` — NOT, as an earlier
revision of this docstring claimed, by ``test_retrieval.py`` /
``test_eval_*`` / ``test_ask_retrieval_levers.py``, none of which reference the
arm at all (measured: deleting the eval seam's rebind left this file's 30 tests
and the #8043 guard's 22 fully green). The ask-lane knob default is pinned
here (``test_ask_lane_knob_failsafe_off_by_default``); this file runs the
IDENTICAL pure logic offline (the single-source-of-truth split that evidence.py
establishes for the M6 marks).

Design contract under test (docs/scoping/2026-09-09-evidence-assembly-wave.md
§5 Slice A):

  * (a) one-fact-one-slot — a point + its source chunks/turns (content
        containing the anchored quote, same session, or the recorded
        ``source_turn_id``) collapse to ≤ 1 + max_verbatim entries,
  * (b) cross-item near-dupe dedup — two statements restating the SAME
        fact (exact / ≥0.9 near-verbatim content, or same source turn +
        overlapping quotes) dedupe to one slot BEFORE the window fill,
  * (c) ordering — D3 hit-type tiers: statement Points first, then verbatim
        source turn Points, then raw chunks; the #1763/#1945 value mark (and
        relevance / pool order) is preserved WITHIN a tier,
  * (d) OFF parity — the eval retrieval seam adds the arm as a tri-state
        kwarg defaulting to None (env-gated fail-safe OFF) and the ask
        lane defaults the knob OFF; the OFF path never invokes packaging
        (byte-identical),
  * (e) no-dupe no-regression — on a duplicate-free pool with no value
        marks the ON path preserves pool order WITHIN each hit-type tier
        (statement < turn < chunk), and returns the input BYTE-IDENTICAL
        (same ids, same order) when the pool is ALREADY tier-ordered. It
        does NOT preserve GLOBAL pool order: a source hit ranked above a
        statement is regrouped below it by design (D3, #9092) — pinned by
        ``test_unmarked_mixed_type_pool_regroups_by_hit_type``. So the
        no-regression claim is tier-scoped, not "any duplicate-free pool
        comes back untouched",
  * value safety — a same-frame DIFFERENT-VALUE claim ("cost 300" vs
        "cost 400") never collapses (the aggregation numerator Slice B
        protects),
  * the package is a SUBSET of the pool (no synthesis) and the pool
        recall surface is unchanged by construction (the caller measures
        recall over the pool; packaging only shapes the reader window).
"""
from __future__ import annotations

import inspect

import pytest

from tortoise.retrieval import (
    DEFAULT_PACKAGE_MAX_VERBATIM,
    DEFAULT_PACKAGE_SAME_TURN_OVERLAP,
    DEFAULT_PACKAGE_VERBATIM_OVERLAP,
    _pkg_norm,
    _pkg_tokens,
    ask_env_bool,
    package_evidence_pool,
)

# ── fixture helpers (the annotated pool hit shapes the eval/ask feed) ─────


def _point(pid: str, content: str, *, session: str = "s0",
           quote: str = "", source_turn: str | None = None,
           date: str = "2025-06-10", kind: str = "statement",
           span: tuple[int, int] | None = None) -> dict:
    """A distilled/statement point (the eval's EXTRACTION_POINT_KIND)."""
    h = {
        "id": pid, "content": content, "point_kind": kind,
        "session_id": session, "session_date": date, "quote": quote,
        "source_turn_id": source_turn or "", "has_answer": False,
    }
    if span is not None:
        h["span_start"], h["span_end"] = span
    return h


def _chunk(cid: str, lines: list[str], *, session: str = "s0") -> dict:
    """A raw transcript chunk (pointKind session-transcript) — its content
    holds the windowed verbatim turns as ``Role: …`` lines."""
    return {
        "id": cid, "point_kind": "session-transcript",
        "content": "\n".join(lines), "session_id": session,
        "session_date": "2025-06-10",
    }


def _turn(tid: str, role: str, text: str, *, session: str = "s0") -> dict:
    """A source turn point (kind event, ``[role] text`` content — the shape
    the deterministic leg writes turns as)."""
    return {
        "id": tid, "point_kind": "event", "content": f"[{role}] {text}",
        "session_id": session, "session_date": "2025-06-10",
    }


def _marks_for(*, source=(), verbatim=(), raw_chunk=(), answer_string=()):
    """A mark provider keyed on hit ids (the product's injectable mark
    contract: source_session / verbatim / raw_chunk / answer_string)."""
    def _fn(h: dict) -> dict[str, bool]:
        i = h["id"]
        return {
            "source_session": i in source,
            "verbatim": i in verbatim,
            "raw_chunk": i in raw_chunk,
            "answer_string": i in answer_string,
        }
    return _fn


# ── (a) one-fact-one-slot: point + own source chunks/turns collapse ───────

def test_point_collapses_its_own_source_chunks_and_turns_to_one_slot():
    """A distilled point + its own raw chunks (content containing the quote)
    + its source turns (id == source_turn_id / content containing the quote)
    collapse into ONE package — the point + at most ONE verbatim source ref
    (2 window entries for 6 pool items)."""
    quote = "I bought the tea set from cousin Rachel for 300 dollars"
    pool = [
        _point("pt:1",
               "I bought the tea set from cousin Rachel for 300 dollars on "
               "the trip to the market",
               quote=quote, source_turn="lme:0:t5"),
        # two raw chunks whose windowed transcript CONTAINS the quote
        _chunk("lme:0:c2", ["User: So I bought the tea set from cousin "
                            "Rachel for 300 dollars yesterday",
                            "Assistant: That sounds like a good deal."]),
        _chunk("lme:0:c3", ["User: I bought the tea set from cousin Rachel "
                            "for 300 dollars, yeah",
                            "Assistant: Nice."]),
        # the recorded source turn (id == source_turn_id)
        _turn("lme:0:t5", "user", quote),
        # another turn containing the quote (same session)
        _turn("lme:0:t6", "user", "Yes, I bought the tea set from cousin "
                                  "Rachel for 300 dollars."),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:c2"]
    assert stats["pool_items"] == 5
    assert stats["package_items"] == 2
    assert stats["packages"] == 1
    assert stats["collapsed_duplicates"] == 3   # c3 + t5 + t6 dropped
    assert stats["verbatim_refs_kept"] == 1     # c2 kept as the one ref
    # each package renders only its own pool hits — no synthesized content
    for h in packaged:
        assert h["content"]


def test_point_with_no_quote_never_collapses_sources():
    """A point WITHOUT a verbatim quote has no provenance to collapse onto
    (no anchored text to contain) — its same-session chunks stay standalone
    (own-source collapse is quote-gated, deterministic)."""
    pool = [
        _point("pt:1", "cousin Rachel sold me a tea set", quote=""),
        _chunk("lme:0:c2", ["User: cousin Rachel sold me a tea set"]),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert len(packaged) == 2
    assert stats["packages"] == 2
    assert stats["collapsed_duplicates"] == 0


def test_own_source_collapse_is_session_scoped():
    """A chunk from a DIFFERENT session is never a point's own source — the
    quote-containment leg requires the same session bucket (two sessions can
    restate the same fact; each keeps its own verbatim evidence)."""
    quote = "the trip to the lake cost 200 dollars"
    pool = [
        _point("pt:1", "I paid for the trip to the lake, 200 dollars total",
               quote=quote, source_turn="lme:0:t3", session="sA"),
        # same quote text, but in session B (a distinct memory)
        _chunk("lme:1:c1", ["User: the trip to the lake cost 200 dollars"],
               session="sB"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert len(packaged) == 2
    assert stats["packages"] == 2
    assert stats["collapsed_duplicates"] == 0


def _camel_only(h: dict, sid: str) -> dict:
    """The shape the point fetch actually populates: ONLY the camel
    ``sessionId``, no snake ``session_id`` (#4155). ``session_date`` is left
    in place deliberately, so the camel branch is reached BEFORE the date
    fallback and therefore decides the bucket."""
    h.pop("session_id", None)
    h["sessionId"] = sid
    return h


def test_camel_only_session_id_still_collapses_the_points_own_source():
    """#4155 — the camel ``sessionId`` identifies the session for the packaging
    collapse too, not only for pool dedup.

    Value that makes it fail: a key that does not group the point with its own
    session's chunks at all — one bucket per hit, which is what the
    ``_pkg_session`` mutation does. The fixture reaches it: both hits carry
    ONLY ``sessionId`` (the shape the point fetch produces) plus a matching
    quote, which is what makes collapse possible in the first place.

    ⚠️ Removing the camel branch does NOT red this test, and that is why the
    sibling below exists. ``_camel_only`` pops only ``session_id`` and leaves
    ``session_date`` in place, so without the branch both hits fall through to
    that SHARED date and still collapse. The camel spelling's absence is caught
    by the sibling; what this test catches is a grouping that broke outright.
    """
    quote = "I bought the tea set from cousin Rachel for 300 dollars"
    pool = [
        _camel_only(_point("pt:1", "I bought the tea set from cousin "
                           "Rachel for 300 dollars", quote=quote), "sess-own"),
        _camel_only(_chunk("lme:0:c2", [f"User: {quote}"]), "sess-own"),
        # a SECOND own-session chunk: without it there is nothing to drop and
        # ``collapsed_duplicates`` is 0 whatever the bucket key did, so the
        # count below would not discriminate anything.
        _camel_only(_chunk("lme:0:c3", [f"User: {quote}, yeah"]), "sess-own"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:c2"]
    assert stats["pool_items"] == 3
    assert stats["packages"] == 1
    assert stats["collapsed_duplicates"] == 1


def test_different_camel_only_session_ids_do_not_collapse():
    """#4155 — a chunk from a DIFFERENT camel-identified session must not be
    absorbed as the point's own source.

    Value that makes it fail: the camel branch. Both hits carry only
    ``sessionId``; dropping the camel lookup leaves both keying on the SAME
    ``session_date`` (``_camel_only`` pops only ``session_id`` and leaves the
    date in place, so the date fallback is the drift vector), so the foreign
    session's chunk is judged the point's own source and dropped — the
    over-collapse this change exists to prevent. The fixture reaches it: the
    chunk repeats the point's quote verbatim, which is what makes absorption
    possible at all.
    """
    quote = "the trip to the lake cost 200 dollars"
    pool = [
        _camel_only(_point("pt:1", "I paid for the trip to the lake, "
                           "200 dollars total", quote=quote,
                           source_turn="lme:0:t3"), "sess-A"),
        _camel_only(_chunk("lme:1:c1", [f"User: {quote}"]), "sess-B"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "lme:1:c1"], (
        "a foreign camel-identified session's chunk was absorbed into the "
        f"point: {[h['id'] for h in packaged]}"
    )
    assert stats["packages"] == 2
    assert stats["collapsed_duplicates"] == 0


# ── (b) cross-item near-dupe dedup (before the window fill) ───────────────

def test_two_points_restating_same_fact_collapse_to_one_slot():
    """Two distilled points restating the SAME fact (one an exact restatement,
    one a near-verbatim padded restatement) dedupe to ONE slot — the earlier
    (higher-relevance) anchor survives."""
    pool = [
        _point("pt:1",
               "cousin Rachel sold us the tea set for 300 dollars"),
        _point("pt:2",
               "cousin Rachel sold us the tea set for 300 dollars, and it "
               "was a bargain"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1"]
    assert stats["collapsed_duplicates"] == 1


def test_same_source_turn_overlapping_quotes_collapse():
    """Two extractions of ONE utterance — the same source turn + overlapping
    verbatim quotes — are duplicate extractions and collapse (the same quote
    span means the same fact, even when the surrounding content differs)."""
    pool = [
        _point("pt:1",
               "the tea set ended up costing three hundred dollars",
               quote="cost 300 dollars", source_turn="lme:0:t5"),
        _point("pt:2",
               "cousin Rachel said the tea set would be around three hundred",
               quote="the tea set cost 300 dollars", source_turn="lme:0:t5"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1"]
    assert stats["collapsed_duplicates"] == 1


def test_same_frame_different_value_claims_never_collapse():
    """Value safety: two same-frame DIFFERENT-VALUE claims ("cost 300" vs
    "cost 400" — the aggregation numerator Slice B protects) share ~0.875
    content and carry distinct quotes → they survive as their own slots."""
    pool = [
        _point("pt:1", "the tea set cost 300 dollars",
               quote="cost 300 dollars", source_turn="lme:0:t5"),
        _point("pt:2", "the tea set cost 400 dollars",
               quote="cost 400 dollars", source_turn="lme:0:t5"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0
    # the same-frame boundary is pinned ABOVE the same-turn collapse floor
    # (0.875 < 0.9) and BELOW it on quotes (2/3 tokens ≈ 0.667 < 0.75) —
    # the thresholds are what keep different values distinct.
    assert DEFAULT_PACKAGE_VERBATIM_OVERLAP == 0.9
    assert DEFAULT_PACKAGE_SAME_TURN_OVERLAP == 0.75


def test_cross_session_near_verbatim_restatement_collapses():
    """Session-agnostic content collapse: two sessions restating the SAME
    claim near-word-for-word are duplicates of ONE fact for the reader
    window (the window is the scarce resource); exact content equality is
    always the same fact across sessions."""
    pool = [
        _point("pt:1", "I will paint the wall a light gray",
               session="sA"),
        _point("pt:2", "I will paint the wall a light gray, I decided",
               session="sB"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1"]
    assert stats["collapsed_duplicates"] == 1


def test_same_verbatim_span_collapses_across_sources_2684():
    """#2684: two copies of ONE quoted sentence in different sources —
    different sessions, different offsets, differently distilled contents —
    are ONE piece of evidence for the reader window. The span ADDRESS is
    turn-local and cannot match them; the span's content identity (the
    normalised words, ``commit_schema.span_content_hash``) can."""
    pool = [
        _point("pt:1", "the china set went for three hundred dollars in May",
               quote="the tea set cost 300 dollars", source_turn="lme:q:sA:t3",
               session="sA", span=(10, 36)),
        _point("pt:2", "Rachel paid three hundred for a porcelain service",
               quote="The tea set cost 300 dollars", source_turn="lme:q:sB:t7",
               session="sB", span=(4, 30)),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1"]
    assert stats["collapsed_duplicates"] == 1


def test_a_different_value_in_the_span_never_collapses_2684():
    """The span identity is exact: quotes differing in a value (or a single
    word) hash differently and survive as their own slots."""
    pool = [
        _point("pt:1", "the china set went for three hundred dollars in May",
               quote="the tea set cost 300 dollars", session="sA",
               span=(10, 36)),
        _point("pt:2", "Rachel paid four hundred for a porcelain service",
               quote="the tea set cost 400 dollars", session="sB",
               span=(10, 36)),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_a_spanless_quote_does_not_group_with_a_spanned_one_2684():
    """Presence gate: a quote with NO span is a paraphrase the overlap band
    resolved, not a verbatim span — its words must not group with a point
    that really carries that span address."""
    pool = [
        _point("pt:1", "the china set went for three hundred dollars in May",
               quote="the tea set cost 300 dollars", session="sA",
               span=(10, 36)),
        _point("pt:2", "Rachel paid three hundred for a porcelain service",
               quote="the tea set cost 300 dollars", session="sB"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_standalone_duplicate_chunk_content_dedups_to_container():
    """Pass-2 standalone verbatim dedup: a raw chunk whose verbatim text is
    CONTAINED in a later, longer chunk (overlapping windows) dedups — the
    CONTAINER (longest verbatim text) wins regardless of pool arrival order,
    so a contained turn never starves the reader of context."""
    pool = [
        _turn("lme:0:t4", "user",
              "I bought the tea set from cousin Rachel"),
        _chunk("lme:0:c7", ["User: I bought the tea set from cousin Rachel "
                            "for 300 dollars",
                            "Assistant: Great choice."]),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["lme:0:c7"]
    assert stats["collapsed_duplicates"] == 1


# ── (c) ordering: D3 hit-type tiers, value mark inside a tier ────────────
#
# Epic #2281 D3: STATEMENT Points lead, then verbatim source TURN Points, then
# raw chunks. The #1763/#1945 value mark does NOT pick the tier — it breaks
# ties INSIDE one (so an exact-value statement still leads its unmarked
# peers, and a `raw_chunk`-marked chunk keeps leading its FELLOW CHUNKS
# without ever being lifted over a distilled statement).

def test_verbatim_marked_point_leads_window_over_higher_ranked_unmarked():
    """A verbatim-marked point ranks into the window FIRST even when it sits
    BELOW an unmarked point in pool order (the #1763/#1945 precise classes
    lead INSIDE the statement tier; relevance order preserved within a tier)."""
    pool = [
        _point("pt:unmarked", "some unrelated filler about cooking pasta"),
        _point("pt:verbatim", "I bought the tea set from cousin Rachel for "
                              "300 dollars"),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(verbatim={"pt:verbatim"}))
    assert [h["id"] for h in packaged] == ["pt:verbatim", "pt:unmarked"]


def test_answer_string_class_orders_within_marked_tier():
    """D3 (#9092): the value mark is a tiebreak INSIDE the statement tier, not
    a tier of its own — marked statements keep pool relevance order between
    themselves and lead the UNMARKED statements (there is no separate
    unmarked tier any more; every anchor here is a statement, so the hit-type
    key is constant and the mark decides)."""
    pool = [
        _point("pt:low-verbatim", "the tea set from cousin Rachel cost 300",
               quote="cost 300 dollars"),
        _point("pt:unmarked", "filler about the garden fence"),
        _point("pt:answer", "cousin Rachel sold me the tea set for three "
                            "hundred dollars"),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(verbatim={"pt:low-verbatim"},
                                  answer_string={"pt:answer"}))
    assert [h["id"] for h in packaged] == [
        "pt:low-verbatim", "pt:answer", "pt:unmarked"]


def test_raw_chunk_mark_does_not_lift_a_chunk_over_a_statement():
    """RE-PINNED from ``test_source_chunk_mark_orders_chunk_above_unmarked_point``
    (D3, #9092). The eval marks raw chunks with ``raw_chunk``; that mark used
    to put the chunk in the SAME value tier as an exact-value statement, so a
    ``raw_chunk``-marked chunk arriving at a better pool rank LED the reader
    window over a distilled statement. Under D3 the mark only orders chunks
    among themselves — the statement leads regardless of rank."""
    pool = [
        _point("pt:1", "unrelated filler"),
        _chunk("lme:0:c9", ["User: I bought the tea set from cousin "
                            "Rachel for 300 dollars"]),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(raw_chunk={"lme:0:c9"}))
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:c9"]


def test_statement_leads_over_raw_chunk_marked_chunk_at_better_pool_rank():
    """D3 (#9092): a distilled statement package leads a ``raw_chunk``-marked
    chunk that arrived at a BETTER pool rank (0 vs 1). The mark is a
    within-tier tiebreak, never a tier of its own — this is the exact defect
    the #1945 value-tier set caused by carrying ``raw_chunk`` alongside
    ``answer_string``/``verbatim``."""
    pool = [
        _chunk("lme:0:c1", ["User: I bought the tea set from cousin "
                             "Rachel for 300 dollars"]),
        _point("pt:1", "the tea set from cousin Rachel cost 300 dollars"),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(raw_chunk={"lme:0:c1"}))
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:c1"]


def test_turn_point_orders_between_statement_and_raw_chunk():
    """D3 (#9092): the three tiers, all in one pool with the WORST hit type
    at the BEST rank — statement (rank 2) then turn Point (rank 1) then raw
    chunk (rank 0). Rank must not cross a tier boundary."""
    pool = [
        _chunk("lme:0:c1", ["User: the garden fence needs repainting "
                             "before the winter"]),
        _turn("lme:0:t3", "user", "my sister borrowed the blue ladder"),
        _point("pt:1", "the road bike repairs cost 300 dollars"),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(raw_chunk={"lme:0:c1"}))
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:t3", "lme:0:c1"]


def test_value_mark_does_not_lift_a_turn_point_to_the_statement_tier():
    """D3 (#9092): a turn Point carrying the ``verbatim`` value mark stays in
    the MIDDLE tier — the mark does not raise it over an unmarked distilled
    statement (D3: turn Points are the middle tier, full stop)."""
    pool = [
        _turn("lme:0:t3", "user", "the tea set cost 300 dollars"),
        _point("pt:1", "filler about the garden fence"),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(verbatim={"lme:0:t3"}))
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:t3"]


def test_raw_chunk_mark_still_orders_chunks_among_themselves():
    """D3 (#9092): the ``raw_chunk`` mark keeps its #1945 meaning WITHIN the
    chunk tier — a marked chunk leads unmarked chunks even from a worse pool
    rank (the mark is demoted, never discarded)."""
    pool = [
        _chunk("lme:0:c1", ["User: the garden fence needs repainting"]),
        _chunk("lme:0:c2", ["User: I bought the tea set from cousin "
                             "Rachel for 300 dollars"]),
    ]
    packaged, _ = package_evidence_pool(
        pool, mark_for=_marks_for(raw_chunk={"lme:0:c2"}))
    assert [h["id"] for h in packaged] == ["lme:0:c2", "lme:0:c1"]


# ── (d) OFF parity: tri-state fail-safe OFF on both seams ─────────────────

def test_eval_retrieval_seam_off_by_default_signature():
    """The eval retrieval seam (``retrieve_for_question``) adds the arm as a
    tri-state kwarg defaulting to None (env-gated, fail-safe OFF) — the
    off-path never calls packaging (byte-identical default; the docker
    suites prove equality over a live graph)."""
    from tools.longmem_eval.retrieve import retrieve_for_question
    sig = inspect.signature(retrieve_for_question)
    assert sig.parameters["evidence_assembly"].default is None


def test_ask_lane_knob_failsafe_off_by_default():
    """The eval-only ask lane reads ``TORTOISE_ASK_EVIDENCE_ASSEMBLY`` with a
    False default (fail-safe) — unset/garbage → OFF, only explicit truthy
    arms; a typo never flips the knob."""
    import os
    for val in (None, "", "garbage", "0", "false"):
        if val is None:
            os.environ.pop("TORTOISE_ASK_EVIDENCE_ASSEMBLY", None)
        else:
            os.environ["TORTOISE_ASK_EVIDENCE_ASSEMBLY"] = val
        try:
            assert ask_env_bool("TORTOISE_ASK_EVIDENCE_ASSEMBLY",
                                False) is False
        finally:
            os.environ.pop("TORTOISE_ASK_EVIDENCE_ASSEMBLY", None)
    os.environ["TORTOISE_ASK_EVIDENCE_ASSEMBLY"] = "1"
    try:
        assert ask_env_bool("TORTOISE_ASK_EVIDENCE_ASSEMBLY", False) is True
    finally:
        os.environ.pop("TORTOISE_ASK_EVIDENCE_ASSEMBLY", None)


# ── (e) no-dupe no-regression: the ON path is byte-identical when there is
#      nothing to package AND the pool is already tier-ordered ──────────────

def test_no_duplicate_no_value_marks_returns_byte_identical_pool():
    """A duplicate-free pool with no value marks passes through BYTE-
    IDENTICAL (same ids, same order, same dicts) — flipping the arm ON cannot
    regress single-evidence questions **whose pool is already tier-ordered**.
    Scope (D3, #9092): the fixture is deliberately tier-aligned (all points,
    ranks 0-2, ahead of the chunks, ranks 3-4), so the hit-type key is a no-op
    here. A mixed pool IS regrouped by hit type — that is by design, and it is
    measured by ``test_unmarked_mixed_type_pool_regroups_by_hit_type`` rather
    than asserted away here."""
    pool = [
        _point("pt:1", "the road bike repairs cost 300 dollars",
               session="sA", date="2025-06-01"),
        _point("pt:2", "cousin Rachel sold me a tea set for 400 dollars",
               session="sB", date="2025-06-03"),
        _point("pt:3", "the fence needs repainting this summer",
               session="sC", date="2025-06-05"),
        _chunk("lme:1:c2", ["User: the road bike repairs cost 300 dollars"],
               session="sA"),
        _chunk("lme:2:c2", ["User: cousin Rachel sold me a tea set"],
               session="sB"),
    ]
    packaged, stats = package_evidence_pool(pool, mark_for=None)
    assert [h["id"] for h in packaged] == [h["id"] for h in pool]
    assert packaged == pool
    assert stats["collapsed_duplicates"] == 0
    assert stats["verbatim_refs_kept"] == 0
    assert stats["package_items"] == stats["pool_items"]


def test_unmarked_mixed_type_pool_regroups_by_hit_type():
    """D3 (#9092): the hit TYPE is the PRIMARY key, so an UNMARKED pool that
    lists a raw chunk above its statements is regrouped — the statements lead
    in their own pool order, then the chunk — even though nothing collapsed
    and no mark was supplied.

    This is the deliberate reorder that SCOPES contract (e): ``mark_for=None``
    (the ask-lane call) is not "pure collapse + ordering-by-rank" any more.
    Measured with NO mark to confound it — every tier-crossing test above
    carries a ``raw_chunk``/``verbatim`` mark, which cannot show this.
    RED on the pre-#9092 ``(mark, rank)`` key, which returned the input order.
    """
    pool = [
        _chunk("lme:0:c1", ["User: the garden fence needs repainting "
                             "before the winter"]),
        _point("pt:1", "the road bike repairs cost 300 dollars"),
        _point("pt:2", "the tea set from cousin Rachel cost 300 dollars"),
    ]
    packaged, stats = package_evidence_pool(pool, mark_for=None)
    # the statements lead IN POOL ORDER (rank 1 then 2), then the chunk (rank 0)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2", "lme:0:c1"]
    # a REGROUP, never a collapse: same items, nothing dropped, no refs kept
    assert sorted(h["id"] for h in packaged) == ["lme:0:c1", "pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0
    assert stats["verbatim_refs_kept"] == 0
    assert stats["package_items"] == stats["pool_items"]
    # the value-mark census is 0 — the reorder is hit-type-only
    assert stats["value_first_packages"] == 0


def test_membership_is_a_subset_of_the_pool():
    """Semantics contract: every packaged hit is a POOL hit (identity +
    content) — the package is a dedup/order of the pool, never a synthesis;
    a caller's pool dicts are never mutated (deep-equal preserved)."""
    pool = [
        _point("pt:1", "cousin Rachel sold us the tea set for 300 dollars"),
        _point("pt:2", "cousin Rachel sold us the tea set for 300 dollars, "
                       "and it was a bargain"),
        _chunk("lme:0:c2", ["User: I bought the tea set from cousin Rachel "
                            "for 300 dollars"]),
    ]
    # pt:2 collapses into pt:1's package; the chunk is NOT pt:1's own source
    # (no quote on pt:1) → standalone.
    packaged, _ = package_evidence_pool(pool, mark_for=None)
    by_id = {h["id"]: h for h in pool}
    for h in packaged:
        assert h["id"] in by_id
        assert h["content"] == by_id[h["id"]]["content"]
    assert [h["id"] for h in packaged] == ["pt:1", "lme:0:c2"]


# ── boundary + documented constants ───────────────────────────────────────

def test_max_verbatim_zero_keeps_point_only():
    """max_verbatim=0 keeps the point WITHOUT any source ref (the scope's
    tightest one-slot bound); the ref is dropped, never lost from the pool
    recall surface (recall is measured over the pool by the caller)."""
    quote = "the trip to the lake cost 200 dollars"
    pool = [
        _point("pt:1", "the lake trip cost 200 dollars", quote=quote,
               source_turn="lme:0:t3"),
        _turn("lme:0:t3", "user", quote),
    ]
    packaged, stats = package_evidence_pool(pool, max_verbatim=0)
    assert [h["id"] for h in packaged] == ["pt:1"]
    assert stats["verbatim_refs_kept"] == 0
    assert stats["collapsed_duplicates"] == 1


def test_max_verbatim_rejects_negative():
    with pytest.raises(ValueError):
        package_evidence_pool([], max_verbatim=-1)


def test_package_bounds_documented():
    assert DEFAULT_PACKAGE_MAX_VERBATIM == 1
    # near-verbatim floor above the same-frame different-value boundary
    assert DEFAULT_PACKAGE_VERBATIM_OVERLAP > DEFAULT_PACKAGE_SAME_TURN_OVERLAP


# ── P1/P2 #2687 review regressions: value-safety at PRODUCTION LENGTH ──────

_LONG_300 = (
    "cousin rachel offered the antique tea set for 300 dollars and i thought "
    "that was a fair price for such a nice set of china passed down from "
    "my grandmother")
_LONG_400 = (
    "cousin rachel offered the antique tea set for 400 dollars and i thought "
    "that was a fair price for such a nice set of china passed down from "
    "my grandmother")


def test_production_length_different_values_never_collapse():
    """P1 (#2687 review) regression: on PRODUCTION-length frames (20-35
    tokens) the content-overlap ratio alone merges 300 vs 400 (the ratio
    guard's (n-1)/n math only protects toy frames). The fact-critical
    differing-token guard must refuse the merge regardless of length."""
    pool = [
        _point("pt:1", _LONG_300, quote="300 dollars"),
        _point("pt:2", _LONG_400, quote="400 dollars"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_currency_symbols_are_semantic_content():
    """P2 (#2687 review): £300, $300 and 300 are DIFFERENT amounts — the
    punctuation strip must not erase the currency symbol into byte-equal
    tokens."""
    assert _pkg_norm("charged 300 dollars") != _pkg_norm("charged £300")
    assert _pkg_norm("charged $300") != _pkg_norm("charged £300")
    pool = [
        _point("pt:1", "the shop charged $300 for the set"),
        _point("pt:2", "the shop charged £300 for the set"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_negation_is_not_stripped_from_facts():
    """P2 (#2687 review): "did not cost 300" is the NEGATION of "cost 300"
    — a belief and its negation must never share one slot (the stopword set
    must not erase not/no)."""
    assert "not" in _pkg_tokens("the set did not cost 300 dollars")
    pool = [
        _point("pt:1", "the tea set cost 300 dollars and i was happy"),
        _point("pt:2", "the tea set did not cost 300 dollars we paid less"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_same_turn_quotes_differing_in_value_never_collapse():
    """P1 (#2687 review): the same-source-turn quote leg must also refuse a
    value flip — two quotes from one turn that differ in the amount are
    different claims even when the spans overlap ≥ 0.75."""
    pool = [
        _point("pt:1", "she offered the set for 300", quote="set for 300",
               source_turn="lme:0:t9"),
        _point("pt:2", "she offered the set for 400", quote="set for 400",
               source_turn="lme:0:t9"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0


def test_unit_words_differing_never_collapse():
    """P1 (#2687 review): same frame differing in the UNIT ("5 dollars" vs
    "5 euros") is a different fact."""
    pool = [
        _point("pt:1", "the coffee cost 5 dollars each at the shop"),
        _point("pt:2", "the coffee cost 5 euros each at the shop"),
    ]
    packaged, stats = package_evidence_pool(pool)
    assert [h["id"] for h in packaged] == ["pt:1", "pt:2"]
    assert stats["collapsed_duplicates"] == 0
