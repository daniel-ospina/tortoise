"""#14853 (the `#14721` remainder) — the SEARCH door honours the supersede order.

THE MEASURED DEFECT THIS PINS
-----------------------------
`#14721` shipped `ranking._superseded_below_successor` and wired it at two
places: `StateRanker.rerank` (the pool) and `_recall_state`'s served page. The
door the issue's own defect was REPORTED on — `search_knowledge(mode="hybrid")`
→ `_tortoise_fts_query` — was not wired, so *"a superseded claim never outranks
the claim that superseded it"* held on `recall(mode="state")` only.

Measured on the committed #14592 corpus with the replacement recorded
(`docs/evidence/14721-search-door`, `out/before.json`), the complete view:

    "Does ColdPath hold a validated cold-chain certificate?"
      1. [superseded] ColdPath Logistics supports the choice … and holds a
                      validated cold-chain certificate          <- doc-01, REPLACED
      3. [live]       Two of ColdPath's vehicles could not show a validated
                      cold-chain certificate …                  <- doc-05, its successor

    "Who is our delivery partner and why?"
      1. [superseded] We choose ColdPath Logistics as our delivery partner
      2. [live]       We revert to NordicFreight …

The CURRENT view did not show the defect, and still does not — but NOT because
of the interval. With `include_terminal=False` the read passes
`excluded_statuses=None`, which the retrieval legs resolve to
`live._terminal_excluded`: the terminal STATUS WORDS, the legacy `outdated` flag
and the #14796 position axis. A replaced claim is excluded because
`supersede_knowledge` wrote `outdated`/`status` on it — this read never consults
`validTo`. So the defect exists on any read that SERVES a replaced row: the
complete/historical view, a raw/imported row the vocabulary never marked
terminal, and the ask lane's `include_terminal=True`. On such a read the
replaced claim must sit BELOW its successor, labelled, never above it.

WHAT IS ASSERTED, AND WHY IT IS ORDER AND NOT A SCORE
-----------------------------------------------------
"Not outrank" is a constraint on the SEQUENCE. A score nudge cannot express it
(a stale claim can always out-score its successor on lexical overlap) and a
global "ended sorts last" tier was measured and rejected on `#14721` — it fixes
the order and pushes the replaced claim past the page edge. These tests
therefore assert positions, and every assertion names the row.

⛔ THE PREMISE IS MEASURED, NOT ASSUMED. `test_the_premise_*` reads the SAME door
with the constraint monkeypatched to identity and asserts the replaced claim
leads — i.e. the fixture reproduces the corpus's shape, and the ordering tests
below are measuring the constraint and nothing else. If a future leg change
makes the stale row lose on its own, the premise test reds instead of the
invariant tests passing vacuously.

⛔ AND THE FIXTURES SAY WHAT THEY DO NOT REPRODUCE. `certificate` below is NOT
doc-05's full refutation: that sentence repeats *"validated cold-chain
certificate"* twice and, in a graph holding ONLY the pair, wins the lexical leg
on its own (measured on the embedded lane: successor 3.4498 vs stale 2.6177 —
the premise red). The corpus's version of the defect needs doc-02's licence rows
competing with the stale claim, which is what
`docs/evidence/14721-search-door/out/before.json` measures — the fixture here
uses the same two rival CLAIMS with the refutation abbreviated to its
consequence, where the measured raw order is stale 4.1015 vs successor 0.4388.
Reading the fixture as "doc-05's sentence" would be wrong; it reproduces the
SHAPE (a relevant replaced claim outscoring its successor), not the wording.

THE TWO REMAINING CLAIM DOORS, AND WHAT EACH ONE NEEDED (`#14853`, later)
-----------------------------------------------------------------------
The search door above was wired with a CALL. These two were not the same shape:

* `recall(mode="gaps")`, the `kind=` arm — the call was already there and was
  INERT: the population scan builds five-key raw node dicts with no carrier.
  Fixed by reading the carrier for the SERVED page (one bounded batch read).
* `_suggest_entry_points` — no call at all, and two different mechanisms inside
  it: the substring arm scores match DENSITY (so a SHORTER replaced claim is the
  tighter match and leads — on the CURRENT view, which has no status filter
  there), and the hybrid fallback already HAD the carrier on its FTS row and
  dropped it in the row literal. Fixed by attaching a carrier on the first and
  carrying the existing one on the second, with one ordering call after every
  re-sorter (`graph_ranker.rerank` included) and a `pop` before the return —
  that surface's row contract is four keys, unlike the search door's.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.embedded_only

_SDKS: list[TortoiseSDK] = []

#: Two rival pairs. `decision` uses the corpus's sentences VERBATIM (both rows);
#: `certificate` uses the corpus's stale claim and an abbreviated refutation —
#: see the module docstring for the measurement that forced that.
PAIRS = {
    "decision": {
        "query": "Who is our delivery partner and why?",
        "stale": "We choose ColdPath Logistics as our delivery partner",
        "successor": ("We revert to NordicFreight as our delivery partner and "
                      "stop using ColdPath Logistics"),
    },
    "certificate": {
        "query": "Does ColdPath hold a validated cold-chain certificate?",
        "stale": ("ColdPath Logistics holds a validated cold-chain certificate "
                  "for chilled deliveries"),
        "successor": ("Two of ColdPath's vehicles could not show one, so we "
                      "reverted to NordicFreight"),
    },
}

#: A row that is on neither side of either pair, so the page is not a degenerate
#: two-row list and a displacement can be told from a wholesale re-sort.
NEUTRAL = "The temperature log is retained for twelve months"


@pytest.fixture(autouse=True)
def _reclaim():
    yield
    while _SDKS:
        with contextlib.suppress(Exception):
            _SDKS.pop().close()


@pytest.fixture
def _no_constraint(monkeypatch):
    """Turn the door's ordering constraint OFF, leaving the retrieval legs.

    The door imports the function FROM THE MODULE at call time, so replacing the
    module attribute is exactly "read this door before the fix" — no re-import,
    no second code path, and the page is the same object the fix consumes.
    """
    import tortoise.ranking as ranking

    monkeypatch.setattr(ranking, "_superseded_below_successor",
                        lambda rows, **_kw: rows)


def _sdk() -> TortoiseSDK:
    db_path = os.path.join(tempfile.mkdtemp(prefix="door14853_"), "test.db")
    sdk = TortoiseSDK(db_path, namespace=f"door14853_{os.urandom(6).hex()}")
    _SDKS.append(sdk)
    return sdk


def _ids(rows: list[dict]) -> list[str]:
    return [r.get("id") for r in rows]


def _build(sdk: TortoiseSDK, pair: str) -> tuple[str, str]:
    """Two rival claims plus a neutral row, with the replacement RECORDED.

    The supersede goes through the product's own write door
    (``supersede_knowledge``), which is the door the extractor's point-level
    supersede channel folds onto — so the read below is measured against the
    representation the product actually writes, not a hand-stamped field.
    """
    spec = PAIRS[pair]
    s = sdk._create_point("statement", spec["stale"])["id"]
    n = sdk._create_point("statement", spec["successor"])["id"]
    sdk._create_point("statement", NEUTRAL)
    res = sdk.supersede_knowledge(s, n)
    assert res.get("invalidated") is True, res
    return s, n


def _page(rows: list[dict]) -> str:
    return str([(r.get("id"), (r.get("content") or "")[:44]) for r in rows])


@pytest.mark.parametrize("pair", sorted(PAIRS))
def test_the_replaced_claim_never_outranks_its_successor_on_the_search_door(pair):
    """The complete view is the door that SERVES a replaced claim — order it."""
    sdk = _sdk()
    s, n = _build(sdk, pair)

    rows = sdk.search_knowledge(PAIRS[pair]["query"], limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served, f"the replaced claim must still be SERVED: {_page(rows)}"
    assert n in served, f"its successor must be in the same page: {_page(rows)}"
    assert served.index(n) < served.index(s), (
        "a replaced claim outranked the claim that replaced it: " + _page(rows))


@pytest.mark.parametrize("pair", sorted(PAIRS))
def test_the_superseded_row_carries_what_replaced_it_and_when(pair):
    """AX (#10183): a stale result must SAY it was superseded — never silently.

    The label is the record's own carrier — what / when / from which source —
    and it must survive the reorder (the reorder moves rows, it does not rebuild
    them).
    """
    sdk = _sdk()
    s, n = _build(sdk, pair)

    rows = sdk.search_knowledge(PAIRS[pair]["query"], limit=8,
                                include_retracted=True)
    stale_row = next(r for r in rows if r.get("id") == s)
    label = stale_row.get("superseded_by")
    assert isinstance(label, dict), _page(rows)
    assert label.get("id") == n, label
    assert (label.get("content_snippet") or "").strip(), label
    assert label.get("created_at"), label


@pytest.mark.parametrize("pair", sorted(PAIRS))
def test_the_premise_the_fixture_reproduces_the_corpus_shape(pair, _no_constraint):
    """NEGATIVE CONTROL — WITHOUT the constraint the replaced claim LEADS.

    This is the same door, the same page, and the same rows as the invariant
    test above: the only difference is that the ordering function is the
    identity. If the stale row does not lead here, the fixture no longer
    reproduces the corpus's shape and the invariant test cannot fail — red here,
    rather than passing vacuously there.
    """
    sdk = _sdk()
    s, n = _build(sdk, pair)

    rows = sdk.search_knowledge(PAIRS[pair]["query"], limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(s) < served.index(n), (
        "PREMISE BROKEN: the replaced claim no longer wins on the retrieval "
        "legs, so the invariant test above measures nothing: " + _page(rows))


def test_the_current_view_is_byte_identical_with_the_constraint_on_or_off(
        monkeypatch):
    """The plain read still excludes the replaced claim — by POPULATION.

    ⛔ This is the half a "demote instead of exclude" habit would break: on the
    current view the replaced claim is not served at all — `include_terminal=False`
    makes the legs exclude it via `live._terminal_excluded` (status words +
    `outdated`; NOT the `validTo` window) — so the constraint must change NOTHING
    there. Asserted by reading the same page twice — once with the constraint and
    once without — rather than by reasoning about it.
    """
    import tortoise.ranking as ranking

    sdk = _sdk()
    s, n = _build(sdk, "certificate")
    query = PAIRS["certificate"]["query"]

    with_constraint = _ids(sdk.search_knowledge(query, limit=8))
    assert s not in with_constraint, with_constraint
    assert n in with_constraint, with_constraint

    monkeypatch.setattr(ranking, "_superseded_below_successor",
                        lambda rows, **_kw: rows)
    without = _ids(sdk.search_knowledge(query, limit=8))
    assert without == with_constraint, (without, with_constraint)


def test_the_graph_ordered_branch_orders_too():
    """`order_by="graph"` is a second ORDER-OWNER on the same door.

    It returns from its own branch (`GraphRanker.rerank` + `[:limit]`), so a fix
    applied to the default branch alone would leave this one uncovered.
    """
    sdk = _sdk()
    s, n = _build(sdk, "decision")

    rows = sdk.search_knowledge(PAIRS["decision"]["query"], limit=8,
                                include_retracted=True, order_by="graph")
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "graph-ordered page put the replaced claim first: " + _page(rows))


def test_the_gaps_door_orders_its_query_scope_page():
    """`recall(mode="gaps")` serves replaced claims too — on its `query=` arm.

    ⛔ The two arms of `_recall_gaps` do NOT share a carrier: the `kind=`
    population scan builds five-key raw node dicts (no `superseded_by`), while
    the `query=` topic scope builds its pool from `_tortoise_fts_query`'s rows,
    which carry it. This test is the `query=` arm — the one where the constraint
    is LIVE — and it asserts the PREMISE too: the gaps score itself wanted the
    replaced claim first (load / (1 + support)), so the order served is the
    constraint's doing and not the score's.
    """
    sdk = _sdk()
    s, n = _build(sdk, "certificate")
    # Epistemic LOAD on the replaced claim only, so its gaps score leads.
    other = sdk._create_point(
        "statement", "Chilled goods cannot be delivered without a log entry")["id"]
    sdk._create_operator("IMPL", s, [other])

    rows = sdk._recall_gaps(
        query="validated cold-chain certificate ColdPath",
        include_superseded=True, min_load=0)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    stale = next(r for r in rows if r["id"] == s)
    successor = next(r for r in rows if r["id"] == n)
    assert (stale["gaps_ranking"]["score"]
            > successor["gaps_ranking"]["score"]), (stale, successor)
    assert served.index(n) < served.index(s), (
        "the gaps door put the replaced claim first: " + _page(rows))


def test_the_confidence_ordered_page_orders_to_currency_not_belief():
    """A replaced claim with a HIGH belief still sorts below its successor.

    `order_by="confidence"` sorts on the belief mean, and a replaced claim's
    belief does not fall when it is refuted — so the constraint runs AFTER that
    sort and deliberately inverts it (the inversion `_superseded_below_successor`
    documents under "IT CAN INVERT THE #11702 BELIEF TIER, DELIBERATELY"). This
    pins the divergence the door's own comment now states: a `confidence` page
    may not be `ep.confidence_mean` descending when a replaced claim is on it.
    """
    sdk = _sdk()
    s, n = _build(sdk, "certificate")
    sdk.update_knowledge(s, posterior_alpha=9.0, posterior_beta=1.0)

    rows = sdk.search_knowledge(PAIRS["certificate"]["query"], limit=8,
                                include_retracted=True, order_by="confidence")
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    stale = next(r for r in rows if r["id"] == s)
    # PREMISE: the replaced claim carries the belief the sort ranks on.
    assert (stale.get("ep") or {}).get("confidence_mean") == 0.9, stale.get("ep")
    assert served.index(n) < served.index(s), (
        "a confidence-ordered page led with the replaced claim: " + _page(rows))


def test_a_replaced_claim_whose_successor_is_not_served_keeps_its_rank():
    """No successor in the page ⇒ nothing to outrank ⇒ no reordering.

    `limit=1` cuts the page to one row — and on this fixture that row is the
    replaced claim (see the premise test). Its successor was never served, and
    dragging the stale row out of the page would hide BOTH — the page-edge rule
    `_superseded_below_successor` documents (and `#14721` measured: the replaced
    claim fell out of a `limit=20` page entirely under a global "ended sorts
    last" tier).
    """
    sdk = _sdk()
    s, _n = _build(sdk, "certificate")
    page = sdk.search_knowledge(PAIRS["certificate"]["query"], limit=1,
                                include_retracted=True)
    assert len(page) == 1, _page(page)
    # The one-row page is the replaced claim, unchanged: the constraint cannot
    # act (its successor is not on the page) and nothing is swapped in from
    # outside the page the caller asked for.
    assert _ids(page) == [s], _page(page)


# ── the two DEGRADED tiers ────────────────────────────────────────────────────
# ⛔ These exist because the whole-fix mutation check does NOT cover them: with
# both `_order_served_page` calls in the fallback tiers removed the suite stayed
# GREEN (measured, round 5), so the two call sites were wired with nothing
# asserting they run. A degraded read serves the complete view like any other,
# and `_decorate_fallback_hits` writes `superseded_by` onto ITS rows — so the
# same defect is reachable there, and a reordering that only the healthy tier
# performs is a fix that silently stops at the first degradation.
#
# Forced deterministically: `degradation_chain` is imported INSIDE
# `_tortoise_fts_query`, so patching the MODULE attribute makes the primary arm
# answer with nothing — which is exactly the state both tiers exist for. The
# tier is then ASSERTED from the leg trace before any ordering claim is made, so
# a future change that stops reaching the tier reds HERE instead of passing
# vacuously (the same discipline as the premise controls above).


def _degraded_read(sdk: TortoiseSDK) -> tuple[list[dict], list[dict]]:
    """Read the complete view through the fallback, returning rows + leg trace."""
    trace: list[dict] = []
    rows = sdk._tortoise_fts_query(
        PAIRS["certificate"]["query"], limit=8, include_terminal=True,
        leg_trace=trace)
    return rows, trace


def _fallback_reason(trace: list[dict]) -> str | None:
    for entry in trace:
        if entry.get("leg") == "fallback" and entry.get("ran"):
            return entry.get("reason")
    return None


def test_the_snapshot_fallback_tier_orders_its_page_too(monkeypatch):
    """A degraded SNAPSHOT read must not put the replaced claim on top."""
    import tortoise.search_engine as search_engine

    # The BM25 arm runs BESIDE the degradation chain and would serve the slot
    # itself, so it is switched off the documented way (the env opt-out) —
    # otherwise the read never degrades and the tier never runs.
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(search_engine, "degradation_chain",
                        lambda *a, **k: {})
    sdk = _sdk()
    s, n = _build(sdk, "certificate")

    rows, trace = _degraded_read(sdk)
    reason = _fallback_reason(trace)
    assert reason == "tfidf_snapshot", (
        "PREMISE: this read did not reach the snapshot tier, so it measures "
        f"nothing: {reason} / {trace}")
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "the snapshot fallback put the replaced claim first: " + _page(rows))


def test_the_snapshot_fallback_tier_would_fail_without_the_constraint(
        monkeypatch):
    """NEGATIVE CONTROL for the tier above — the stale row LEADS unconstrained."""
    import tortoise.ranking as ranking
    import tortoise.search_engine as search_engine

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(search_engine, "degradation_chain",
                        lambda *a, **k: {})
    sdk = _sdk()
    s, n = _build(sdk, "certificate")

    rows, trace = _degraded_read(sdk)
    assert _fallback_reason(trace) == "tfidf_snapshot", trace
    served = _ids(rows)
    assert s in served and n in served, _page(rows)

    monkeypatch.setattr(ranking, "_superseded_below_successor",
                        lambda rows, **_kw: rows)
    bare_rows, bare_trace = _degraded_read(sdk)
    assert _fallback_reason(bare_trace) == "tfidf_snapshot", bare_trace
    bare = _ids(bare_rows)
    assert s in bare and n in bare, _page(bare_rows)
    assert bare.index(s) < bare.index(n), (
        "PREMISE BROKEN: the TF-IDF tier's own score already puts the "
        "successor first, so the tier test above measures nothing: "
        + _page(bare_rows))


def test_the_legacy_fallback_tier_orders_its_page_too(monkeypatch):
    """The OTHER degraded tier — the legacy corpus scan, not the snapshot."""
    import tortoise.fallback_snapshot as fallback_snapshot
    import tortoise.search_engine as search_engine

    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(search_engine, "degradation_chain",
                        lambda *a, **k: {})
    # `get_or_build` returning None is the tier's own "snapshot unavailable"
    # signal (too big / build failed), which drops to the legacy path.
    monkeypatch.setattr(fallback_snapshot, "get_or_build",
                        lambda *a, **k: None)
    sdk = _sdk()
    s, n = _build(sdk, "certificate")

    rows, trace = _degraded_read(sdk)
    reason = _fallback_reason(trace)
    assert reason == "tfidf_legacy", (
        "PREMISE: this read did not reach the legacy tier: " + str(trace))
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "the legacy fallback put the replaced claim first: " + _page(rows))


# ── #14853 (the #14721 remainder): the two carrier-less CLAIM doors ───────────
# Both of these DOORS existed with the constraint already wired (the gaps page)
# or absent altogether (the entry-point page). Two different mechanisms, one
# defect: a replaced claim above the claim that replaced it.
#
# ⛔ THE FIXTURES DIFFER ON PURPOSE. `_build` records the replacement through the
# product's own `supersede_knowledge` door, which marks the replaced row terminal
# (`sdk.py:27863-27872`) — so any surface whose retrieval leg filters terminal
# rows can only serve that pair in the COMPLETE view. The entry-point FALLBACK
# arm reads that leg with no terminal opt-in, so its reachable shape is the
# raw/imported row the module docstring names: a `CORRECTS` edge with no status
# word, written directly. That is stated at the fixture, not discovered later.
#
# ⛔ EDGE DIRECTION. `supersede_knowledge` writes successor → predecessor
# (`sdk.py:27874-27877` `MATCH (a:Point {id:$new_id}), (b:Point {id:$old_id})
# MERGE (a)-[:CORRECTS]->(b)`), so the replaced row's carrier arrives as an
# INCOMING edge. Written the other way the fixture reproduces nothing — measured,
# and the reason this comment exists.

#: The substring arm scores by match DENSITY, so its defect needs a replaced
#: claim SHORTER than its successor (a tighter match on the same query).
EP_QUERY = "ColdPath"
EP_STALE = "ColdPath holds a cold-chain certificate"
EP_SUCCESSOR = ("ColdPath's vehicles could not show a cold-chain certificate, "
                "so we reverted to NordicFreight")

#: The fallback arm needs a query `CONTAINS` cannot match (word order) but the
#: lexical leg can, plus a replaced row the terminal filter does not remove.
EP_FALLBACK_QUERY = "validated cold-chain certificate deliveries chilled"

EP_KEYS = {"id", "name", "kind", "confidence"}


def _entry_point_pair(sdk: TortoiseSDK) -> tuple[str, str]:
    s = sdk._create_point("statement", EP_STALE)["id"]
    n = sdk._create_point("statement", EP_SUCCESSOR)["id"]
    assert sdk.supersede_knowledge(s, n).get("invalidated") is True
    return s, n


def _raw_supersede(sdk: TortoiseSDK, stale: str, successor: str) -> None:
    """The raw/imported shape: the CANONICAL edge, no terminal status word."""
    sdk._get_proj().g.query(
        "MATCH (a:Point {id:$new}), (b:Point {id:$old}) "
        "CREATE (a)-[:CORRECTS]->(b)",
        params={"new": successor, "old": stale})


# ── door 1: `recall(mode="gaps")`, the POPULATION-SCAN arm ────────────────────

def _gap_fixture(sdk: TortoiseSDK) -> tuple[str, str]:
    """The replaced pair plus epistemic LOAD on the replaced claim only.

    Without the load its gaps score is 0 and it would not be a gap at all; with
    it, the score itself ranks the replaced claim first — which is the premise
    the ordering test below asserts before it claims anything.
    """
    s, n = _build(sdk, "certificate")
    other = sdk._create_point(
        "statement", "Chilled goods cannot be delivered without a log entry")["id"]
    sdk._create_operator("IMPL", s, [other])
    return s, n


def test_the_gaps_population_scan_orders_its_page():
    """`kind=` is the arm whose rows carried NO carrier — the constraint was inert.

    The call site was already there (`_recall_gaps` applies it to the shared
    page); what was missing was the carrier, so this asserts the page AND the
    carrier: the replaced row must now carry the producer's own dict, with the
    successor's id in it, the AX shape `#15079` pinned on the search door.
    """
    sdk = _sdk()
    s, n = _gap_fixture(sdk)

    rows = sdk._recall_gaps(kind="statement", include_superseded=True,
                            min_load=0)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "the gaps door's population scan put the replaced claim first: "
        + _page(rows))
    stale = next(r for r in rows if r["id"] == s)
    carrier = stale.get("superseded_by")
    assert isinstance(carrier, dict), stale
    assert carrier.get("id") == n, carrier


def test_the_gaps_population_scan_premise_the_score_wants_the_replaced_claim_first():
    """NEGATIVE CONTROL for the test above, on its own premise.

    The gaps score is `load / (1 + support)`; the fixture gives the replaced
    claim the load. If the score stops ranking it first, the ordering test
    above measures nothing — red here instead of passing vacuously there.
    """
    sdk = _sdk()
    s, n = _gap_fixture(sdk)

    rows = sdk._recall_gaps(kind="statement", include_superseded=True,
                            min_load=0)
    stale = next(r for r in rows if r["id"] == s)
    successor = next(r for r in rows if r["id"] == n)
    assert (stale["gaps_ranking"]["score"]
            > successor["gaps_ranking"]["score"]), (stale, successor)


def test_the_gaps_query_scope_arm_still_carries_and_orders():
    """The `query=` arm is the arm that was ALREADY live — it must stay so.

    Also pins the asymmetry the plan declares: this arm serves the carrier today,
    so the `kind=` attach must not have changed it (a strip here would have
    removed a served key from an arm that was already correct).
    """
    sdk = _sdk()
    s, n = _gap_fixture(sdk)

    rows = sdk._recall_gaps(query="validated cold-chain certificate ColdPath",
                            include_superseded=True, min_load=0)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), _page(rows)
    stale = next(r for r in rows if r["id"] == s)
    assert isinstance(stale.get("superseded_by"), dict), stale


# ── door 2a: `_suggest_entry_points`, the SUBSTRING arm ───────────────────────

def test_the_entry_points_substring_arm_orders_its_page():
    """No status filter and a density score ⇒ a shorter replaced claim leads."""
    sdk = _sdk()
    s, n = _entry_point_pair(sdk)

    rows = sdk._suggest_entry_points(EP_QUERY, limit=5)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "entity resolution led with the replaced claim: " + _page(rows))


def test_the_entry_points_substring_arm_premise(_no_constraint):
    """WITHOUT the constraint the replaced claim leads — the fixture bites."""
    sdk = _sdk()
    s, n = _entry_point_pair(sdk)

    rows = sdk._suggest_entry_points(EP_QUERY, limit=5)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(s) < served.index(n), (
        "PREMISE BROKEN: the density score no longer prefers the shorter "
        "replaced claim, so the ordering test above measures nothing: "
        + _page(rows))


def test_the_entry_points_rows_keep_their_exact_key_set():
    """The carrier is an INTERNAL input to the ordering — never a served key.

    `tortoise_suggest_entry_points`' documented response contract is
    `{id, name, kind, confidence}` (`mcp_server.py:5067-5068`, "does not carry
    the state"), so the fix orders the page and pops the carrier it read. A
    rebuild from the four names would be wrong for a different reason: the
    `graph_ranker` arm's rows legitimately carry `graph_ranking`.
    """
    sdk = _sdk()
    _entry_point_pair(sdk)

    for limit in (1, 5):
        rows = sdk._suggest_entry_points(EP_QUERY, limit=limit)
        assert rows, limit
        for r in rows:
            assert set(r) == EP_KEYS, (limit, r)

    # …and with the REAL ranker the fifth key is the ranker's own annotation,
    # which a "rebuild from the four names" strip would silently destroy.
    from tortoise.ranking import GraphRanker

    ranked = sdk._suggest_entry_points(EP_QUERY, limit=5,
                                      graph_ranker=GraphRanker(sdk._get_proj()))
    assert ranked, "the ranker arm served nothing"
    for r in ranked:
        assert "graph_ranking" in r, r
        assert "superseded_by" not in r, r


def test_a_successor_outside_the_page_does_not_move_the_replaced_row():
    """Page edge: a successor OUTSIDE the page must not drag the replaced row out.

    A multi-row page whose THIRD row is the successor: with `limit=2` the
    successor is not served, so there is nothing for the replaced claim to sit
    below and it must keep its position. Move the constraint above the
    `[:limit]` cut and it pushes the replaced row below a row the caller never
    receives, then the cut drops it — one silent omission traded for another,
    the failure `_superseded_below_successor`'s page_limit note names.
    """
    sdk = _sdk()
    s, n = _entry_point_pair(sdk)
    # A THIRD match, shorter than the successor (higher match density), so the
    # successor lands third and the pair cannot both fit a two-row page.
    mid = sdk._create_point("statement", "ColdPath certificate")["id"]

    page = sdk._suggest_entry_points(EP_QUERY, limit=2)
    assert _ids(page) == [mid, s], _page(page)
    assert set(page[1]) == EP_KEYS, page[1]
    assert n not in _ids(page), _page(page)


def test_the_page_edge_fixture_puts_the_successor_third(_no_constraint):
    """PREMISE for the page-edge test: unconstrained, the pair is rows 2 and 3.

    Without this the page-edge assertion above could hold because the fixture
    never had the successor below the replaced claim in the first place — a
    constraint applied before the cut would then move nothing and the test would
    still pass.
    """
    sdk = _sdk()
    s, n = _entry_point_pair(sdk)
    mid = sdk._create_point("statement", "ColdPath certificate")["id"]

    order = _ids(sdk._suggest_entry_points(EP_QUERY, limit=5))
    assert order == [mid, s, n], _page(sdk._suggest_entry_points(EP_QUERY, limit=5))


def test_the_graph_ranker_arm_cannot_undo_the_order():
    """The ordering must run AFTER the one pass that re-sorts the page.

    `graph_ranker.rerank` sorts by `final_score` and does not apply the currency
    constraint, so a call placed above it is inert on this arm — the same defect
    with a fix in front of it. The stub re-leads the replaced row whatever it is
    given, which is exactly that pass.
    """
    sdk = _sdk()
    s, n = _entry_point_pair(sdk)

    class _ReleadStale:
        def rerank(self, rows, **_kw):
            return sorted(rows, key=lambda r: r.get("id") != s)

    rows = sdk._suggest_entry_points(EP_QUERY, limit=5,
                                     graph_ranker=_ReleadStale())
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "the constraint ran before the graph rerank, which re-led the replaced "
        "claim: " + _page(rows))
    assert set(rows[0]) == EP_KEYS, rows[0]


# ── door 2b: `_suggest_entry_points`, the HYBRID FALLBACK arm ─────────────────

def test_the_entry_points_fallback_arm_orders_its_page():
    """The fallback DROPPED a carrier it already held — one row literal."""
    sdk = _sdk()
    s = sdk._create_point("statement", PAIRS["certificate"]["stale"])["id"]
    n = sdk._create_point("statement", EP_SUCCESSOR)["id"]
    sdk._create_point("statement", NEUTRAL)
    _raw_supersede(sdk, s, n)

    # PREMISE 1: this query cannot be matched by the substring arm (`CONTAINS`
    # needs the whole string as a substring; only the word order differs).
    assert not any(
        EP_FALLBACK_QUERY.lower() in (row[0] or "").lower()
        for row in sdk._get_proj().g.query(
            "MATCH (n:Point) WHERE n.is_operator = false RETURN n.content"
        ).result_set), "PREMISE BROKEN: the substring arm can match this query"
    # PREMISE 2: the carrier is already on the row the fallback starts from.
    fts = sdk._tortoise_fts_query(EP_FALLBACK_QUERY, limit=5)
    stale_fts = next((r for r in fts if r.get("id") == s), None)
    assert stale_fts is not None, _page(fts)
    assert (stale_fts.get("superseded_by") or {}).get("id") == n, stale_fts

    rows = sdk._suggest_entry_points(EP_FALLBACK_QUERY, limit=5)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(n) < served.index(s), (
        "the entry-point fallback put the replaced claim first: " + _page(rows))
    assert set(rows[0]) == EP_KEYS, rows[0]


# ── the read itself: cost, silence, and the loud failure ──────────────────────

def test_each_door_reads_the_carrier_once_per_arm(monkeypatch):
    """R1: one bounded read per arm, and none where the constraint cannot act.

    The bound is `<= limit` PER CALL, and it is asserted against the limit that
    call was given — not a loose constant. It matters: the gaps `kind=` pool is
    the whole kind population (`_query(kind=…)`, no LIMIT), so a read taken from
    the POOL instead of the served page (the alternative §2.1 rejected) is only
    visible when the pool is wider than the limit. The last leg below is exactly
    that shape.
    """
    import tortoise.search_engine as search_engine

    calls: list[tuple[int, int]] = []  # (ids read, the limit of the call)
    box = {"limit": 0}
    real = search_engine.fetch_point_epistemic_state

    def _counting(graph, ids, **kwargs):
        calls.append((len(ids), box["limit"]))
        return real(graph, ids)

    monkeypatch.setattr(search_engine, "fetch_point_epistemic_state", _counting)

    sdk = _sdk()
    _gap_fixture(sdk)          # 4 statement points: the pool is WIDER than 2
    _entry_point_pair(sdk)

    def arm(limit: int, fn) -> list[tuple[int, int]]:
        calls.clear()
        box["limit"] = limit
        fn(limit)
        return list(calls)

    kind = arm(20, lambda lim: sdk._recall_gaps(
        kind="statement", include_superseded=True, min_load=0, limit=lim))
    query = arm(20, lambda lim: sdk._recall_gaps(
        query="validated cold-chain certificate ColdPath",
        include_superseded=True, min_load=0, limit=lim))
    # ⛔ The substring leg is called at limit=2 against FOUR `CONTAINS` matches,
    # so "the served page" and "the match pool" are different numbers: reading
    # the pool would record 4 here, the page records 2.
    substring = arm(2, lambda lim: sdk._suggest_entry_points(EP_QUERY, limit=lim))
    fallback = arm(5, lambda lim: sdk._suggest_entry_points(EP_FALLBACK_QUERY, limit=lim))

    assert len(kind) == 1, kind
    assert len(substring) == 1, substring
    # Bound ONLY the reads the DOOR makes, against the limit that door was
    # given. The other two legs' single read is the PRE-EXISTING pool read
    # inside `_tortoise_fts_query` (the `query=` arm pays it at
    # `pool = min(max(limit*3, 50), 10000)`, so comparing it against the door's
    # `limit` would grade a call this change did not add and would false-block a
    # correct tree on a wider fixture). Their COUNT is pinned; their width is
    # that call's own business — and door 2b makes no read at all.
    assert kind[0][0] <= 20, kind
    assert substring[0][0] <= 2, substring
    assert len(query) == 1, query
    assert len(fallback) == 1, fallback
    # A ONE-row page pays no read at all, on BOTH doors: the constraint cannot
    # act there (`if n < 2: return ann`) and `explore_connections` calls the
    # entry-point door at `limit=1` on every walk — measured at 33 % of that
    # call's wall time. The gaps door needs its own assertion: deleting ITS gate
    # alone leaves every other pin green.
    assert arm(1, lambda lim: sdk._suggest_entry_points(EP_QUERY, limit=lim)) == []
    assert arm(1, lambda lim: sdk._recall_gaps(
        kind="statement", include_superseded=True, min_load=0, limit=lim)) == []
    # ⛔ THE DISCRIMINATING LEG: a 4-row pool served at limit=2. Read the page
    # (2 ids) or read the POOL (4 ids) — this is the only assertion here that
    # separates them, and it reds if the read is moved above the pool cut.
    narrow = arm(2, lambda lim: sdk._recall_gaps(
        kind="statement", include_superseded=True, min_load=0, limit=lim))
    assert [size for size, _ in narrow] == [2], (
        f"the gaps read took {narrow} ids for a 2-row page — it read the pool, "
        "not the served page")


def test_a_healthy_page_with_no_supersession_is_silent(caplog):
    """The OTHER half of R4: the warning must not fire on a healthy page.

    `fetch_point_epistemic_state` emits one entry per id with
    `superseded_by: None` when nothing replaced the claim, so a page with no
    supersession is NON-empty and must be silent. The wrong reading of the
    producer ("`{}` means nothing was superseded") turns this warning into noise
    on every page that has no successor — which is most of them, and it is the
    same signal `#8487` relies on. Measured: warning on "no successor found"
    leaves every other pin green, so this is the only place the two readings
    are told apart.
    """
    import logging

    sdk = _sdk()
    sdk._create_point("statement", "The temperature log is retained for "
                                  "twelve months of chilled deliveries")
    sdk._create_point("statement", "ColdPath Logistics runs the northern route")

    caplog.set_level(logging.WARNING, logger="tortoise.sdk")
    rows = sdk._recall_gaps(kind="statement", min_load=0)
    # ⛔ The query must match BOTH points (`CONTAINS`, case-insensitive): a
    # one-row page takes the `len(results) > 1` no-read path, so it would never
    # reach the condition this test grades — measured vacuous at a one-match
    # query. "logistics"/"log" makes it two.
    entry_points = sdk._suggest_entry_points("log", limit=5)
    assert len(rows) > 1 and len(entry_points) > 1, (rows, entry_points)
    assert not [r for r in caplog.records if "#14853" in r.message], [
        r.message for r in caplog.records]


def test_an_unreadable_carrier_map_is_loud_and_changes_nothing(monkeypatch, caplog):
    """R4: an EMPTY map for a non-empty page means the read did not run.

    ⛔ Not "nothing was superseded": `fetch_point_epistemic_state` emits ONE entry
    per requested id and sets `superseded_by` to `None` when nothing replaced it
    (`search_engine.py:7993`), so a healthy page with no supersession comes
    back NON-empty. `{}` means no requested id matched or the read raised — the
    producer swallows that failure (`search_engine.py:8123-8126`) and returns
    what it has. A silent door would therefore serve a failed read as "nothing
    was superseded" and let the replaced claim lead with no signal at all. The
    page must be served unchanged AND the failure must be audible — the `#8487`
    rule the sibling consumer applies at `sdk.py:49959-49972`.

    ⛔ And a pin that fired on the WRONG reading would be worse than none: warn
    on "no successor found" and every healthy page cries wolf. The producer's
    shape above is what makes `not _pstate` the right condition.
    """
    import logging

    import tortoise.search_engine as search_engine

    monkeypatch.setattr(search_engine, "fetch_point_epistemic_state",
                        lambda *a, **k: {})
    sdk = _sdk()
    s, n = _build(sdk, "certificate")

    caplog.set_level(logging.WARNING, logger="tortoise.sdk")
    rows = sdk._recall_gaps(kind="statement", include_superseded=True, min_load=0)
    served = _ids(rows)
    # Served, unchanged in composition — the failed read costs the ORDER, not rows.
    assert s in served and n in served, _page(rows)
    # The page is not reordered on a read that did not answer…
    row = next(r for r in rows if r["id"] == s)
    assert "superseded_by" not in row, row
    # …and it says so.
    assert any("#14853" in rec.message and rec.levelno == logging.WARNING
               for rec in caplog.records), [r.message for r in caplog.records]

    # The SECOND door that reads the carrier must be just as loud — a warning
    # wired on one door only is the shape this pin exists to prevent.
    caplog.clear()
    ep_rows = sdk._suggest_entry_points("ColdPath", limit=5)
    ep_served = _ids(ep_rows)
    assert s in ep_served and n in ep_served, _page(ep_rows)
    assert all("superseded_by" not in r for r in ep_rows), ep_rows
    assert any("#14853" in rec.message and rec.levelno == logging.WARNING
               for rec in caplog.records), [r.message for r in caplog.records]


# ─────────────────────────────────────────────────────────────────────────────
# The OBJECT name arm: an :Object's successor is a NAME, not an id (#14853)
# ─────────────────────────────────────────────────────────────────────────────
# `_supersede_entity` stores the successor's NAME, verbatim (§4.2/§4.3): the door
# takes an ID and stores the name, because every name-keyed reader of
# `supersededBy` — audit 4b/4c, `assembly._probe_visible_successors`, the
# renderer — resolves a name. The constraint compared ids, so on an Object page it
# found nothing to compare and returned the page untouched: MEASURED on the
# object door below, the replaced Object at index 0 above its successor.
#
# ⛔ THE RESOLUTION IS PAGE-LOCAL AND FAILS CLOSED. A name is not a key: the
# product's create door dedupes by `canonical_name`, but FalkorDB has no
# uniqueness-constraint index type (docs: range / full-text / vector / CCH), so a
# raw or imported graph can hold two nodes with the same name. A name that names
# zero rows, two rows, an UNaddressable row, or a row of another family is left
# alone: moving a replaced row below the WRONG node is worse than leaving it where
# its score put it.

OBJECT_QUERY = "Does ColdPath hold a validated cold-chain certificate?"
OBJECT_STALE = "ColdPath Logistics holds a validated cold-chain certificate"
OBJECT_SUCCESSOR = ("Two of ColdPath's vehicles could not show a certificate, "
                    "so we reverted to NordicFreight")
OBJECT_NEUTRAL = "The temperature log is retained for twelve months"


def _object(sdk: TortoiseSDK, name: str) -> str:
    return sdk._create_object(name, objectKind="commitment")["id"]


def _build_object_pair(sdk: TortoiseSDK) -> tuple[str, str]:
    """Two rival OBJECTS with the replacement recorded through the product door.

    The renamed pair is the door's own shape: `supersede_knowledge` on Objects
    writes `status='superseded'` + `supersededBy=<successor NAME>` and no edge.
    """
    old = _object(sdk, OBJECT_STALE)
    new = _object(sdk, OBJECT_SUCCESSOR)
    _object(sdk, OBJECT_NEUTRAL)
    res = sdk.supersede_knowledge(old, new)
    assert res.get("superseded") is True, res
    assert res.get("label") == "Object", res
    return old, new


def test_the_replaced_object_never_outranks_its_successor():
    """The complete view serves a replaced Object — it must sit BELOW its successor.

    MEASURED before the fix: replaced at index 0 (fts 0.8889) above the successor
    at index 1 (fts 0.4286). The scores are unchanged after it — the constraint
    moves rows, it does not rescore them.
    """
    sdk = _sdk()
    s, n = _build_object_pair(sdk)

    rows = sdk.search_knowledge(OBJECT_QUERY, entity_type="object", limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served, f"the replaced Object must still be SERVED: {_page(rows)}"
    assert n in served, f"its successor must be in the same page: {_page(rows)}"
    assert served.index(n) < served.index(s), (
        "a replaced Object outranked the Object that replaced it: " + _page(rows))
    # The label survives the move and keeps its NAME shape (#10183 AX).
    stale = next(r for r in rows if r["id"] == s)
    assert stale.get("superseded_by") == OBJECT_SUCCESSOR, stale.get("superseded_by")


def test_the_premise_a_replaced_object_leads_without_the_constraint(_no_constraint):
    """NEGATIVE CONTROL — same door, same rows, constraint off ⇒ the stale row LEADS.

    Without this the invariant test above could pass because the retrieval legs
    happened to order the pair, not because the constraint did anything.
    """
    sdk = _sdk()
    s, n = _build_object_pair(sdk)

    rows = sdk.search_knowledge(OBJECT_QUERY, entity_type="object", limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(s) < served.index(n), (
        "PREMISE BROKEN: the replaced Object no longer wins on the retrieval "
        "legs, so the invariant test measures nothing: " + _page(rows))


def _order(rows: list[dict]) -> list[dict]:
    """The constraint itself, with no door and no graph around it."""
    import tortoise.ranking as ranking

    return ranking._superseded_below_successor([dict(r) for r in rows])


def test_a_name_carrier_holds_its_row_below_the_row_it_names():
    """The arm's positive case: one candidate row, mode moves.

    ⛔ The trailing row is LOAD-BEARING, not decoration: with the successor as the
    LAST row, "directly below its successor" and "moved to the end of the page"
    are the SAME sequence, so this test passed for a placement that sinks the row
    to the tail — the "ended sorts last" tier ``ranking.py:761-771`` built,
    measured and REJECTED because it pushes every replaced row to the bottom.
    Measured, at this head: against a stable-partition name-arm tail-placement
    mutant that keeps every resolution rule byte-identical, THIS case is green
    without the row and red with it — these two files go from 1 red to 2, the
    extra red being this one (``test_a_chain_of_NAME_carriers…`` catches that
    mutant either way). Page-wide sink counts are deliberately NOT quoted: they
    depend on the mutant's formulation (resolved-rows vs any-carrier, skip vs
    no-skip) and each gives a different total. The row after the successor is
    what tells a displacement from a re-sort HERE.
    """
    out = _order([
        {"id": "stale", "content": "the old claim", "superseded_by": "the new claim"},
        {"id": "impostor_other", "content": "unrelated"},
        {"id": "succ", "content": "the new claim"},
        {"id": "trailing", "content": "served after the successor"},
    ])
    assert [r["id"] for r in out] == ["impostor_other", "succ", "stale", "trailing"], out


def test_a_name_naming_TWO_rows_is_left_alone():
    """FAIL CLOSED: two addressable candidates ⇒ no move (a wrong move is worse)."""
    rows = [
        {"id": "stale", "content": "the old claim", "superseded_by": "ambiguous"},
        {"id": "a", "content": "ambiguous"},
        {"id": "b", "content": "ambiguous"},
    ]
    assert [r["id"] for r in _order(rows)] == ["stale", "a", "b"]


def test_a_name_shared_with_an_UNaddressable_row_is_ambiguous_too():
    """⛔ The count is over CANDIDATE rows, the map only over addressable ones.

    An id-less row is a documented real shape (`search_engine` mints `:Object`
    stubs with `MERGE (o:Object {name:$name})`), and `where` drops it. Counting
    over `by_name` alone would read this page as "one candidate", resolve the name
    to `b`, and move the replaced row below a row the corpus cannot pronounce on —
    the wrong-row move this rule exists to prevent.
    """
    rows = [
        {"id": "stale", "content": "the old claim", "superseded_by": "ambiguous"},
        {"id": "", "content": "ambiguous"},
        {"id": "b", "content": "ambiguous"},
    ]
    assert [r["id"] for r in _order(rows)] == ["stale", "", "b"]


def test_a_name_naming_a_row_that_is_not_served_is_left_alone():
    """NEGATIVE CONTROL — NO MUTANT FOUND, declared rather than sold as a guard.

    An absent name has no target row at all, so none of the arm's OWN rules can
    make this page move: arm-off, family-key-removed, uniqueness-removed,
    strip-removed and count-scope mutations all leave it green. (A fabricated
    default such as `else: succ_id = ids[-1]` does red it — that is not one of the
    rules, it is a different resolver.) It is here to pin the OUTCOME for a shape
    that is reachable — a successor one row past the page edge — and to keep the
    two ambiguity tests honest about what they add.
    """
    rows = [
        {"id": "stale", "content": "the old claim", "superseded_by": "absent"},
        {"id": "other", "content": "unrelated"},
    ]
    assert [r["id"] for r in _order(rows)] == ["stale", "other"]


def test_a_name_naming_an_UNaddressable_row_is_left_alone():
    """Two unaddressable shapes: an ID-LESS row, and a DUPLICATE-id pair.

    ⛔ WHAT REDS IT, measured rather than assumed: NO SINGLE EDIT does. The map
    filter (`ids[i] in where`) refuses the id-less row and the later
    `succ_id not in where` guard refuses the duplicate-id row, independently — so
    removing either one alone leaves this test green (and the second alone reds
    two sibling tests first). The mutant that DOES red it is the realistic
    refactor that drops the redundant guard PAIR (map filter + `where` check):
    measured 3 failed, this test among them, because the depth walk then indexes
    an id the map deliberately excluded.
    """
    idless = [
        {"id": "stale", "content": "the old claim", "superseded_by": "nameless"},
        {"id": "", "content": "nameless"},
    ]
    assert [r["id"] for r in _order(idless)] == ["stale", ""]
    duplicated = [
        {"id": "stale", "content": "the old claim", "superseded_by": "twin"},
        {"id": "dup", "content": "twin"},
        {"id": "dup", "content": "other"},
    ]
    assert [r["id"] for r in _order(duplicated)] == ["stale", "dup", "dup"]


def test_a_PADDED_successor_name_resolves_and_a_padding_collision_fails_closed():
    """The WRITE door strips the name; the PAGE serves it verbatim.

    `_supersede_entity` stores `str(n).strip()` while the entity fetch serves
    `content = n.name` and `_create_object` accepts a padded name unnormalised —
    so a verbatim comparison made the arm a silent no-op for a padded successor
    (measured before this fix: replaced Object still at index 0). Both sides are
    stripped; two names that differ only in padding then collapse onto ONE key and
    fail closed, which is the audit reader's own ruling.
    """
    rows = [
        {"id": "stale", "content": "the old claim", "superseded_by": "new claim"},
        {"id": "succ", "content": "new claim   "},
        {"id": "other", "content": "unrelated"},
    ]
    out = [r["id"] for r in _order(rows)]
    assert out.index("succ") < out.index("stale"), out
    # The same name in BOTH spellings is two candidates for one stripped key.
    rows.append({"id": "twice", "content": "new claim"})
    assert [r["id"] for r in _order(rows)] == ["stale", "succ", "other", "twice"]


def test_a_POINT_whose_prose_equals_the_name_is_not_the_successor():
    """FAMILY SCOPE: `_recall_state` serves ONE page merging Points and Objects.

    On that page `content` is a Point's PROSE as well as an Object's NAME, so an
    unscoped name map resolves to an unrelated Point whose text happens to be the
    name — `entity_type` is stamped on every row there, so the map must only
    accept the families whose carrier is a name.
    """
    rows = [
        {"id": "stale", "content": "the old claim",
         "superseded_by": "shared text", "entity_type": "object"},
        {"id": "p1", "content": "shared text", "entity_type": "point"},
    ]
    assert [r["id"] for r in _order(rows)] == ["stale", "p1"]
    # …and the same page WITH the Object successor served still moves.
    rows.append({"id": "succ", "content": "shared text", "entity_type": "object"})
    out = [r["id"] for r in _order(rows)]
    assert out.index("succ") < out.index("stale"), out


def test_a_row_that_names_itself_by_name_is_left_alone():
    """A behaviour pin for a newly reachable input — not part of the revert matrix.

    Even without the self-guard this cannot loop (a 1-cycle is absorbed by
    `_successor_depths`), so it asserts the OUTCOME the guard exists for: no crash,
    no move.
    """
    rows = [
        {"id": "s", "content": "self claim", "superseded_by": "self claim"},
        {"id": "o", "content": "other"},
    ]
    assert [r["id"] for r in _order(rows)] == ["s", "o"]


def test_a_chain_of_NAME_carriers_resolves_deepest_first():
    """`A ← B ← C` written in names must resolve to `C, B, A` — not a pair swap."""
    rows = [
        {"id": "A", "content": "claim A", "superseded_by": "claim B"},
        {"id": "B", "content": "claim B", "superseded_by": "claim C"},
        {"id": "C", "content": "claim C", "superseded_by": None},
        {"id": "N", "content": "neutral"},
    ]
    out = [r["id"] for r in _order(rows)]
    assert out.index("C") < out.index("B") < out.index("A"), out


def test_a_dict_carrier_is_decided_by_the_id_arm_unchanged():
    """R2: the Point shape still resolves by ID, and the name arm cannot touch it."""
    rows = [
        {"id": "p_old", "content": "old point",
         "superseded_by": {"id": "p_new", "content_snippet": "new point"}},
        {"id": "p_new", "content": "new point"},
        {"id": "unrelated", "content": "something else"},
    ]
    out = [r["id"] for r in _order(rows)]
    assert out.index("p_new") < out.index("p_old"), out


def test_a_name_and_a_dict_carrier_on_the_SAME_page_both_resolve():
    """The two arms are exclusive per row and compose on one page."""
    rows = [
        {"id": "p_old", "content": "old point",
         "superseded_by": {"id": "p_new", "content_snippet": "new point"}},
        {"id": "p_new", "content": "new point"},
        {"id": "o_old", "content": "old object", "superseded_by": "new object"},
        {"id": "o_new", "content": "new object"},
    ]
    out = [r["id"] for r in _order(rows)]
    assert out.index("p_new") < out.index("p_old"), out
    assert out.index("o_new") < out.index("o_old"), out


def test_a_name_never_resolves_ACROSS_families():
    """`_supersede_entity` refuses a cross-family successor, so a name cannot name one.

    The write door requires the successor to be a node of the SAME family ("a
    Subject cannot supersede an Object"), so an :Object's recorded name can never
    name a :Subject. Admitting both labels into ONE namespace would let a replaced
    Object be moved below a same-named Subject on any page that serves both, so the
    key is (family, name).

    ⚠️ THE PARENTHETICAL THAT USED TO CLOSE THAT SENTENCE — "subject rows carry no
    carrier at all on the search door" — was TRUE when the arm shipped and is now
    FALSE: the subject branch is decorated too (`sdk.py:49852`), so a Subject's
    carrier is a NAME resolved by this same page-local map. The key's justification
    no longer rests on the widening being inert; it rests on the write door's own
    refusal, which is what makes an :Object's name unable to name a :Subject in the
    first place. Left as a guard, not a latent-widening footnote.
    """
    rows = [
        {"id": "o1", "content": "old commitment", "superseded_by": "NordicFreight",
         "entity_type": "object"},
        {"id": "s1", "content": "NordicFreight", "entity_type": "subject"},
    ]
    assert [r["id"] for r in _order(rows)] == ["o1", "s1"]
    # …and the same name in the SAME family still resolves.
    rows.append({"id": "o2", "content": "NordicFreight", "entity_type": "object"})
    out = [r["id"] for r in _order(rows)]
    assert out.index("o2") < out.index("o1"), out


# ─────────────────────────────────────────────────────────────────────────────
# The SUBJECT arm: same carrier, and it was never even DECORATED (#14853)
# ─────────────────────────────────────────────────────────────────────────────
# `_supersede_entity` writes `status='superseded'` + `supersededBy=<NAME>` on a
# :Subject exactly as it does on an :Object (§4.2/§4.3), but the subject branch of
# the entity fetch returned `id, name, subjectKind` and nothing else — so a
# replaced Subject was served with NO status and NO successor, and the ordering
# constraint had no carrier to resolve. MEASURED on the subject door before the
# fix: "ColdPath Logistics" (superseded) at index 0 above its successor
# "ColdPath Nordic" at index 1, with `status=None` on BOTH rows.

SUBJECT_QUERY = "ColdPath Logistics partner"
SUBJECT_STALE = "ColdPath Logistics"
SUBJECT_SUCCESSOR = "ColdPath Nordic"


def _build_subject_pair(sdk: TortoiseSDK) -> tuple[str, str]:
    old = sdk._create_subject(SUBJECT_STALE)["id"]
    new = sdk._create_subject(SUBJECT_SUCCESSOR)["id"]
    res = sdk.supersede_knowledge(old, new)
    assert res.get("superseded") is True, res
    assert res.get("label") == "Subject", res
    return old, new


def test_the_replaced_subject_never_outranks_its_successor():
    sdk = _sdk()
    s, n = _build_subject_pair(sdk)

    rows = sdk.search_knowledge(SUBJECT_QUERY, entity_type="subject", limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served, f"the replaced Subject must still be SERVED: {_page(rows)}"
    assert n in served, f"its successor must be in the same page: {_page(rows)}"
    assert served.index(n) < served.index(s), (
        "a replaced Subject outranked the Subject that replaced it: " + _page(rows))
    # ADJACENCY, because this page cannot tell "below" from "last": the replaced
    # row is the tail of this fixture, so a tail-sinking placement would satisfy
    # the pair assertion above. The exact placement ("directly after the
    # successor", never "to the end of the page") is pinned at the function,
    # where a trailing row makes the two sequences distinguishable —
    # ``test_a_name_carrier_holds_its_row_below_the_row_it_names``.
    assert served.index(s) == served.index(n) + 1, (
        "the replaced Subject was moved further than directly below its "
        "successor: " + _page(rows))


def test_the_premise_a_replaced_subject_leads_without_the_constraint(_no_constraint):
    sdk = _sdk()
    s, n = _build_subject_pair(sdk)

    rows = sdk.search_knowledge(SUBJECT_QUERY, entity_type="subject", limit=8,
                                include_retracted=True)
    served = _ids(rows)
    assert s in served and n in served, _page(rows)
    assert served.index(s) < served.index(n), (
        "PREMISE BROKEN: the replaced Subject no longer wins on the retrieval "
        "legs, so the invariant test measures nothing: " + _page(rows))


def test_the_replaced_subject_SAYS_it_was_superseded_and_by_what():
    """AX (#10183): a stale row must never be served silently — status plus name.

    Before the decoration, BOTH rows on this page carried `status=None` and no
    successor: a caller could not tell the replaced Subject from its replacement
    even with the order right.
    """
    sdk = _sdk()
    s, n = _build_subject_pair(sdk)

    rows = sdk.search_knowledge(SUBJECT_QUERY, entity_type="subject", limit=8,
                                include_retracted=True)
    stale = next(r for r in rows if r["id"] == s)
    successor = next(r for r in rows if r["id"] == n)
    assert stale.get("status") == "superseded", stale
    # The carrier is the successor's NAME, stored verbatim (§4.2/§4.3).
    assert stale.get("superseded_by") == SUBJECT_SUCCESSOR, stale.get("superseded_by")
    assert successor.get("status") == "live", successor
    assert not successor.get("superseded_by"), successor


def test_a_BLANK_ONLY_carrier_or_name_is_inert():
    """A whitespace-only string is not a name, on EITHER side of the match.

    Stripping turns `"   "` into the empty key, and before this guard a
    whitespace-only CARRIER resolved to a whitespace-only-NAMED row (measured:
    `blank` moved above `stale`). Both halves are PRODUCT-REACHABLE, measured: a
    blank-NAMED row is creatable — `_create_object("   ")` is accepted — and so is
    a blank CARRIER, through the born-superseded CREATE door
    (`_refuse_bare_lifecycle_carrier` returns as soon as the status IS
    `superseded`, `sdk.py:6359`, and never looks at the carrier). SCOPED TO THE
    STATUS-CARRIER AXIS: the CREATE door DOES have a successor-naming check on the
    `goalState` axis — `_create_entity` → `_sanitize_props` (`sdk.py:54508`) →
    `_refuse_inconsistent_goal_ending` (`sdk.py:9546`) → `_goal_successor_named`
    (`sdk.py:6893`), pinned on the CREATE door by
    `tests/test_13035_goal_ending_consistency.py:1477`. The `status`-carrier has
    none there, and `sdk.py:54520-54522` says so outright ("a born-superseded
    create that names the status stays writable"); `sdk.py:6528-6531` records the
    consequence. `_supersede_entity` (`sdk.py:26058`, refusing at
    `sdk.py:26241-26251`) refuses an empty stripped name on ITS door, and the
    UPDATE door's check is `_assert_supersession_names_a_successor`
    (`sdk.py:55314`) — but neither is the create door. The arm's contract is still
    that a name nobody can pronounce on is inert, and an empty key is the one key
    every WHITESPACE-ONLY name collapses onto (a padded-but-non-blank name strips
    to its content and is unaffected).

    ⛔ THE GUARDS ARE A PAIR, measured: removing either side alone leaves 70/70
    green across THIS file and `test_14721_superseded_never_outranks.py`, because
    an EMPTY-KEY match needs BOTH a blank carrier AND a blank-named candidate —
    each guard alone still blocks it — while removing both reds this test and
    nothing else. Declared here so the pair reads as the deliberate
    belt-and-braces it is, not as two independently load-bearing rules.

    ⛔ THIS TEST CARRIES EXACTLY ONE ASSERTION, ON PURPOSE. A candidate-side
    guard has no witness of its own: the only page that can distinguish it is the
    page above, and only with the carrier guard also removed. A second assertion
    over a "real name beside a blank row" was tried and DELETED — it was green
    with either guard present and with both removed, because such a carrier names
    a row the page does not carry and the lookup misses on key equality before a
    guard can matter. Assertions that cannot vary under a mutation are dead weight
    that reads as coverage (agent-infra#3442 rule 3), so it is gone rather than
    declared.
    """
    blank_carrier = [
        {"id": "stale", "content": "old claim", "superseded_by": "   "},
        {"id": "blank", "content": "   "},
        {"id": "other", "content": "unrelated"},
    ]
    assert [r["id"] for r in _order(blank_carrier)] == ["stale", "blank", "other"]
