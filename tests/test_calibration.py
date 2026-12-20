"""Tests for EP calibration pipeline — Issue #7478.

Runs on the embedded falkordblite fixture (no Docker needed, AGENTS.md) —
migrated in #398; the stale live-FalkorDB skip probe was removed as part of
#344 so the fail-closed default-flip tests actually execute.
"""
import os  # noqa: I001
import shutil
import uuid

import pytest
from tortoise.sdk import TortoiseSDK
from tortoise.sdk import BASELINE_SOURCE_INHERITED
from tortoise.source_credibility import AUTHOR_ASSERTION_WEAK_PC
from tortoise.exceptions import CalibrationError
from tortoise.exceptions import UnaddressableClaimError
from tortoise.ep import TortoiseEP
from tortoise.live import direction_flows


@pytest.fixture
def sdk():
    """Fresh embedded TortoiseSDK on an isolated file DB (no Docker needed).

    Uses the ``TortoiseSDK(db_path)`` embedded pattern (issue #398 Task 3 —
    migrated from the Docker-bound fixture so the calibration suite runs with
    falkordblite, per AGENTS.md "no Docker needed").
    """
    import tempfile
    db_path = os.path.join(tempfile.mkdtemp(prefix="tt_calib_"), "test.db")
    s = TortoiseSDK(db_path)
    yield s
    s.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


# ── Pipeline E2E ────────────────────────────────────────────────

def test_calibration_pipeline_e2e(sdk):
    """End-to-end: Source → Points → calibrate_summary → EP passes."""
    src_url = "https://doi.org/10.1234/systematic-review"
    # Create Point with extractedFrom — this creates a Source node
    p1 = sdk._create_point("statement", "X causes Y",
                          credibility="gold", extractedFrom=src_url)
    p2 = sdk._create_point("statement", "Y prevents Z",
                          extractedFrom=src_url)
    # Set credibilityTier on the Source so p2 inherits it
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (s:Source {url: $url}) SET s.credibilityTier = 'T1'",
        params={"url": src_url}
    )
    
    # Link them
    sdk._create_operator("IMPL", p1["id"], [p2["id"]])
    
    # calibrate_summary shows calibrated
    summary = sdk._calibrate_summary()
    calibrated_ids = {item["id"] for item in summary if item["calibrated"]}
    assert p1["id"] in calibrated_ids  # explicit credibility="gold"
    # p2 not yet calibrated — source inheritance happens inside compute_confidence
    
    # EP with gate passes
    result = sdk._compute_confidence(require_calibration=True)
    assert result["converged"] is True


# ── require_calibration gate ────────────────────────────────────

def test_require_calibration_raises(sdk):
    """require_calibration=True on uncalibrated LIVE graph raises CalibrationError.

    #780/PR #1212: draft points are excluded from EP (factor extraction +
    propagation), so the gate only guards live evidence — drafts must be
    promoted (create_operator / update_point draft→live) before the
    fail-closed gate applies to them.
    """
    sdk._create_point("statement", "Uncalibrated claim", status="live")
    sdk._create_point("statement", "Another uncalibrated", status="live")
    
    with pytest.raises(CalibrationError, match="uncalibrated"):
        sdk._compute_confidence(require_calibration=True)


def test_require_calibration_partial(sdk):
    """One calibrated, one live-uncalibrated → still raises."""
    p1 = sdk._create_point("statement", "Calibrated", credibility="gold")
    # Live uncalibrated point — a DRAFT would be excluded from the gate
    # (#780/PR #1212); since #1088 a no-status create is LIVE, so the live
    # status is stated explicitly here.
    sdk._create_point("statement", "Not calibrated", status="live")
    
    sdk._create_operator("IMPL", p1["id"], [sdk._create_point("statement", "target")["id"]])
    
    with pytest.raises(CalibrationError):
        sdk._compute_confidence(require_calibration=True)


def test_require_calibration_default(sdk):
    """Default require_calibration=True is fail-closed (#344).

    A genuinely uncalibrated graph (no credibility → baseline_set=false)
    must raise CalibrationError under the default instead of silently
    running EP on topology alone; a calibrated graph succeeds.
    """
    # Uncalibrated LIVE graph → fail-closed under the flipped default.
    sdk._create_point("statement", "Uncalibrated claim", status="live")
    with pytest.raises(CalibrationError, match="calibrate_summary"):
        sdk._compute_confidence()  # default True

    # Companion: a calibrated graph succeeds under the default. The gate is
    # graph-wide, so this needs a fresh graph (the uncalibrated point above
    # would still trip it).
    import tempfile
    s2 = TortoiseSDK(os.path.join(tempfile.mkdtemp(prefix="tt_calib_"), "test.db"))
    try:
        p1 = s2._create_point("statement", "Calibrated claim", credibility="gold")
        p2 = s2._create_point("statement", "Related claim", credibility="gold")
        s2._create_operator("IMPL", p1["id"], [p2["id"]])
        result = s2._compute_confidence()  # default True, graph is calibrated
        assert result["converged"] is True
    finally:
        s2.close()


def test_require_calibration_ignores_drafts(sdk):
    """Draft evidence points do NOT trip the fail-closed gate (#780, PR #1212).

    Draft is EXPLICIT since #1088 — a no-status create_point is LIVE — and
    drafts are excluded from factor extraction + EP propagation
    (include_draft=False). A graph whose only uncalibrated points are drafts
    must not demand calibration of points EP will never use — the gate guards
    live evidence only.
    """
    sdk._create_point("statement", "Draft staging claim", status="draft")
    sdk._create_point("statement", "Another draft", status="draft")
    # Draft-only graph → gate passes (nothing live to calibrate); EP finds
    # no live factors and returns a no-op result instead of raising.
    result = sdk._compute_confidence(require_calibration=True)
    assert result.get("diagnostic") == "no_factors"

    # Mixed: one live uncalibrated point still fails closed.
    import tempfile
    s2 = TortoiseSDK(os.path.join(tempfile.mkdtemp(prefix="tt_calib_"), "test.db"))
    try:
        s2._create_point("statement", "Draft staging claim", status="draft")
        s2._create_point("statement", "Live uncalibrated", status="live")
        with pytest.raises(CalibrationError, match="uncalibrated"):
            s2._compute_confidence(require_calibration=True)
    finally:
        s2.close()


# ── calibrate_summary ───────────────────────────────────────────

def test_calibrate_summary_empty(sdk):
    """Empty graph returns empty list."""
    summary = sdk._calibrate_summary()
    assert isinstance(summary, list)


def test_calibrate_summary_source_hint(sdk):
    """Uncalibrated Point with Source → suggestion mentions Source."""
    # Create a Source node via _link_source (creates Source + extractedFrom edge)
    src_url = "https://example.com/blog-post"
    p = sdk._create_point("statement", "Claim from blog", extractedFrom=src_url)  # noqa: F841
    
    summary = sdk._calibrate_summary()
    uncal = [s for s in summary if not s["calibrated"]]
    assert len(uncal) >= 1
    # The suggestion should mention Source since the Point has an extractedFrom edge
    assert "Source" in str(uncal[0].get("suggestion", ""))


# ── create_point credibility ────────────────────────────────────

def test_create_point_credibility(sdk):
    """credibility='gold' stamps the WEAK authored-assertion body, not T0.

    CHANGED ASSERTION (pre-existing, main): this used to pin gold -> Beta(10,1).
    The #398 owner ruling (2026-10-12) supersedes that: the declared word is a
    LABEL, not the claim's strength, and an authored unsourced assertion is ONE
    evidence body at the weakest registered weight. A weak refutation must be
    able to move it — a 10:1 self-declared prior could not (0.9091 -> 0.8992).
    """
    p = sdk._create_point("statement", "Gold tier claim", credibility="gold")
    point = sdk._get_point(p["id"])
    assert point.get("ep_alpha") == pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC)
    assert point.get("ep_beta") == 1
    assert point.get("baseline_set") is True
    assert point.get("credibility") == "T0"  # the word, kept as a label


def test_create_point_dedup_no_overwrite(sdk):
    """Dedup doesn't overwrite existing baseline."""
    p1 = sdk._create_point("statement", "X", credibility="gold", dedup=True)
    # Same content, different credibility — dedup returns existing
    p2 = sdk._create_point("statement", "X", credibility="unverified", dedup=True)
    assert p1["id"] == p2["id"]
    point = sdk._get_point(p1["id"])
    # original authored-assertion body preserved (same weak body for every word,
    # so this asserts the marker/label rather than a word-specific number)
    assert point.get("ep_alpha") == pytest.approx(1.0 + AUTHOR_ASSERTION_WEAK_PC)
    assert point.get("credibility") == "T0"


def test_create_point_no_credibility(sdk):
    """Omit credibility → Beta(1,1), baseline_set=false."""
    p = sdk._create_point("statement", "No credibility set")
    point = sdk._get_point(p["id"])
    # baseline_set should be false/missing
    assert point.get("baseline_set") in (None, False)


# ── set_point_baseline persistence ──────────────────────────────

def test_set_baseline_persistence(sdk):
    """Baseline survives graph round-trip (persisted to node)."""
    p = sdk._create_point("statement", "Will be baselined")
    sdk._set_point_baseline(p["id"], 8, 2)
    point = sdk._get_point(p["id"])
    assert point.get("ep_alpha") == 8
    assert point.get("ep_beta") == 2
    assert point.get("baseline_set") is True


# ── Source inheritance ──────────────────────────────────────────

def test_source_inheritance(sdk):
    """Source T1 → Point gets Beta(5,1) via inheritance (validated model)."""
    # Create Point with extractedFrom — this creates a Source node
    p = sdk._create_point("statement", "Inherited claim", 
                         extractedFrom="https://doi.org/10.1234/peer-reviewed")
    proj = sdk._get_proj()
    # Set credibilityTier on the auto-created Source
    proj.g.query(
        "MATCH (s:Source {url: $url}) SET s.credibilityTier = 'T1'",
        params={"url": "https://doi.org/10.1234/peer-reviewed"}
    )
    
    sdk._apply_source_inheritance(recency_decay=1.0)
    point = sdk._get_point(p["id"])
    # T1 = (5, 1) per docs/ep-source-credibility-experiment.md §1.1 (stale (8,2) removed)
    assert point.get("ep_alpha") == 5
    assert point.get("ep_beta") == 1
    assert point.get("baseline_set") is True
    assert point.get("baseline_source") == BASELINE_SOURCE_INHERITED


def test_source_inheritance_multi_source(sdk):
    """Point with Sources T1 and T3 → log-scale aggregated prior (#398).

    pc = T1: 4.0 * log2(2) + T3: 1.0 * log2(2) = 5.0 → Beta(6, 1).
    Replaces the old highest-tier-wins behavior (T1 alone → Beta(5,1)).
    """
    url1 = "https://doi.org/10.1234/peer-reviewed"
    url2 = "https://example.com/anecdotal"
    
    # Create Point with both Sources via _link_source
    p = sdk._create_point("statement", "Multi-source claim")
    proj = sdk._get_proj()
    proj._link_source(p["id"], url1)
    proj._link_source(p["id"], url2)
    
    # Set credibilityTiers on the auto-created Sources
    proj.g.query(
        "MATCH (s:Source {url: $url}) SET s.credibilityTier = 'T1'",
        params={"url": url1}
    )
    proj.g.query(
        "MATCH (s:Source {url: $url}) SET s.credibilityTier = 'T3'",
        params={"url": url2}
    )
    
    sdk._apply_source_inheritance(recency_decay=1.0)
    point = sdk._get_point(p["id"])
    assert point.get("ep_alpha") == 6  # log-scale aggregation: 1 + 4*1 + 1*1
    assert point.get("ep_beta") == 1
    assert point.get("baseline_source") == BASELINE_SOURCE_INHERITED


# ── baseline_set flag ───────────────────────────────────────────

def test_baseline_set_flag(sdk):
    """credibility → baseline_set=true, omit → baseline_set=false."""
    p1 = sdk._create_point("statement", "With credibility", credibility="high")
    p2 = sdk._create_point("statement", "Without credibility")
    
    assert sdk._get_point(p1["id"]).get("baseline_set") is True
    assert sdk._get_point(p2["id"]).get("baseline_set") in (None, False)


# ── Non-evidence kinds don't block gate ─────────────────────────

def test_non_evidence_kinds_ignored_by_gate(sdk):
    """Diary/checkpoint points with no baseline shouldn't block EP."""
    sdk._create_point("diary", "Today's note")
    p = sdk._create_point("statement", "A claim", credibility="medium")  # noqa: F841
    
    # Gate should pass — diary is not an evidence kind
    result = sdk._compute_confidence(require_calibration=True)
    assert result["converged"] is True


# ── #1157: un-gated EP surfaces (dream / get_confidence) ────────

def test_dream_require_calibration_raises(sdk):
    """dream(require_calibration=True) on uncalibrated graph raises
    CalibrationError BEFORE any EP write (#1157)."""
    # Since #1088 a no-status create_point is LIVE, and a DRAFT is excluded
    # from the #1157 gate (#780/PR #1212), so the point must be explicitly
    # live for the gate to see it.
    sdk._create_point("statement", "Uncalibrated claim", status="live")

    with pytest.raises(CalibrationError, match="dream.*uncalibrated"):  # noqa: RUF043
        sdk._dream(require_calibration=True)


def test_dream_gated_passes_when_calibrated(sdk):
    """dream(require_calibration=True) runs on a calibrated graph."""
    p = sdk._create_point("statement", "Calibrated", credibility="gold")
    sdk._create_operator("IMPL", p["id"],
                        [sdk._create_point("statement", "target",
                                          credibility="gold")["id"]])

    # Mark dirty so the dream path actually runs EP work
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (n:Point) WHERE n.is_operator = false SET n.confidence = 0.4")
    sdk._dirty_roots.update(
        r[0] for r in proj.g.query(
            "MATCH (n:Point) WHERE n.is_operator = false RETURN n.id").result_set)

    result = sdk._dream(dirty_only=True, require_calibration=True)
    assert result["converged"] is True


def test_get_confidence_require_calibration_raises(sdk):
    """get_confidence(require_calibration=True) on uncalibrated graph raises
    CalibrationError (#1157) — the per-claim read is an EP surface."""
    p = sdk._create_point("statement", "Uncalibrated claim", status="live")

    with pytest.raises(CalibrationError, match="get_confidence.*uncalibrated"):  # noqa: RUF043
        sdk._get_confidence(p["id"], require_calibration=True)


def test_ep_require_calibration_env_default(sdk, monkeypatch):
    """TORTOISE_EP_REQUIRE_CALIBRATION=1 flips the shared default for the
    #1157 surfaces (dream, get_confidence) — the #344 flip semantics applied
    to the once-un-gated surfaces, one knob for the #7478 target. The
    explicit compute_confidence surface keeps its own (still-False) default;
    #344 flips it separately."""
    monkeypatch.setenv("TORTOISE_EP_REQUIRE_CALIBRATION", "1")
    p = sdk._create_point("statement", "Uncalibrated claim", status="live")

    # #1157 surfaces refuse by default (no explicit arg)
    with pytest.raises(CalibrationError, match="dream"):
        sdk._dream()
    with pytest.raises(CalibrationError, match="get_confidence"):
        sdk._get_confidence(p["id"])

    # Explicit False is still the documented escape hatch on dream
    result = sdk._dream(require_calibration=False)
    assert result["converged"] is True


# ── #7739: the gate is scoped to the run's selection ────────────
#
# One uncalibrated point ANYWHERE used to freeze every caller because the
# gate was graph-wide. The gate must instead be evaluated against the SAME
# selection the run consumes, and only for points EP can actually consume
# (not draft AND not terminal, EP's ``_live_only`` set).

def _anchored_subgraph(sdk, *, calibrated_target=True):
    """Anchor A <-(op)- target B, both live; B calibrated unless told not to."""
    p1 = sdk._create_point("statement", "Anchor A", credibility="gold",
                          status="live")
    p2 = sdk._create_point(
        "statement", "Target B",
        credibility="gold" if calibrated_target else None,
        status="live")
    op = sdk._create_operator("IMPL", p1["id"], [p2["id"]])
    return p1, p2, op


def test_foreign_uncalibrated_point_does_not_block_anchored_run(sdk):
    """#7739 (required): an uncalibrated point OUTSIDE the selection is not a blocker.

    The anchored subgraph is fully calibrated; the foreign live point is
    reachable from NOTHING. Before #7739 the whole-graph gate raised for
    this caller; now it runs the selection it was asked for.
    """
    p1, _p2, _op = _anchored_subgraph(sdk)
    sdk._create_point("statement", "Foreign uncalibrated", status="live")

    result = sdk._compute_confidence(anchors=[p1["id"]],
                                    require_calibration=True)
    assert result["converged"] is True
    assert p1["id"] in result["confidences"]


def test_uncalibrated_point_inside_selection_still_blocks(sdk):
    """#7739 (required): the guard is NOT weakened — an in-scope point raises.

    Target B is a factor participant of the selected operator and is
    uncalibrated, so the gate must still fail closed (#7478/#1157);
    ``require_calibration=False`` remains the only bypass.
    """
    p1, p2, _op = _anchored_subgraph(sdk, calibrated_target=False)

    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[p1["id"]], require_calibration=True)
    assert p2["id"] in str(exc.value)

    # The explicit opt-out is untouched.
    result = sdk._compute_confidence(anchors=[p1["id"]],
                                    require_calibration=False)
    assert result["converged"] is True


def test_uncalibrated_point_beyond_the_selected_operators_still_blocks(sdk):
    """#7739: an uncalibrated point the RUN reaches still raises.

    The gate is scoped to the run's consumed set, not merely to the selected
    operators' immediate endpoints. ``ep.run`` re-expands ``max_hops`` from
    the selection's seeds, so an anchored ``max_hops=1`` run on
    A-op1-B-op2-C consumes C — C is an endpoint of no SELECTED operator — and
    an uncalibrated C must still fail closed. Deriving the scope from
    ``_select_subgraph``'s operators alone misses C; this test pins the exact
    scope, so it fails if the gate is narrowed to those endpoints.
    """
    a = sdk._create_point("statement", "A", credibility="gold", status="live")
    b = sdk._create_point("statement", "B", credibility="gold", status="live")
    c = sdk._create_point("statement", "C", status="live")  # uncalibrated
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    sdk._create_operator("IMPL", b["id"], [c["id"]])

    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[a["id"]], max_hops=1,
                               require_calibration=True)
    assert c["id"] in str(exc.value)


def test_terminal_uncalibrated_point_does_not_block(sdk):
    """#7739: a TERMINAL point is never an EP blocker (whole-graph surfaces too).

    EP's live set is ``_live_only`` = not draft AND NOT terminal, so a
    superseded/retracted/outdated point is one EP will never consume.
    Pre-#7739 only drafts were excused, so an uncalibrated ``superseded``
    point froze every caller (the measured ``1a10706a0-1884perSuite``).

    Since #7739 the no-arg path is SCOPED (dirty roots and their closure), and
    the run's own consumed set already strips a terminal point — so what this
    test pins is that a dead point never reaches the caller as a blocker, not
    the ``_live_only`` clause itself. #9063 moved that clause from the audit
    summary's Python mirror into the gate's own Cypher predicate; the clause is
    pinned directly by ``test_legacy_draft_and_terminal_points_do_not_block``
    and ``test_require_calibration_ignores_drafts``.
    """
    sdk._create_point("statement", "Live calibrated", credibility="gold",
                     status="live")
    sdk._create_point("statement", "Dead uncalibrated", status="superseded")

    result = sdk._compute_confidence(require_calibration=True)
    assert isinstance(result, dict)


def test_outdated_flag_point_does_not_block(sdk):
    """#7739: the legacy ``outdated=true`` flag is terminal too.

    ``invalidate_point`` sets the flag WITHOUT touching status, so status-only
    terminal detection would keep a dead point as a whole-graph blocker. The
    no-arg run is scoped (#7739) and ``invalidate_point`` clears the dirty flag,
    so the caller-visible outcome alone would stay green with or without the
    ``outdated`` half — the whole-graph query is asserted directly below, and
    that list is empty ONLY because of the flag (measured).
    """
    sdk._create_point("statement", "Live calibrated", credibility="gold",
                     status="live")
    dead = sdk._create_point("statement", "Flagged uncalibrated",
                            status="live")
    corrector = sdk._create_point("statement", "Corrector", credibility="gold",
                                 status="live")
    sdk._invalidate_point(dead["id"], corrector["id"])
    assert sdk._get_point(dead["id"])["outdated"] is True

    assert dead["id"] not in sdk._uncalibrated_ep_participants(None)
    result = sdk._compute_confidence(require_calibration=True)
    assert isinstance(result, dict)


def _make_foreign(sdk, point_id):
    """Make a point look like one another lane left behind (#7739).

    It stays in the graph — and therefore in ``calibrate_summary()`` — but is
    NOT a dirty root: the ``ep_dirty`` flag is cleared in the graph and the
    in-memory hot set drops it. That is the measured state of the #7739
    blockers: they are live, uncalibrated, and (mostly) not pending work for
    the caller whose run they used to freeze.
    """
    sdk._dirty_roots.discard(point_id)
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.ep_dirty = null",
        params={"id": point_id})


def test_no_arg_gate_scopes_to_the_dirty_roots(sdk):
    """#7739: a FOREIGN uncalibrated point no longer freezes the no-arg run.

    The no-arg path's selection IS the dirty roots and their closure, so the
    gate is evaluated against exactly that. A point outside it — not a dirty
    root, reachable from nothing here — must not raise, exactly as the
    anchored path already behaves. Pre-#7739 this path kept the whole-graph
    posture and the caller was frozen.
    """
    a, _b, _op = _anchored_subgraph(sdk)  # my own calibrated dirty roots
    foreign = sdk._create_point("statement", "Foreign uncalibrated",
                               status="live")
    _make_foreign(sdk, foreign["id"])

    result = sdk._compute_confidence(require_calibration=True)
    assert a["id"] in result["confidences"]


def test_no_arg_gate_still_raises_for_an_uncalibrated_dirty_root(sdk):
    """#7739: the guard is NOT weakened on the no-arg path.

    A dirty root is a point this run was explicitly asked to recompute, so it
    stays in the gate's scope: narrowing the scope never excuses the run's
    own seed. ``require_calibration=False`` remains the only bypass.
    """
    sdk._create_point("statement", "Uncalibrated root", status="live")

    with pytest.raises(CalibrationError, match="uncalibrated"):
        sdk._compute_confidence(require_calibration=True)

    # The documented opt-out is untouched, and it does not gate.
    assert isinstance(
        sdk._compute_confidence(require_calibration=False), dict)


def test_dream_local_scopes_to_the_dirty_roots(sdk):
    """#7739: a LOCAL dream is scoped to the roots it seeds.

    ``dream(dirty_only=True, mode="local")`` is the write-drain path; a
    foreign uncalibrated point must not refuse the drain.
    """
    _anchored_subgraph(sdk)
    foreign = sdk._create_point("statement", "Foreign uncalibrated",
                               status="live")
    _make_foreign(sdk, foreign["id"])

    result = sdk._dream(dirty_only=True, mode="local",
                       require_calibration=True)
    assert result["mode"] == "local"


def test_dream_local_still_raises_for_an_uncalibrated_root(sdk):
    """#7739: a local dream still fails closed on its own uncalibrated root."""
    sdk._create_point("statement", "Uncalibrated root", status="live")

    with pytest.raises(CalibrationError, match=r"dream.*uncalibrated"):
        sdk._dream(dirty_only=True, mode="local", require_calibration=True)


def test_dream_local_gate_covers_the_passs_reexpansion(sdk):
    """#7739: the LOCAL dream's scope is the SEED SET the pass runs, not the
    roots' own closure.

    ``Dreamer.dream`` selects operators within ``max_hops`` of the roots and
    ``ep.run`` then re-expands ``max_hops`` from THOSE seeds, so the pass
    consumes claims OUTSIDE the roots' own closure — measured on a plain
    operator chain at ``max_hops=3``: consumed reaches hop 6 while the roots'
    closure stops at hop 5, and at ``max_hops=4`` two hops. A gate scoped to
    the roots' closure therefore lets an uncalibrated point inside the pass's
    REAL consumed set run ungated, which is the #7478 defect the gate exists
    to prevent. The gate is evaluated on the seed ids the pass hands to
    ``ep.run`` (``Dreamer.dream(before_run=...)``), so the two cannot drift.
    """
    # Chain of 7 claims; hops 1-6 calibrated, hop 6 UNcalibrated. Only hop 0
    # is a dirty root, so the remaining points look like another lane's work.
    chain = []
    for i in range(7):
        chain.append(sdk._create_point(
            "statement", f"hop {i}", status="live",
            credibility="gold" if i < 6 else None))
    for i in range(len(chain) - 1):
        sdk._create_operator("IMPL", chain[i]["id"], [chain[i + 1]["id"]])
    for p in chain[1:]:
        _make_foreign(sdk, p["id"])

    target = chain[6]
    # Precondition of the test: the re-expanded point is OUTSIDE the roots'
    # own closure. If this ever stops holding the test is vacuous, so pin it.
    assert target["id"] not in sdk._ep_run_scope([chain[0]["id"]], 3)

    with pytest.raises(CalibrationError, match="dream") as exc:
        sdk._dream(dirty_only=True, mode="local", max_hops=3,
                  require_calibration=True)
    assert target["id"] in str(exc.value), (
        "the gate must fail closed on a point the pass consumes")

    # …and the pass really does consume it — this is the write the gate is
    # protecting, so the scope above is not merely conservative.
    sdk._dream(dirty_only=True, mode="local", max_hops=3,
              require_calibration=False)
    assert target["id"] in sdk._get_ep()._last_affected


def test_dream_whole_graph_modes_keep_whole_graph_scope(sdk):
    """#7739 boundary, pinned deliberately: ``full`` and ``stale-first`` stay
    whole-graph.

    ``full`` is whole-graph by contract. A ``stale-first`` window is SELECTED
    inside the pass (``Dreamer.dream_window``: staleness ranking ∪ dirty
    roots, and a never-dreamed graph degenerates to the whole graph), so
    scoping it at the gate would require a second copy of the scheduler's
    window derivation — exactly the gate/run drift #7739 exists to remove.
    A foreign uncalibrated point therefore still refuses both modes. This is
    a stated boundary, not an oversight.
    """
    _anchored_subgraph(sdk)
    foreign = sdk._create_point("statement", "Foreign uncalibrated",
                               status="live")
    _make_foreign(sdk, foreign["id"])

    for mode in ("full", "stale-first"):
        with pytest.raises(CalibrationError, match="dream"):
            sdk._dream(mode=mode, require_calibration=True)


def test_get_confidence_scopes_to_the_claim(sdk):
    """#7739: a per-claim read is gated on the claim it reads — and ONLY on it.

    ``get_confidence`` puts exactly one claim in a natural parameter
    (``ep.compute_confidence`` reads that node), so a foreign point must not
    freeze the read even when it is CONNECTED to the claim through a factor
    the read never evaluates. That connected case is the discriminating one:
    an isolated foreign point is outside every closure, so it would pass even
    with a neighbourhood-wide scope. An uncalibrated CLAIM still raises (the
    guard is kept; only its scope narrows), and a dirty claim still gets its
    lazy dream gated on the pass's own seeds.
    """
    mine = sdk._create_point("statement", "Mine calibrated",
                            credibility="gold", status="live")
    foreign = sdk._create_point("statement", "Foreign uncalibrated",
                               status="live")
    sdk._create_operator("IMPL", mine["id"], [foreign["id"]])
    # The claim is clean (no lazy dream) and the foreign point is not a dirty
    # root: the read must answer from the claim's own params.
    _make_foreign(sdk, foreign["id"])
    _make_foreign(sdk, mine["id"])

    result = sdk._get_confidence(mine["id"], require_calibration=True)
    assert "mean" in result

    uncal = sdk._create_point("statement", "Uncalibrated claim",
                             status="live")
    with pytest.raises(CalibrationError,
                       match=r"get_confidence.*uncalibrated"):
        sdk._get_confidence(uncal["id"], require_calibration=True)


def test_get_confidence_dirty_claim_still_gates_its_dream(sdk):
    """#7739: a DIRTY claim's lazy dream is still gated on what it consumes.

    Narrowing the read's own scope must not become a hole in the write path:
    when the claim is a dirty root, ``get_confidence`` dreams, and that pass
    consumes the connected uncalibrated point — so it must refuse, naming it.
    """
    mine = sdk._create_point("statement", "Mine calibrated",
                            credibility="gold", status="live")
    foreign = sdk._create_point("statement", "Foreign uncalibrated",
                               status="live")
    sdk._create_operator("IMPL", mine["id"], [foreign["id"]])
    assert mine["id"] in sdk._dirty_roots

    with pytest.raises(CalibrationError, match="dream") as exc:
        sdk._get_confidence(mine["id"], require_calibration=True)
    assert foreign["id"] in str(exc.value)


# ── #9063: the gate's universe is EP's participant set, not the audit's ──
#
# The gate used to intersect ``calibrate_summary()``'s rows, so every filter
# that belongs to the human AUDIT surface (a bare ``n.is_operator = false``, the
# ``pointKind <> 'assessment'`` source-assessment exclusion) silently became a
# blind spot in the gate. The audit keeps its own selection (it is a guidance
# surface, not the gate), but its non-operator predicate is now the GATE's —
# absence-or-false with NO ``op_type`` conjunct (EP's factor-input arm applies
# this same absence-or-false predicate since #9269, so the hybrid —
# ``is_operator = false`` WITH ``op_type`` — and the legacy property-ABSENT
# point pass on BOTH sides and stay participants; the ``op_type``-bearing
# OPERATOR, ``is_operator = true``, is a participant on NEITHER side), so the
# guidance the error message points at lists every node the gate names.
# MEASURED before the fix (this suite's fixture, a ``credibility="gold"``
# anchor): a legacy evidence Point whose ``is_operator`` property is ABSENT — a
# shape EP's own participant predicate ADMITS (ep.py, the #3139/#3154 legacy
# shape) — was consumed by the run and STAMPED with a posterior (confidence
# 0.508845603290434, ep_alpha 1.28695089612927) while
# ``compute_confidence(require_calibration=True)`` returned normally. These
# tests pin the universe on EP's predicate instead.
#
# NOT closed here, deliberately — both are the SAME owner question ("which
# node kinds must carry a prior?", #9063 belief model):
#   * :Subject/:Object/:Event participants. EP propagates confidence across the
#     four epistemic labels (#7813 ruling, #7853), but an entity cannot be
#     calibrated at all today (``set_point_baseline`` writes :Point), so gating
#     them would be a gate that can never be satisfied. The constant
#     ``sdk._CALIBRATION_GATED_LABELS`` is where that answer lands.
#   * NON-EVIDENCE Point kinds, including the ``pointKind='assessment'`` record
#     the shipped ``assess_source`` writes (#398). They are EP-consumable and
#     carry no prior, so EP can stamp them — but demanding a prior of a
#     source-reliability record is a belief-model change, not a bug fix; the
#     constant ``sdk._CALIBRATION_EVIDENCE_KINDS`` is where that lands.
# What IS pinned: the writer no longer lies about the entity class.

def _make_legacy_point(sdk, content, **props):
    """An evidence Point with ``is_operator`` ABSENT (legacy graph shape).

    Every writer today stamps ``is_operator``; graphs written before #3139/
    #3154 do not, and EP admits them on purpose — which is why the gate must
    see them too.
    """
    p = sdk._create_point("statement", content, **props)
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) REMOVE n.is_operator", params={"id": p["id"]})
    absent = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.is_operator, "
        "EXISTS(n.is_operator)", params={"id": p["id"]}).result_set
    assert absent == [[None, False]], absent
    return p


def test_legacy_point_with_absent_is_operator_is_gated(sdk):
    """#9063 (the measured hole): EP consumes it, so the gate must see it.

    ``create_operator`` accepts the legacy target, EP propagates into it and
    writes ``n.confidence`` — an uncalibrated EP run stamping a belief
    (#7478). Pre-fix this returned normally because the audit summary's
    ``n.is_operator = false`` matches ZERO rows on a property-ABSENT node.
    """
    anchor = sdk._create_point("statement", "Anchor", credibility="gold",
                              status="live")
    legacy = _make_legacy_point(sdk, "Legacy target", status="live")
    sdk._create_operator("IMPL", anchor["id"], [legacy["id"]])

    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[anchor["id"]],
                               require_calibration=True)
    assert legacy["id"] in str(exc.value)

    # Not stamped: the refusal happens BEFORE ep.run() (#344 fail-closed).
    stamped = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.confidence", 
        params={"id": legacy["id"]}).result_set
    assert stamped[0][0] is None

    # The documented opt-out still runs, and shows the stamp the gate blocked.
    sdk._compute_confidence(anchors=[anchor["id"]], require_calibration=False)
    assert sdk._get_point(legacy["id"])["confidence"] is not None


def test_guidance_the_error_offers_lists_the_point_it_named(sdk):
    """#9063: following the error's own advice is not an empty page.

    ``_ensure_calibrated`` names the offending ids and says "Run
    calibrate_summary() for full guidance". That audit filtered with the bare
    ``n.is_operator = false``, which matches ZERO rows on the legacy
    property-ABSENT Point the gate now names — so the ONE remedy the message
    offered listed nothing for exactly the class #9063 closes. The audit now
    reads the same canonical non-operator predicate as the gate.
    """
    legacy = _make_legacy_point(sdk, "Legacy needing guidance", status="live")

    with pytest.raises(CalibrationError, match="calibrate_summary") as exc:
        sdk._compute_confidence(require_calibration=True)
    assert legacy["id"] in str(exc.value)

    rows = {row["id"]: row for row in sdk._calibrate_summary()}
    assert legacy["id"] in rows, sorted(rows)
    assert rows[legacy["id"]]["calibrated"] is False
    assert "set_point_baseline" in rows[legacy["id"]]["suggestion"]


def test_guidance_lists_every_consumed_shape_the_gate_demands(sdk):
    """#9063: the audit's universe must COVER the gate's, or the remedy is empty.

    Both shapes here are in EP's factor-input set (the ``(o)->(c)`` arm's
    non-operator filter is absence-or-false, which BOTH pass — #9269), so the
    gate demands a prior for each; the guidance
    must therefore list each — including the hybrid ``create_point(op_type=...)``
    node, whose ``is_operator = false`` the audit has always matched.
    """
    hybrid = sdk._create_point("statement", "Hybrid", op_type="NAND",
                              status="live")
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'legacy-op-9063', pointKind:'statement', "
        "op_type:'IMPL', status:'live'})")
    sdk._get_proj().g.query(
        "CREATE (n:Point {pointKind:'statement', status:'live'})")

    ids = {row["id"] for row in sdk._calibrate_summary()}
    assert hybrid["id"] in ids
    assert "legacy-op-9063" in ids
    # An id-less node is not a remedy a caller can run (and not a participant).
    assert None not in ids


def test_legacy_point_outside_the_selection_does_not_block(sdk):
    """#9063 must not undo #7739: the widened universe stays SCOPED.

    The legacy point here is reachable from nothing and is not a dirty root,
    so it is not a blocker for an unrelated run — otherwise closing one blind
    spot would re-open the whole-graph freeze #7739 removed. (It IS found by
    the gate's graph-wide existence probe, so this pins the SCOPE half rather
    than the probe.)
    """
    anchor, _target, _op = _anchored_subgraph(sdk)  # my own, calibrated
    legacy = _make_legacy_point(sdk, "Foreign legacy", status="live")
    _make_foreign(sdk, legacy["id"])
    assert legacy["id"] not in sdk._ep_run_scope([anchor["id"]], None)

    result = sdk._compute_confidence(anchors=[anchor["id"]],
                                    require_calibration=True)
    assert anchor["id"] in result["confidences"]


def test_legacy_draft_and_terminal_points_do_not_block(sdk):
    """#9063 keeps EP's LIVE filter for the legacy shape (draft + terminal).

    A draft never feeds EP and a terminal point is one EP will never consume
    (#780/#7739), so neither is a blocker on the whole-graph surface — the
    predicate reads the same ``_live_only`` EP does, not a status literal.
    """
    sdk._create_point("statement", "Live calibrated", credibility="gold",
                     status="live")
    _make_legacy_point(sdk, "Legacy draft", status="draft")
    _make_legacy_point(sdk, "Legacy dead", status="superseded")

    # The whole-graph query itself (no scope, no run) — this IS the _live_only
    # half: both legacy points are uncalibrated evidence Points by every other
    # clause, and neither is demanded.
    assert sdk._uncalibrated_ep_participants(None) == []
    assert isinstance(sdk._compute_confidence(require_calibration=True), dict)


def test_non_evidence_kind_is_still_not_gated(sdk):
    """#9063 boundary, pinned: the EVIDENCE-KIND filter is doctrine, not drift.

    A ``goal`` is a DERIVED belief whose posterior propagates from evidence;
    demanding a prior of it is a different belief model (the #9063 decision),
    so the universe widening must not silently include it. If that is ever
    ruled in, it changes ``_CALIBRATION_EVIDENCE_KINDS`` — and this test fails
    on purpose, as the record that the change is a decision and not a cleanup.
    """
    goal = sdk._create_point("goal", "Ship it", credibility=None, status="live")
    sdk._create_point("statement", "Live calibrated", credibility="gold",
                     status="live")

    assert isinstance(sdk._compute_confidence(require_calibration=True), dict)
    row = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN coalesce(n.baseline_set, false)",
        params={"id": goal["id"]}).result_set
    assert row == [[False]]


def test_set_point_baseline_refuses_a_non_point(sdk):
    """#9063: the writer must not report a baseline it did not write.

    MEASURED before the fix: ``set_point_baseline(<subject id>, 3.0, 1.0)``
    returned ``{'claim_id': ..., 'alpha': 3.0, 'beta': 1.0, 'source':
    'set-by-author'}`` while ``baseline_set``/``ep_alpha``/``ep_beta`` stayed
    NULL — a caller could believe a node was calibratable when it was not, and
    the in-memory prior diverged from the graph.
    """
    subj = sdk._create_subject("subject B")

    with pytest.raises(ValueError, match=r":Subject"):
        sdk._set_point_baseline(subj["id"], 3.0, 1.0)

    row = sdk._get_proj().g.query(
        "MATCH (n:Subject {id:$id}) RETURN n.baseline_set, n.ep_alpha, n.ep_beta",
        params={"id": subj["id"]}).result_set
    assert row == [[None, None, None]]
    # The refused write leaves no in-memory prior behind either.
    assert subj["id"] not in sdk._evidence


def test_set_point_baseline_refuses_an_event(sdk):
    """#9063: same refusal on the other epistemic labels (':Event' here)."""
    ev = sdk._create_event("launch", "occurrence")
    with pytest.raises(ValueError, match=r":Event"):
        sdk._set_point_baseline(ev["id"], 2.0, 1.0)
    assert ev["id"] not in sdk._evidence


def test_set_point_baseline_still_writes_a_point(sdk):
    """#9063 regression guard: the honest-writer path writes and reports."""
    p = sdk._create_point("statement", "Calibratable", status="live")
    result = sdk._set_point_baseline(p["id"], 4.0, 2.0)

    assert result["claim_id"] == p["id"]
    assert result["alpha"] == 4.0 and result["beta"] == 2.0
    assert sdk._get_point(p["id"])["baseline_set"] is True
    assert sdk._evidence[p["id"]] == (4.0, 2.0)


def test_legacy_op_type_only_operator_is_gated(sdk):
    """#9063: a node EP consumes as a FACTOR INPUT needs a prior, operator or not.

    A legacy operator carries ``op_type`` WITHOUT ``is_operator`` (#3139/#3154).
    It is tempting to exclude it with the claim-predicate's ``op_type IS NULL``
    conjunct — but EP's factor-INPUT arm (``ep.py`` Batch 2, the ``(o)->(c)``
    selection) filters on ``is_operator`` ABSENCE-OR-FALSE only (#9269), which
    an ABSENT ``is_operator`` passes, so such a node IS in ``_ep_run_scope`` and
    DOES get a posterior (measured). An earlier draft
    excluded ``op_type``-bearing nodes and thereby REMOVED coverage the audit
    had before #9063 for the hybrid shape (``is_operator = false`` WITH
    ``op_type``) — a fail-open. The demand is fail-closed and satisfiable: the
    node is a ``:Point``, so ``set_point_baseline`` closes it.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'legacy-op-9063', pointKind:'statement', "
        "op_type:'NAND', status:'live'})")

    assert sdk._uncalibrated_ep_participants(None) == ["legacy-op-9063"]
    sdk._set_point_baseline("legacy-op-9063", 2.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []


def test_point_with_absent_point_kind_is_gated(sdk):
    """#9063: an ABSENT kind is evidence — EP stamps it, so the gate sees it.

    EP reads no ``pointKind`` at all, and the repo's own resolution fills an
    absent kind with ``'statement'`` (``backfill_v25``). MEASURED before this
    clause: the run stamped ``confidence 0.508845603290434`` on such a node
    while the gate's allow-list dropped it (``NULL IN [...]`` is NULL).
    """
    anchor = sdk._create_point("statement", "Anchor", credibility="gold",
                              status="live")
    kindless = sdk._create_point("statement", "Kind-less target",
                               status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) REMOVE n.pointKind",
        params={"id": kindless["id"]})
    sdk._create_operator("IMPL", anchor["id"], [kindless["id"]])

    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[anchor["id"]],
                               require_calibration=True)
    assert kindless["id"] in str(exc.value)


def test_empty_point_kind_is_gated_like_an_absent_one(sdk):
    """#9592: an EMPTY kind is ABSENCE, so the gate must demand a prior for it.

    The kind arm demanded a prior for an ABSENT ``pointKind`` ("absence is
    evidence") but let an EMPTY-STRING kind fall into the string arm and fail
    membership — so the two spellings of "no kind at all", which mean the same
    thing to a consumer that reads no kind (EP), landed on opposite sides of the
    gate. MEASURED before this clause (embedded engine):

        p = create_point('', 'empty kind', status='live')   # pointKind=''
        create_operator('IMPL', anchor, [p['id']])
        _uncalibrated_ep_participants(None)   -> []          # FAIL-OPEN
        compute_confidence(require_calibration=True)  -> RAN, converged=True
            node stamped  ep_alpha 1.28700840529772, ep_beta 1.24220750014412
        REMOVEd the property instead             -> demanded (the asymmetry)

    …and ``calibrate_summary()`` listed the node as uncalibrated at the same
    time, so the audit and the gate disagreed (#9063's divergence, in a
    spelling #9063 left open). Reachable: ``create_point('', …)`` is accepted
    (an empty kind carries no character for #9287's write-door rule to refuse)
    and the MCP ``tortoise_create_point`` tool forwards a client's ``kind``
    verbatim.

    Both gate arms are asserted, because they are two queries: the whole-graph
    form and the scoped (``ids=…``) form #7739 hands ``compute_confidence``.
    """
    anchor = sdk._create_point("statement", "Anchor", credibility="gold",
                              status="live")
    empty = sdk._create_point("", "Empty kind target", status="live")
    assert sdk._get_point(empty["id"])["pointKind"] == ""
    sdk._create_operator("IMPL", anchor["id"], [empty["id"]])

    assert sdk._uncalibrated_ep_participants(None) == [empty["id"]]
    # the SCOPED arm is a different query and must agree (#7739)
    assert sdk._uncalibrated_ep_participants({empty["id"]}) == [empty["id"]]
    # …and so must the AUDIT surface it used to disagree with
    row = {r["id"]: r for r in sdk._calibrate_summary()}[empty["id"]]
    assert row["calibrated"] is False
    assert "set_point_baseline" in row["suggestion"]

    # The consumed node is refused BEFORE the run stamps it — the #7478 class.
    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[anchor["id"]],
                               require_calibration=True)
    assert empty["id"] in str(exc.value)
    stamped = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta",
        params={"id": empty["id"]}).result_set
    assert stamped == [[None, None]]

    # Fail-closed AND satisfiable: the node is a :Point, so the writer closes it.
    sdk._set_point_baseline(empty["id"], 2.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []
    sdk._compute_confidence(anchors=[anchor["id"]], require_calibration=True)


def test_whitespace_only_point_kind_is_gated_like_an_absent_one(sdk):
    """#9592: normalisation makes a WHITESPACE-ONLY kind empty, so it is gated.

    The predicate normalises a kind by REMOVING the whitespace family wherever
    it occurs (``_strip_whitespace`` — ``trim()`` strips space only on this
    engine), so ``'   '`` normalises to ``''``. Reading the empty arm off the RAW
    property would have left that spelling fail-open — the same class of hole,
    one spelling over, which is exactly what the normalisation exists to close.
    EP reads no kind at all, so the node is a consumed claim either way.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'blank-kind-9592', pointKind:'   ',"
        " status:'live'})")

    assert sdk._uncalibrated_ep_participants(None) == ["blank-kind-9592"]
    assert sdk._uncalibrated_ep_participants({"blank-kind-9592"}) == [
        "blank-kind-9592"]
    sdk._set_point_baseline("blank-kind-9592", 2.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []


def test_gated_labels_are_point_only():
    """#9063 boundary, pinned: widening the LABEL set is the owner's decision.

    EP propagates confidence across Point/Subject/Object/Event (#7813/#7853),
    but an entity cannot be calibrated at all today, so gating them would be a
    gate that can never be satisfied (#8175's trap). This assertion is the
    record: flipping the constant is a PRODUCT decision (owner-reserved, and
    the entity write path must learn to carry a prior first), never a cleanup —
    and it must turn this line red on the way in.
    """
    from tortoise import sdk as sdk_module

    assert sdk_module._CALIBRATION_GATED_LABELS == ("Point",)
    assert set(sdk_module._CALIBRATION_EVIDENCE_KINDS) == {
        "statement", "observation", "hypothesis"}


def test_truthy_non_boolean_baseline_flag_is_still_demanded(sdk):
    """#9063: the demand is "exactly ``true``", not "truthy in Cypher".

    The old gate read the AUDIT's column, which was the raw
    ``coalesce(n.baseline_set, false)`` tested for Python truthiness — truthy
    for the string ``'true'`` — so it waved the run through; the old audit
    likewise reported it calibrated with no suggestion, while
    ``_hydrate_evidence`` (``n.baseline_set = true``) loaded no prior and EP ran
    prior-less. The demand is now the exact complement of what
    ``_hydrate_evidence`` loads, and the audit reads the same predicate. (A
    FALSY flag such as ``0`` was already demanded by the old form — that half is
    unchanged.)
    """
    p = sdk._create_point("statement", "String flag", status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.baseline_set = 'true'",
        params={"id": p["id"]})

    assert sdk._uncalibrated_ep_participants(None) == [p["id"]]
    assert sdk._get_point(p["id"])["baseline_set"] == "true"

    row = {r["id"]: r for r in sdk._calibrate_summary()}[p["id"]]
    assert row["calibrated"] is False
    assert "set_point_baseline" in row["suggestion"]


def test_flag_without_an_alpha_is_still_demanded(sdk):
    """#9063: ``baseline_set = true`` with no ``ep_alpha`` loads NO prior.

    ``_hydrate_evidence`` needs BOTH (``baseline_set = true AND ep_alpha IS NOT
    NULL``), so demand is its exact complement, not ``baseline_set`` alone: a
    MEASURED hand-written shape (flag set, alpha absent — no writer mints it,
    ``ep_alpha`` is deny-listed for the point writers) was waved through and a
    gated run then stamped ``confidence 0.527967791303324`` off the coalesced
    ``Beta(1, 1)`` — the #7478 class this gate exists to refuse, and identical
    on ``origin/main``. ``set_point_baseline`` satisfies it (it writes both).
    """
    p = sdk._create_point("statement", "Flag without alpha", credibility="gold")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.baseline_set = true, n.ep_alpha = null",
        params={"id": p["id"]})

    assert sdk._uncalibrated_ep_participants(None) == [p["id"]]
    row = {r["id"]: r for r in sdk._calibrate_summary()}[p["id"]]
    assert row["calibrated"] is False
    sdk._set_point_baseline(p["id"], 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []

    # The BETA half is the same defect one property over: ``_hydrate_evidence``
    # loads ``(3.0, None)`` and EP dies on ``ev[1] - 1.0`` with a bare
    # ``TypeError`` (#9275), so the gate must refuse it with its own diagnosable
    # error rather than let the run crash.
    q = sdk._create_point("statement", "Alpha without beta", status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.baseline_set = true, n.ep_alpha = 3.0, "
        "n.ep_beta = null", params={"id": q["id"]})
    assert q["id"] in sdk._uncalibrated_ep_participants(None)
    assert {r["id"]: r for r in sdk._calibrate_summary()}[q["id"]][
        "calibrated"] is False
    sdk._set_point_baseline(q["id"], 2.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []


def test_mis_cased_evidence_kind_is_demanded(sdk):
    """#9063: the kind filter is case-INSENSITIVE, because the write path is.

    ``create_point('Statement', ...)`` is ACCEPTED (stored verbatim, only a
    warning) and EP reads no kind at all, so the node is a consumed claim; an
    exact-match filter left it ungated while a gated run stamped it (measured:
    ``confidence 0.508856678676027``) and the audit listed it as uncalibrated —
    gate and audit disagreeing, in the fail-open direction. Non-evidence kinds
    (``assessment``) stay out of the universe either way.
    """
    p = sdk._create_point("Statement", "Mis-cased kind", status="live")
    # …and EVERY whitespace padding, not just a space: ``trim()`` strips space
    # only on this engine, so a tab/newline/CR/VT/FF/NBSP-padded kind escaped an
    # exact-membership check while EP — which reads no kind at all — consumed
    # and stamped the node (measured; ``origin/main`` compared the raw kind, so
    # it escaped every spelling there).
    #
    # #9287: these rows are now minted as IMPORTED rows (raw ``SET``), which is
    # the only reachable path left for them — the write door REFUSES a padded
    # kind (``tests/test_9287_invisible_kind_write_door.py``), so a padded
    # ``pointKind`` arrives from a hand-written/imported graph. The assertion is
    # unchanged: the READ path still demands a prior for every one of them.
    padded = []
    for k in ("\tstatement\t", "\nstatement", "\rstatement\r",
              "\x0bstatement", "\x0cstatement", "\u00a0statement"):
        node = sdk._create_point("statement", f"Padded kind {k!r}", status="live")
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.pointKind = $k",
            params={"id": node["id"], "k": k})
        padded.append(node)
    want = sorted([p["id"]] + [n["id"] for n in padded], key=str)

    assert sdk._uncalibrated_ep_participants(None) == want
    row = {r["id"]: r for r in sdk._calibrate_summary()}[p["id"]]
    assert row["calibrated"] is False
    assert "set_point_baseline" in row["suggestion"]

    a = sdk._create_point("ASSESSMENT", "Mis-cased assessment", status="live")
    assert a["id"] not in sdk._uncalibrated_ep_participants(None)

    for n in [*padded, p]:
        sdk._set_point_baseline(n["id"], 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []


def test_duplicate_point_ids_count_once(sdk):
    """#9063: the #7822 duplicate-id fan-out is ONE node to calibrate.

    ``create_point(..., id=X)`` twice is a tested, graph-reachable shape; the
    gate's message is the caller's only signal of how many nodes need a prior,
    so it must not double-count one id.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'dup-9063', pointKind:'statement', "
        "is_operator:false, status:'live'})")
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'dup-9063', pointKind:'statement', "
        "is_operator:false, status:'live'})")

    assert sdk._uncalibrated_ep_participants(None) == ["dup-9063"]


def test_id_less_point_does_not_break_the_whole_graph_query(sdk):
    """#9063: an id-less (or numeric-id) Point is not reported, and cannot hide.

    An id-less node is never STAMPED — `_affected_claims` now REFUSES a run that
    would consume one (`UnaddressableClaimError`, #9275), which is why it can no
    longer die in the ordering (``sorted(affected)``) — and no
    caller can name it to ``set_point_baseline`` — so it must never make the
    gate raise a TypeError instead of its CalibrationError (the mixed-type
    ``sorted()`` half), and it must not eat the ``limit=1`` existence probe's
    ONE row (the ordering half: the id-less node is created FIRST, so a
    post-filter-only exclusion would answer "nothing to gate" and the anchored
    run below would stamp the target).
    A numeric id is the same hand-written-graph class; ``key=str`` keeps the
    message from raising on it.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {pointKind:'statement', is_operator:false, "
        "status:'live', content:'no id'})")
    anchor = sdk._create_point("statement", "Anchor", credibility="gold",
                              status="live")
    target = sdk._create_point("statement", "Target", status="live")
    sdk._create_operator("IMPL", anchor["id"], [target["id"]])

    with pytest.raises(CalibrationError, match="uncalibrated") as exc:
        sdk._compute_confidence(anchors=[anchor["id"]],
                               require_calibration=True)
    assert target["id"] in str(exc.value)

    # A numeric id is the same hand-written-graph class: ``key=str`` keeps the
    # message from raising on a mixed-type list.
    numeric = sdk._create_point("statement", "Numeric id", status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.id = 42", params={"id": numeric["id"]})

    full = sdk._uncalibrated_ep_participants(None)
    assert full == sorted([target["id"], 42], key=str)
    # The guidance surface makes the same exclusion: ``set_point_baseline(None)``
    # is not a remedy a caller can run.
    rows = {row["id"]: row for row in sdk._calibrate_summary()}
    assert None not in rows
    # …and its remedy for the numeric id must be the numeric id, not its repr as
    # a quoted string: ``set_point_baseline('42', …)`` names no node, so since
    # #9262 the writer REFUSES it (before that it returned the phantom-success
    # dict) and either way the gate keeps refusing — the same "advice that
    # cannot resolve" loop this PR closed for source-linked points.
    assert "set_point_baseline(42," in rows[42]["suggestion"]
    sdk._set_point_baseline(42, 3.0, 1.0)
    assert 42 not in sdk._uncalibrated_ep_participants(None)
    # The existence probe's invariant: it may answer with ANY one of the
    # offenders, but it must never answer "nothing" while something is there
    # (that is the fail-open the WHERE-clause exclusion closes).
    probe = sdk._uncalibrated_ep_participants(None, limit=1)
    assert probe and set(probe) <= set(full)


def test_set_point_baseline_refuses_a_non_epistemic_node(sdk):
    """#9063: the refusal covers EVERY existing node, not just the four labels.

    A ``:Source`` can carry no baseline; before the fallback probe it fell
    through to the historical "phantom prior + success dict" — the same false
    PASS, one label over. ⛔ `#15735` — the door takes an ID, and a `:Source`'s
    id is its canonical `src_…` now (it was the url), so the fixture addresses
    the node by that id: the claim under test is "an existing NON-`:Point` node
    is refused with its label named", not the spelling of a Source's key.
    """
    src = sdk.register_source("https://example.org/9063", "web", tier="T1")

    with pytest.raises(ValueError, match=r":Source"):
        sdk._set_point_baseline(src["id"], 4.0, 2.0)
    assert src["id"] not in sdk._evidence


def test_set_point_baseline_refuses_an_id_that_names_no_node(sdk):
    """#9262: an id naming NO node is refused, never reported as a stored prior.

    ``MATCH (n:Point {id:$id}) SET …`` matches zero rows on an id that names
    nothing, yet the method returned the success dict AND planted the prior in
    ``self._evidence`` — which ``_hydrate_evidence`` only reloads from
    ``baseline_set = true`` rows, so the phantom dies on restart and a run's
    belief state depended on which process set it (#1163's request-scoped SDK
    is exactly that multi-process case). Same "false PASS" class #9063 closed
    for a node on a label the writer does not address, one step further: here
    there is no node at all.
    """
    with pytest.raises(ValueError, match=r"no node with id 'ghost-9262'"):
        sdk._set_point_baseline("ghost-9262", 5.0, 2.0)
    # No phantom seat: the in-memory map is a mirror of the graph, and the
    # graph holds nothing (#9063's rule, applied to the absent-id path).
    assert "ghost-9262" not in sdk._evidence
    assert sdk._get_proj().g.query(
        "MATCH (n) WHERE n.id = 'ghost-9262' RETURN n.id").result_set == []
    # …and the refusal did not silence the writer: the same call on a point
    # that exists still stores, so the refusal cannot become a gate that can
    # never be satisfied.
    p = sdk._create_point("statement", "Real claim", status="live")
    assert sdk._set_point_baseline(p["id"], 5.0, 2.0)["claim_id"] == p["id"]
    assert sdk._evidence[p["id"]] == (5.0, 2.0)
    assert sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.baseline_set, n.ep_alpha",
        params={"id": p["id"]}).result_set == [[True, 5.0]]


def test_compute_confidence_survives_an_unaddressable_id(sdk):
    """#9262: the refusal must not reach the INTERNAL derivation path.

    ``_apply_source_inheritance`` derives a baseline for every point that has an
    eligible source, and its key comes from a graph read — so a hand-written /
    imported ``:Point`` with ``id IS NULL`` arrives as ``pid=None``. Before this
    guard the derivation called ``set_point_baseline(None, …)``, which matched
    no row: on ``origin/main`` that planted ``_evidence == {None: (5.0, 1.0)}``
    and the run completed; with #9262's refusal alone it ABORTED
    ``compute_confidence`` on a graph the repo otherwise handles (#9275).
    Measured both directions — the guard makes it complete again, with no
    phantom.

    The ADDRESSABLE companion is the other half: a guard that skipped every
    point (not just the unresolvable id) would keep the assertions above green
    while silently disabling source inheritance, so its derived baseline is
    pinned too.
    """
    g = sdk._get_proj().g
    for url, tier in (("https://example.org/9262-idless", "T1"),
                      ("https://example.org/9262-addressable", "T1")):
        g.query("CREATE (s:Source {url:$u, credibilityTier:$t, "
                "sourceKind:'web'})", params={"u": url, "t": tier})
    g.query("MATCH (s:Source {url:'https://example.org/9262-idless'}) "
            "CREATE (n:Point {pointKind:'statement', status:'live', "
            "content:'id-less claim'})-[:extractedFrom]->(s)")
    real = sdk._create_point("statement", "addressable claim", status="live")
    g.query("MATCH (n:Point {id:$id}), (s:Source {url:'https://example.org/"
            "9262-addressable'}) CREATE (n)-[:extractedFrom]->(s)",
            params={"id": real["id"]})

    result = sdk._compute_confidence(require_calibration=False)
    assert result["converged"] is True
    assert None not in sdk._evidence
    # …and the derivation did not invent a baseline for the id-less point…
    assert g.query(
        "MATCH (n:Point) WHERE n.id IS NULL "
        "RETURN n.baseline_set").result_set == [[None]]
    # …while the ADDRESSABLE point still inherited from its T1 source.
    assert g.query(
        "MATCH (n:Point {id:$id}) RETURN n.baseline_source, n.ep_alpha",
        params={"id": real["id"]}).result_set[0][0] == "inherited-from-source"


def test_mitigate_operator_refuses_an_idless_mitigation(sdk):
    """#9262 → #9754: the refusal DOES reach ``mitigate_operator``, and is pinned.

    (The name and the first line of this docstring used to say the opposite —
    ``…survives_an_idless_mitigation`` / "the refusal must not reach
    ``mitigate_operator`` either" — which is #9262's contract verbatim, i.e. the
    defect #9754 replaced. A docstring that asserts a consequence the code does
    not produce is worse than none, so it is restated here rather than left for
    a skimmer to read 180° wrong.)

    The re-mitigation branch reads the existing mitigation's id from the graph
    (``… RETURN m.id``), so a hand-written id-less mitigation Point yields
    ``mid=None`` and every write in the branch is id-keyed. Measured on
    ``origin/main``: the call returned ``{}`` — a false PASS, filed as #9754.

    #9262 shipped a silent guard here (``return self.get_point(mid)``) to keep
    that historical outcome rather than abort mid-loop for ``commit_ops``.
    #9754 is the actual repair and this test pins the CONTRACT it chose: the
    call REFUSES with ``UnaddressableClaimError`` naming the mitigation, and
    ``apply_payload_operators`` classifies the refusal per item so a commit's
    write loop still survives it (see
    ``tests/test_9754_remitigation_unaddressable.py``). Nothing is written and
    no false ``{}`` success is returned.
    """
    g = sdk._get_proj().g
    op = sdk._create_point("statement", "operator claim", status="live",
                          is_operator=True, op_type="IMPL")
    g.query("MATCH (op:Point {id:$id}) CREATE (m:Point {pointKind:'statement', "
            "content:'[MITIGATION] legacy', status:'live', is_operator:false})"
            "-[:IMPL]->(op), (op)-[:mitigated_by]->(m)", params={"id": op["id"]})
    assert g.query(
        "MATCH (op:Point {id:$id})-[:mitigated_by]->(m:Point) RETURN m.id",
        params={"id": op["id"]}).result_set == [[None]]

    with pytest.raises(UnaddressableClaimError,
                       match=r"mitigation Point with no id"):
        sdk._mitigate_operator(op["id"], "second reason", strength=0.5)
    # ⛔ THE PIN IS THE ``pytest.raises`` ABOVE, AND SPECIFICALLY ITS CLASS —
    # not the two assertions below. Both of them are UNCHANGED since #9262 and
    # both held BEFORE this fix too: the old ``{}`` success wrote no
    # ``_evidence`` row and no mitigation content either, so neither can
    # demonstrate anything about #9754. A correction of an earlier version of
    # this comment, which credited them with showing "the false success is
    # gone" — a comment that overstates a test's power is worse than none.
    # What they do pin is the OTHER wrong repair, a refusal that still writes a
    # row keyed on the ``None`` id (``_evidence[None] = ...``, the measured
    # ``origin/main`` residue) or partially updates a node it cannot address.
    assert None not in sdk._evidence
    assert g.query(
        "MATCH (op:Point {id:$id})-[:mitigated_by]->(m:Point) "
        "RETURN collect(m.content)",
        params={"id": op["id"]}).result_set == [[["[MITIGATION] legacy"]]]


def test_guidance_for_a_source_linked_legacy_point_actually_works(sdk):
    """#9063: following the audit's advice must not loop back to the refusal.

    The widened audit now LISTS a legacy property-ABSENT Point, and for a
    source-linked one it says "Inherited T1 from Source … — run
    compute_confidence() to apply". ``_apply_source_inheritance`` still
    filtered with the bare ``n.is_operator = false``, so that advice ran EP,
    skipped the point, and the gate refused again — forever. Same canonical
    non-operator predicate one layer down, and the advice resolves.
    """
    src = "https://example.org/9063-source"
    sdk.register_source(src, "web", tier="T1")
    p = _make_legacy_point(sdk, "Legacy sourced claim", status="live",
                           extractedFrom=src)
    row = {r["id"]: r for r in sdk._calibrate_summary()}[p["id"]]
    assert row["calibrated"] is False
    assert "compute_confidence" in row["suggestion"]

    # The advice, taken verbatim: the gate must now let the run through and the
    # inheritance must land a baseline on the legacy point.
    sdk._create_point("statement", "Calibrated companion", credibility="gold",
                     status="live")
    sdk._compute_confidence(require_calibration=True)
    assert sdk._get_point(p["id"])["baseline_set"] is True
    assert sdk._uncalibrated_ep_participants(None) == []


def test_guidance_does_not_offer_an_advice_inheritance_will_refuse(sdk):
    """#9063: a flag with no stored prior is FROZEN, so inheritance cannot help.

    ``_apply_source_inheritance`` freezes any row whose ``baseline_set`` is
    truthy (the #844/#2199 rule protecting an authored baseline), while this
    PR's widened demand now names exactly the rows whose flag is set but whose
    prior is missing. The audit used to answer those with "Inherited T1 from
    Source … — run compute_confidence() to apply", which then refused, re-printed
    the SAME advice, and looped forever — the failure this PR closed for the
    source-linked legacy point, reintroduced by the widened demand (measured).
    The advice is now the writer that actually clears it.
    """
    src = "https://example.org/9063-frozen"
    sdk.register_source(src, "web", tier="T1")
    p = _make_legacy_point(sdk, "Frozen flag, no prior", status="live",
                           extractedFrom=src)
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.baseline_set = true, n.ep_alpha = null, "
        "n.ep_beta = null", params={"id": p["id"]})

    assert sdk._uncalibrated_ep_participants(None) == [p["id"]]
    row = {r["id"]: r for r in sdk._calibrate_summary()}[p["id"]]
    assert row["calibrated"] is False
    assert "set_point_baseline" in row["suggestion"]
    assert "compute_confidence" not in row["suggestion"]

    # Take the advice: the gate clears, and the frozen row is NOT recomputed
    # (`baseline_set`/`ep_alpha` were already set by the writer).
    sdk._set_point_baseline(p["id"], 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []
    got = sdk._get_point(p["id"])
    assert got["ep_alpha"] == 3.0 and got["ep_beta"] == 1.0


def test_guidance_reports_the_blocking_row_of_a_duplicate_id(sdk):
    """#9063: the gate names an ID, so the audit's row for it must show the block.

    A duplicate-id fan-out (#7822) can hold one calibrated node and one not.
    The audit keeps ONE row per id, and it used to keep whichever the server
    returned first — so the page the gate's error points at could report
    ``calibrated: True`` with no suggestion for an id the gate had just
    refused (measured, row-order dependent).
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'fanout-9063', pointKind:'statement', "
        "status:'live', baseline_set:true, ep_alpha:3.0, ep_beta:1.0})")
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'fanout-9063', pointKind:'statement', status:'live'})")

    assert sdk._uncalibrated_ep_participants(None) == ["fanout-9063"]
    rows = [r for r in sdk._calibrate_summary() if r["id"] == "fanout-9063"]
    assert len(rows) == 1
    assert rows[0]["calibrated"] is False
    assert "set_point_baseline" in rows[0]["suggestion"]


def test_guidance_prefers_the_advice_that_can_actually_clear_a_frozen_id(sdk):
    """#9063: the SOURCE advice must not outrank the writer for a frozen id.

    A fan-out can hold one sibling whose ``baseline_set`` is set with no stored
    prior — frozen against inheritance by the #844/#2199 rule — beside an
    ordinary source-linked sibling. All rows are uncalibrated, so the audit's
    "prefer the Source advice" tie-break promoted "run compute_confidence() to
    apply", which the freeze then refuses: the gate keeps naming the id and the
    advice can never clear it (measured). ``set_point_baseline`` binds EVERY
    node of the fan-out, so it must win.
    """
    src = sdk.register_source("https://example.org/9063-frozen-fanout", "web",
                              tier="T1")["id"]
    sdk._get_proj().g.query(
        "MATCH (s:Source {id:$src}) "
        "CREATE (n:Point {id:'frozen-fan-9063', pointKind:'statement', "
        "       status:'live', baseline_set:true, "
        "       baseline_source:'set-by-author'})-[:extractedFrom]->(s)",
        params={"src": src})
    sdk._get_proj().g.query(
        "MATCH (s:Source {id:$src}) "
        "CREATE (n:Point {id:'frozen-fan-9063', pointKind:'statement', "
        "       status:'live'})-[:extractedFrom]->(s)",
        params={"src": src})

    assert sdk._uncalibrated_ep_participants(None) == ["frozen-fan-9063"]
    row = {r["id"]: r for r in sdk._calibrate_summary()}["frozen-fan-9063"]
    assert "set_point_baseline" in row["suggestion"]

    # Take the advice — it resolves for the whole fan-out.
    sdk._set_point_baseline("frozen-fan-9063", 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []


def test_an_uncalibratable_id_is_excluded_from_both_arms(sdk):
    """#9063: an id the engine cannot resolve by equality is not a demand.

    On this engine a LABELLED id equality misses a blank or whitespace-padded
    id (the unlabelled scan finds it), so ``set_point_baseline`` cannot write
    one and EP's own id-keyed selection misses it too. Demanding a prior for it
    is therefore unsatisfiable — and worse, it made the two arms of the gate
    DISAGREE in the fail-open direction: the whole-graph query (a predicate
    scan) found the node while the scoped, index-anchored query (``n.id IN
    $ids``) dropped it, so a scoped surface ran where the whole-graph one
    refused (measured on both trees once the universe was widened). Excluded in
    both arms, and from the audit — whose ``set_point_baseline`` advice could
    never land on such an id.
    """
    # The unresolvable class is EXACTLY the ASCII whitespace characters —
    # measured in both directions, and ``trim()`` is not usable to find it
    # (this engine's ``trim('\tx\t')`` returns the string unchanged, and the
    # first form of this check therefore left tab/VT/FF-padded ids in the
    # universe while the scoped arm dropped them: the same arm disagreement,
    # one character over).
    ids = [" padded-9063 ", "", "\ttabbed-9063\t", "\nnl-9063\n",
           "\x0bvt-9063\x0b", "\x0cff-9063\x0c", "\rcr-9063\r"]
    for ident in ids:
        sdk._get_proj().g.query(
            "CREATE (n:Point {id:$i, pointKind:'statement', status:'live'})",
            params={"i": ident})
    plain = sdk._create_point("statement", "Plain neighbour", status="live")
    # These are RESOLVABLE, so they must stay in the universe — measured:
    # ``create_point`` ACCEPTS an NBSP-padded id, the labelled equality finds
    # it, and ``set_point_baseline`` satisfies it. Excluding it made the gate
    # pass while EP stamped the node (a fail-open origin/main did not have).
    nbsp = sdk._create_point("statement", "NBSP padded", status="live",
                            id="\u00a0nbsp-9063\u00a0")
    inner = sdk._create_point("statement", "Inner space", status="live",
                             id="inner space 9063")
    # A hand-written ARRAY id is neither resolvable nor hashable; it must not
    # turn the gate into a Python TypeError.
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:['a','b'], pointKind:'statement', status:'live'})")

    found = sdk._uncalibrated_ep_participants(None)
    assert found == sorted([plain["id"], inner["id"], nbsp["id"]], key=str)
    assert sdk._uncalibrated_ep_participants(
        set(ids) | {plain["id"], inner["id"], nbsp["id"]}) == found
    audit_ids = {r["id"] for r in sdk._calibrate_summary()}
    assert not (set(ids) & audit_ids)
    assert inner["id"] in audit_ids and nbsp["id"] in audit_ids

    # …and the NBSP id's remedy actually lands.
    sdk._set_point_baseline(nbsp["id"], 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == sorted(
        [plain["id"], inner["id"]], key=str)
    with pytest.raises(CalibrationError):
        sdk._compute_confidence(require_calibration=True)


def test_refusal_never_claims_a_point_is_not_a_point(sdk):
    """#9063: the refusal names the label it FOUND, so it cannot contradict itself.

    On a hand-written id the write can miss for an id-RESOLUTION reason (the
    engine's labelled equality misses an empty / whitespace-only id while the
    unlabelled probe hits it), which made the new guard raise "'' is a :Point,
    not a :Point" — a false diagnosis no caller can act on, on a node whose
    label is exactly the one the writer targets. That path keeps the historical
    no-op of a write that bound nothing BECAUSE a node was found (an id the
    labelled equality misses, not an absent id — the absent case is #9262's
    refusal); the guard fires only on a label that genuinely cannot carry a
    :Point baseline.
    """
    sdk._get_proj().g.query(
        "CREATE (n:Point {id:'', pointKind:'statement', status:'live'})")

    assert sdk._set_point_baseline("", 2.0, 1.0)["claim_id"] == ""
    with pytest.raises(ValueError, match=r":Source, not a :Point"):
        # Control: the guard still fires on a real label mismatch.
        _src = sdk.register_source("https://example.org/9063-refuse", "web",
                                   tier="T1")
        sdk._set_point_baseline(_src["id"], 2.0, 1.0)


def test_the_declared_prior_refusal_names_no_closed_issue(sdk):
    """#13634: the refusal a caller receives must not route them to a CLOSED issue.

    Driven through the real ``_set_point_baseline`` refusal, so this reddens if the shipped
    message reverts — to the #13634 wording (*"…are the open belief-model decision in #9063"*)
    or to any other pointer at #9063. `#9063` RAISED "which node kinds must carry a prior?",
    reserved it to the owner, and closed COMPLETED on 2026-10-20 WITHOUT deciding it, so a
    message naming it is a dangling pointer aimed at a caller — the #5063 class, on the one
    artifact a reader cannot edit. The assertion is on the POINTER, never on the phrasing: a
    future message may legitimately say "no open belief-model decision tracks one".

    ⛔ WHY IT LIVES HERE, not in the file that first pinned it: that file's other arms graded
    a changelog paragraph and its own regex (DOCUMENTS) and were removed with the
    documentation-measuring pins, while THIS arm asserts the shipped output of a product door.
    Rescued rather than deleted for that reason — see the same reasoning in
    ``tests/test_http_fixture_seam.py``'s docstring.
    """
    _src = sdk.register_source("https://example.org/13634-declared-prior", "web",
                               tier="T1")

    # ⛔ `#15735` — addressed by its canonical id; see the `#9063` arm above.
    with pytest.raises(ValueError) as excinfo:
        sdk._set_point_baseline(_src["id"], 2.0, 1.0)
    msg = str(excinfo.value)

    # The sibling pin's half (#9063): name the label that was FOUND, never ":Point".
    assert ":Source, not a :Point" in msg

    assert "#9063" not in msg, (
        "the refusal routes the caller to #9063, which closed COMPLETED on 2026-10-20 without "
        f"deciding the question. Message: {msg!r}"
    )


def test_out_of_contract_kind_shapes_do_not_abort_the_gate(sdk):
    """#9063: normalising the kind must not turn the gate into a type error.

    ``create_point`` accepts a non-string kind and stores it VERBATIM, and a
    bare ``toLower`` on it aborts the whole query with an engine type mismatch —
    an opaque ``ResponseError`` on a graph ``origin/main`` ran on fine, and one
    the audit's own advice cannot resolve. ``toLower(typeof(…)) = 'string'``
    keeps such a kind out of the universe (it is not an evidence kind), while
    whitespace-padded and mis-cased STRING kinds stay IN it: they are consumed
    claims like any other.
    """
    numeric = sdk._create_point(42, "Numeric kind", status="live")
    # #9287: an ASCII-padded kind is no longer writable through the door, so the
    # imported-row path is the one that reaches the gate (see
    # ``tests/test_9287_invisible_kind_write_door.py``). The property under test
    # — the gate normalises it rather than aborting — is unchanged.
    padded = sdk._create_point("statement", "Padded kind", status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.pointKind = ' statement'",
        params={"id": padded["id"]})
    # …and an ARRAY kind is writable through the same passthrough. `toString`
    # (and therefore a bare normalisation) RAISES on a list in this engine, so
    # without the type guard this single hand-written row turned every gated
    # surface into an opaque ResponseError — a graph origin/main ran on fine.
    arr = sdk._create_point("statement", "Array kind", status="live")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.pointKind = ['statement']",
        params={"id": arr["id"]})
    cal = sdk._create_point("statement", "Calibrated companion", status="live",
                           credibility="gold")
    sdk._set_point_baseline(cal["id"], 3.0, 1.0)

    found = sdk._uncalibrated_ep_participants(None)
    assert padded["id"] in found
    assert numeric["id"] not in found
    assert arr["id"] not in found

    with pytest.raises(CalibrationError) as exc:
        sdk._compute_confidence(require_calibration=True)
    assert padded["id"] in str(exc.value)
    assert "ResponseError" not in type(exc.value).__name__

    sdk._set_point_baseline(padded["id"], 3.0, 1.0)
    assert sdk._uncalibrated_ep_participants(None) == []

    # And the run itself still works on that graph (the assertion above would
    # pass even if the query raised inside a caller that swallows it).
    sdk._compute_confidence(require_calibration=True)


# ── #9275 — an unaddressable claim refuses the RUN, not the ordering ────────

def test_id_less_claim_refuses_the_run_before_it_stamps(sdk):
    """#9275: a claim that names no node refuses the pass, BEFORE it stamps.

    MEASURED on ``origin/main`` at ``02e18e752``: the id-less ``:Point`` rode
    ``_affected_claims`` into ``dream.py``'s ``sorted(affected)`` and the pass
    died with ``TypeError: '<' not supported between instances of 'str' and
    'NoneType'`` — AFTER it had flushed the posteriors of both NAMED claims
    (``3.24647986469106``/``1.10312233616541`` and ``3.2020772952``/``1.04032``),
    leaving the run unreturnable and half-written. The same graph now refuses
    with a diagnosis, and asserts the invariant that made the old behaviour
    unacceptable: nothing is stamped.

    The traceback used to name a sort, which is why it could not be diagnosed
    from the SDK surface: an id-less node cannot be named, so it cannot be
    repaired by ``set_point_baseline`` — the message has to carry the repair
    query instead of an id.
    """
    anchor = sdk._create_point("statement", "Anchor", status="live")
    claim = sdk._create_point("statement", "Claim", status="live")
    sdk._set_point_baseline(anchor["id"], 3.0, 1.0)
    sdk._set_point_baseline(claim["id"], 3.0, 1.0)
    op = sdk._create_operator("IMPL", anchor["id"], [claim["id"]])

    proj = sdk._get_proj()
    proj.g.query("CREATE (n:Point {pointKind:'statement', status:'live', "
                 "content:'no id'})")
    proj.g.query(
        "MATCH (o:Point {id:$o}), (c:Point) WHERE c.id IS NULL "
        "CREATE (o)-[:IMPL {id:'e-9275'}]->(c)",
        params={"o": op["id"]})

    with pytest.raises(UnaddressableClaimError) as exc:
        sdk._compute_confidence()
    message = str(exc.value)
    assert "is NULL" in message
    # WHICH guard fired matters: this fixture's operator IS seeded, so the
    # affected set carries the NULL and `_affected_claims` refuses it. Pinning
    # the message pins that guard — without it the factor-input guard would
    # raise the same error class with "a factor's inputs" instead (measured: the
    # two shapes overlap unless the degenerate-operator case is exercised), so a
    # revert of the affected-set guard would otherwise be masked.
    assert "its affected set" in message
    # Actionable, not merely loud: the repair is a graph write because the node
    # has no id to pass to set_point_baseline, and it must mint ONE id per node
    # (a single literal would create the duplicate-id shape #7822).
    # The repair has to be runnable on the shapes the guards actually admit:
    # every epistemic label (an id-less :Event is a REAL population — see the
    # label test below) and a direct edge's endpoint, not only a :Point wired as
    # an operator's claim.
    assert ":Subject" in message and ":Object" in message and ":Event" in message
    assert "eventId" in message and "DISTINCT id" in message
    assert "DIRECT EDGE" in message
    assert "ONE NEW id" in message
    assert "DETACH DELETE" in message
    assert "#9275" in message

    # THE invariant: the refusal comes before any stamp. A partial stamp is what
    # made the old TypeError unrecoverable (a retry stamps the same claims
    # twice), so it is asserted on the SAME namable claims the old run stamped.
    stamped = dict(proj.g.query(
        "MATCH (n:Point) WHERE n.id IS NOT NULL "
        "RETURN n.id, n.posterior_alpha").result_set)
    assert stamped[anchor["id"]] is None
    assert stamped[claim["id"]] is None


def test_an_id_that_is_not_a_string_is_ordered_not_crashed(sdk):
    """#9275 sibling: a numeric id is ADDRESSABLE — only the ordering choked.

    ``create_point(..., id=X)`` mints string ids, so a numeric one is the same
    hand-written-graph class as the id-less node (and ``set_point_baseline(42,
    …)`` — the remedy ``calibrate_summary`` already prints for it — proves it is
    addressable). MEASURED on ``origin/main`` at ``02e18e752``: the pass ran and
    then died in ``sorted(affected)`` with ``TypeError: '<' not supported
    between instances of 'str' and 'int'``, again AFTER stamping. The sort is
    now total (``key=str``, the same guard the calibration gate's own sorted
    message uses) and the claim is computed like any other.
    """
    anchor = sdk._create_point("statement", "Anchor", status="live")
    claim = sdk._create_point("statement", "Claim", status="live")
    sdk._set_point_baseline(anchor["id"], 3.0, 1.0)
    sdk._set_point_baseline(claim["id"], 3.0, 1.0)
    sdk._create_operator("IMPL", anchor["id"], [claim["id"]])

    proj = sdk._get_proj()
    proj.g.query("MATCH (n:Point {id:$id}) SET n.id = 42",
                 params={"id": claim["id"]})

    out = sdk._get_dreamer().dream([anchor["id"], 42], warm_start=False)
    assert 42 in out["affected_claims"]
    # …and on the DEFAULT dream path, which is the one that builds the warm-start
    # snapshot key `tuple(sorted(input_ids))` — the second site this fix makes
    # total. Pinned with warm_start=True so deleting that edit reds a test
    # instead of silently re-introducing the crash on the default path.
    out_warm = sdk._get_dreamer().dream([anchor["id"], 42], warm_start=True)
    assert 42 in out_warm["affected_claims"]
    posterior = proj.g.query(
        "MATCH (n:Point {id:42}) RETURN n.posterior_alpha").result_set
    assert posterior[0][0] is not None, (
        "the numeric-id claim was ordered but never computed")


def test_id_less_factor_input_refuses_even_when_the_operator_is_not_seeded(sdk):
    """#9275 (review round 2): the FACTOR-INPUT half the affected guard cannot see.

    The hop admissions NULL-drop an id-less neighbour (``m.id <> n.id`` is NULL
    under three-valued logic), so the ``affected`` guard fires ONLY when the
    operator itself is seeded. When the operator is not seeded — a legacy
    ``op_type``-only operator (the selector matches ``is_operator = true`` only),
    or one outside the selector's hops — the pass still consumes the node:
    ``_affected_factors`` Batch 2 collects an operator's inputs verbatim, and
    ``_update_factor`` received ``[seed, sibling, None]``, with ``_last_affected``
    holding the two NAMED ids only.

    MEASURED before this guard on the fixture below: ``compute_confidence()``
    returned ``converged: True`` with the named posteriors pulled off a phantom
    ``Beta(1, 1)`` input (``3.2090652206748``/``1.10986962042195`` against a
    ``3.40474195219355``/``1.08063574424178`` control) — the silent mis-key that
    rejecting the issue's option 3 was meant to prevent.
    """
    proj = sdk._get_proj()
    seed = sdk._create_point("statement", "Seed", status="live")
    sibling = sdk._create_point("statement", "Sibling", status="live")
    for p in (seed, sibling):
        sdk._set_point_baseline(p["id"], 3.0, 1.0)
    # A legacy operator: op_type only, is_operator NOT true — _bfs_select_operators
    # matches `is_operator = true`, so this operator is never in the seed set.
    proj.g.query("CREATE (o:Point {id:'op-9275', pointKind:'operator', "
                 "op_type:'IMPL', status:'live', is_operator:false})")
    proj.g.query("MATCH (o:Point {id:'op-9275'}), (a:Point {id:$a}) "
                 "CREATE (o)-[:IMPL {idx:0}]->(a)", params={"a": seed["id"]})
    proj.g.query("MATCH (o:Point {id:'op-9275'}), (b:Point {id:$b}) "
                 "CREATE (o)-[:IMPL {idx:1}]->(b)", params={"b": sibling["id"]})
    proj.g.query("CREATE (n:Point {pointKind:'statement', status:'live'})")
    proj.g.query("MATCH (o:Point {id:'op-9275'}), (n:Point) WHERE n.id IS NULL "
                 "CREATE (o)-[:IMPL {idx:2}]->(n)")

    # The witness is OUTSIDE the affected set, so ONLY the evidence pre-write can
    # touch it — which is how the ordering (guard before the first write) is
    # observable on THIS path too. It is baseline-free, so the pre-write would
    # overwrite it.
    witness = sdk._create_point("statement", "Witness", status="live")
    read = ("MATCH (n:Point {id:$id}) "
            "RETURN n.ep_alpha, n.ep_beta, n.posterior_alpha, n.posterior_beta")
    before = proj.g.query(read, params={"id": witness["id"]}).result_set[0]
    assert before[0] != 7.0

    with pytest.raises(UnaddressableClaimError) as exc:
        sdk._compute_confidence(require_calibration=False,
                               evidence={witness["id"]: (7.0, 2.0)})
    assert "factor's inputs" in str(exc.value)
    after = proj.g.query(read, params={"id": witness["id"]}).result_set[0]
    assert after == before, (
        "the factor-input refusal committed the evidence pre-write — "
        f"(before={before}, after={after})")

    # Nothing was computed: both named posteriors are still null.
    stamped = dict(proj.g.query(
        "MATCH (n:Point) WHERE n.id IS NOT NULL "
        "RETURN n.id, n.posterior_alpha").result_set)
    assert stamped[seed["id"]] is None
    assert stamped[sibling["id"]] is None


def test_numeric_id_claims_survive_the_trivial_stamp_and_the_window_path(sdk):
    """#9275: the other two `key=str` sites, each reachable with a mixed-type set.

    ``dream``'s seed-empty branch sorts the trivial-stamp result, and
    ``dream_window`` sorts the cross-batch affected set. Both are fed engine ids
    verbatim, so a hand-written numeric id reaches them; without ``key=str`` each
    raises ``TypeError: '<' not supported between instances of 'str' and 'int'``.
    Neither was pinned by the numeric-id test above (that one drives ``dream``'s
    EP branch only), so this test is what keeps the two edits load-bearing.
    """
    proj = sdk._get_proj()
    # Trivial-stamp path: two anchors, NEITHER wired to an operator or a direct
    # edge, so `seed_ids` is empty and `_trivial_stamp` returns both ids — a
    # mixed-type set for `sorted(stamped, key=str)`.
    named = sdk._create_point("statement", "Loose claim", status="live")
    numeric = sdk._create_point("statement", "Numeric loose claim", status="live")
    proj.g.query("MATCH (n:Point {id:$id}) SET n.id = 77",
                 params={"id": numeric["id"]})
    out = sdk._get_dreamer().dream([named["id"], 77])
    assert out["iterations"] == 0
    assert set(out["affected_claims"]) == {77, named["id"]}

    # Window path: both claims reachable through an operator, so the stale-first
    # pass accumulates a mixed-type affected set across its batches.
    other = sdk._create_point("statement", "Windowed", status="live")
    for p in (named, other):
        sdk._set_point_baseline(p["id"], 3.0, 1.0)
    sdk._create_operator("IMPL", named["id"], [other["id"]])
    window = sdk._get_dreamer().dream_window(budget=50)
    assert window["mode"] == "stale-first"
    assert 77 in window["affected_claims"]


def test_the_id_less_refusal_commits_no_evidence_pre_write(sdk):
    """#9275 review (P2): the refusal is before the run's FIRST write.

    ``run()``'s evidence pre-write SETs ``ep_alpha``/``ep_beta`` and (for a
    ``baseline_set``-unset claim) NULLs the posteriors, plus journals the clear.
    With the affected-claim collection AFTER it, a refusal left those committed —
    so ``evidence=`` (a public parameter of ``compute_confidence`` and of
    ``TortoiseEP.run``) turned "refused, nothing written" into a real
    half-write, and the diagnostic said otherwise. The collection now runs
    first: the refusal is the run's first event, and the graph is untouched.

    The witness is deliberately OUTSIDE the affected set — the pre-write
    applies to any id the caller supplies ("direct graph write so evidence is
    visible even when there are no operators / affected claims"), which is what
    makes the pre-write's commitment observable at all.
    """
    anchor = sdk._create_point("statement", "Anchor", status="live")
    claim = sdk._create_point("statement", "Claim", status="live")
    witness = sdk._create_point("statement", "Witness", status="live")
    sdk._set_point_baseline(anchor["id"], 3.0, 1.0)
    sdk._set_point_baseline(claim["id"], 3.0, 1.0)
    op = sdk._create_operator("IMPL", anchor["id"], [claim["id"]])

    proj = sdk._get_proj()
    proj.g.query("CREATE (n:Point {pointKind:'statement', status:'live', "
                 "content:'no id'})")
    proj.g.query(
        "MATCH (o:Point {id:$o}), (c:Point) WHERE c.id IS NULL "
        "CREATE (o)-[:IMPL {id:'e-9275-prewrite'}]->(c)",
        params={"o": op["id"]})

    read = ("MATCH (n:Point {id:$id}) "
            "RETURN n.ep_alpha, n.ep_beta, n.posterior_alpha, n.posterior_beta")
    before = proj.g.query(read, params={"id": witness["id"]}).result_set[0]
    # The witness is baseline-free, so the pre-write WOULD overwrite it — which
    # is what makes this assertion test the ordering rather than the CASE.
    assert before[0] != 7.0

    with pytest.raises(UnaddressableClaimError):
        sdk._compute_confidence(factors=[op["id"]],
                               evidence={witness["id"]: (7.0, 2.0)},
                               require_calibration=False)

    after = proj.g.query(read, params={"id": witness["id"]}).result_set[0]
    assert after == before, (
        "the refusal committed the evidence pre-write — 'nothing is "
        f"half-written' would be false (before={before}, after={after})")


def test_an_id_less_operator_is_inert_but_not_fatal(sdk):
    """#9275 (review round 3): only a NULL *input* is fatal — an operator no-ops.

    An id-less ``:Point`` carrying ``is_operator`` mints a factor whose
    ``input_ids`` is EMPTY: Batch 2 collects inputs ``WHERE o.id IN $ids``, and a
    NULL operator matches nothing. ``_update_factor`` returns immediately below
    two participating inputs, so such a node cannot move any belief — refusing on
    it would turn a graph that computes on ``origin/main`` into a refused one
    (measured there: ``iterations 9``, converged, both posteriors stamped). The
    refusal is therefore keyed on the INPUT arm only.
    """
    proj = sdk._get_proj()
    a = sdk._create_point("statement", "A", status="live")
    b = sdk._create_point("statement", "B", status="live")
    for p in (a, b):
        sdk._set_point_baseline(p["id"], 3.0, 1.0)
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    # The id-less OPERATOR shape: is_operator true, no id, wired to both claims.
    proj.g.query("CREATE (o:Point {pointKind:'operator', is_operator:true, "
                 "op_type:'IMPL', status:'live'})")
    proj.g.query("MATCH (o:Point), (a:Point {id:$a}) "
                 "WHERE o.id IS NULL AND o.is_operator = true "
                 "CREATE (o)-[:IMPL {idx:0}]->(a)", params={"a": a["id"]})
    proj.g.query("MATCH (o:Point), (b:Point {id:$b}) "
                 "WHERE o.id IS NULL AND o.is_operator = true "
                 "CREATE (o)-[:IMPL {idx:1}]->(b)", params={"b": b["id"]})

    out = sdk._compute_confidence(require_calibration=False)
    assert out["converged"] is True
    stamped = dict(proj.g.query(
        "MATCH (n:Point) WHERE n.id IS NOT NULL "
        "RETURN n.id, n.posterior_alpha").result_set)
    assert stamped[a["id"]] is not None
    assert stamped[b["id"]] is not None



def test_the_refusal_names_a_non_point_offender_and_its_repair_finds_it(sdk):
    """#9275 (review round 5): the guard admits all four epistemic labels.

    The affected-set admission is label-agnostic — ``epistemic_disjunction`` is
    ``:Point|:Subject|:Object|:Event`` — so an id-less ``:Event`` wired as a
    claim refuses the run. That population is not hypothetical:
    ``session_indexer`` mints ``(:Event {eventId: …})`` with NO ``id`` (its
    identity is the second key). A ``:Point``-only diagnosis would hand the
    caller a probe that returns zero rows for this node — a dead end in the one
    place the message has to be actionable — and blind-setting an ``id`` equal to
    the ``eventId`` would mint the #8879 cross-key shape. So the message names
    the label set, the second-key caveat, and a probe that actually finds it.
    """
    proj = sdk._get_proj()
    anchor = sdk._create_point("statement", "Anchor", status="live")
    claim = sdk._create_point("statement", "Claim", status="live")
    sdk._set_point_baseline(anchor["id"], 3.0, 1.0)
    sdk._set_point_baseline(claim["id"], 3.0, 1.0)
    op = sdk._create_operator("IMPL", anchor["id"], [claim["id"]])
    # A real id-less population: an :Event keyed on eventId, with no `id`.
    proj.g.query("CREATE (e:Event {eventId:'evt-9275'})")
    proj.g.query("MATCH (o:Point {id:$o}), (e:Event {eventId:'evt-9275'}) "
                 "CREATE (o)-[:IMPL {idx:2}]->(e)", params={"o": op["id"]})

    with pytest.raises(UnaddressableClaimError) as exc:
        sdk._compute_confidence()
    message = str(exc.value)
    assert ":Event" in message and "eventId" in message

    # The probe the message PRESCRIBES is extracted from the message and run —
    # a hand-copied equivalent would keep this green if only the message's query
    # regressed to :Point-only (the prose still names the labels).
    probe = next(ln.strip() for ln in message.splitlines()
                 if ln.strip().startswith("MATCH (n) WHERE"))
    found = proj.g.query(probe).result_set
    assert len(found) == 1, f"the prescribed probe found {found!r}"
    assert any("Event" in str(cell) for cell in found[0])


def _dash_edge_fixture(sdk, direction):
    """Two calibrated claims behind an operator + a direct edge (off the TARGET)
    to an id-less node, with the given `direction` (#9275 review round 7).

    The non-empty affected set is load-bearing: a LONE direct edge to an id-less
    node yields `affected == set()` and `factors == []`, so nothing is refused
    either way and the test would prove nothing.
    """
    proj = sdk._get_proj()
    a = sdk._create_point("statement", "A", status="live")
    b = sdk._create_point("statement", "B", status="live")
    for p in (a, b):
        sdk._set_point_baseline(p["id"], 3.0, 1.0)
    sdk._create_operator("IMPL", a["id"], [b["id"]])
    proj.g.query("CREATE (n:Point {pointKind:'statement', status:'live'})")
    proj.g.query(
        "MATCH (x:Point {id:$b}), (n:Point) WHERE n.id IS NULL "
        "CREATE (x)-[:IMPL {direction:$d}]->(n)",
        params={"b": b["id"], "d": direction})
    ep = sdk._get_ep()
    factors = ep._affected_factors(ep._affected_claims([a["id"]], 2))
    factor = [f for f in factors if f[5] == direction and None in f[2]]
    assert factor, f"no {direction!r} factor carrying a NULL input: {factors}"
    return proj, a, b, ep, factor[0]


@pytest.mark.parametrize("direction", ["-", "->"])
def test_a_receive_only_out_of_scope_null_input_does_not_refuse(sdk, direction):
    """#9275 (rounds 6-7, scoped by round 10): the FACTOR-INPUT arm exempts a
    NULL that can only RECEIVE — and only when the node is OUT of the run scope.

    `_update_factor` writes source→target under `fwd` and target→source under
    `bwd`, and returns before writing anything for a `-` factor. So the NULL here
    is never a SENDER: `-` has no flow at all, and under `->` the id-less node is
    the direct edge's TARGET (index 1), which `fwd` writes INTO. This fixture
    hangs the node off a DIRECT edge, whose hop `b.id <> a.id` NULL-drops it, so
    `None` never enters `affected` — the AFFECTED-SET arm is a different question
    by design (`ep.py`, `_null_input_sends` docstring) and is pinned separately by
    `test_an_id_less_claim_in_scope_is_refused_even_when_it_only_receives`.

    The CONTROL is what makes this non-vacuous: the id-less node (and with it the
    receive-only factor) is DELETED, the prior reset and the run repeated, and the
    named claim's two posteriors must be IDENTICAL — i.e. the exempt NULL behaves
    like nothing at all, which a "posterior is not None" assertion cannot
    distinguish (a baseline stamp satisfies that either way). This fixture is
    2-input, so it measures influence and not the n-ary star's `1/(n-1)` dilution;
    the dilution case is pinned by `test_nary_null_sends_only_where_the_pairs_send`
    over the engine's own `_factor_pairs`.
    """
    proj, a, _b, ep, factor = _dash_edge_fixture(sdk, direction)
    fwd, bwd = direction_flows(direction)
    sending = (fwd and factor[2][0] is None) or (bwd and factor[2][1] is None)
    assert ep._null_input_sends(factor) is sending is False

    out = sdk._compute_confidence(anchors=[a["id"]], require_calibration=False)
    assert out["converged"] is True
    with_null = proj.g.query(
        "MATCH (n:Point {id:$i}) RETURN n.posterior_alpha, n.posterior_beta",
        params={"i": a["id"]}).result_set[0]

    # NON-VACUOUS CONTROL: delete the id-less node (and with it the receive-only
    # factor), reset the prior, run again. The two posteriors must be IDENTICAL —
    # that is what "the exempt NULL behaves exactly like nothing at all" means; a
    # "posterior is not None" assertion cannot distinguish it (a baseline stamp
    # satisfies that either way).
    proj.g.query("MATCH (n:Point) WHERE n.id IS NULL DETACH DELETE n")
    sdk._set_point_baseline(a["id"], 3.0, 1.0)
    out2 = sdk._compute_confidence(anchors=[a["id"]], require_calibration=False)
    assert out2["converged"] is True
    without_null = proj.g.query(
        "MATCH (n:Point {id:$i}) RETURN n.posterior_alpha, n.posterior_beta",
        params={"i": a["id"]}).result_set[0]
    assert with_null == without_null, (direction, with_null, without_null)


def test_a_null_input_that_sends_still_refuses_the_run(sdk):
    """#9275 (review round 7): `<-` makes the id-less TARGET a sender — fatal.

    The back-message goes target→source, so the NULL endpoint reaches a named
    claim (measured posterior 1.04407021681169 vs 1.0 for the receive-only
    shapes), and the run must refuse rather than compute it.
    """
    _proj, a, _b, ep, factor = _dash_edge_fixture(sdk, "<-")
    assert ep._null_input_sends(factor) is True
    with pytest.raises(UnaddressableClaimError):
        sdk._compute_confidence(anchors=[a["id"]], require_calibration=False)


def test_an_nary_operator_with_every_id_present_does_not_refuse(sdk):
    """#9275 (review round 7): a 3-input operator is NOT a refusal trigger.

    The n-ary arm of `_null_input_sends` is conservative about WHICH end sends,
    never about WHETHER a NULL exists: this fixture has three fully addressed,
    calibrated claims and no id-less node at all, and round 7 briefly shipped an
    arm that refused it (and, with it, every EP surface for every 3+-input
    operator). The refusal is conditioned on a NULL, so the NULL must be found
    first.
    """
    proj = sdk._get_proj()
    a = sdk._create_point("statement", "NaryA", status="live")
    b = sdk._create_point("statement", "NaryB", status="live")
    c = sdk._create_point("statement", "NaryC", status="live")
    for p in (a, b, c):
        sdk._set_point_baseline(p["id"], 3.0, 1.0)
    sdk._create_operator("IMPL", a["id"], [b["id"], c["id"]])

    ep = sdk._get_ep()
    factors = ep._affected_factors(ep._affected_claims([a["id"]], 2))
    nary = [f for f in factors if len(f[2]) > 2]
    assert nary, f"no n-ary factor assembled: {factors}"
    assert all(ep._null_input_sends(f) is False for f in nary)

    out = sdk._compute_confidence(anchors=[a["id"]], require_calibration=False)
    assert out["converged"] is True
    stamped = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids AND n.posterior_alpha IS NOT NULL "
        "RETURN count(n)", params={"ids": [a["id"], b["id"], c["id"]]}).result_set
    assert stamped[0][0] == 3


@pytest.mark.parametrize("op_type,inputs,direction,sends", [
    # IMPL star: input_ids[0] sends under `->`, each target under `<-`.
    ("IMPL", ["a", "b", "c"], "->", False),          # no NULL at all
    ("IMPL", [None, "b", "c"], "->", True),          # the star's SOURCE sends
    ("IMPL", ["a", None, "c"], "->", False),         # a star TARGET only receives
    ("IMPL", ["a", None, "c"], "<-", True),          # ...and sends back under `<-`
    ("IMPL", [None, "b", "c"], "<-", False),         # the source only receives
    ("NAND", ["a", None, "c"], "->", False),         # directed NAND is a star too
    ("NAND", ["a", None, "c"], "<-", True),
    ("NAND", ["a", None, "c"], "bidirectional", True),   # mutual NAND is a CLIQUE
    ("NAND", ["a", "b", None], "bidirectional", True),
    ("IMPL", ["a", "b", None], "-", False),          # `-`: nothing transfers
])
def test_nary_null_sends_only_where_the_pairs_send(op_type, inputs, direction, sends):
    """#9275 (review round 8): an n-ary star's `->` NULL target only RECEIVES.

    `_update_nary_factor` decomposes into pairs from `_factor_pairs` — a STAR for
    IMPL and directed NAND, a CLIQUE for mutual NAND — and `_update_factor` sends
    the pair's source under `fwd` and its target under `bwd`. So a star's `->`
    NULL at idx >= 1 is inert (it is read as Beta(1,1), exactly like an
    addressable uncalibrated sibling, dilution included), and refusing it would
    reject a graph `origin/main` converges. Round 8 shipped that false refusal;
    round 7 shipped the opposite one (refusing every 3+-input operator).
    """
    factor = ("op", op_type, inputs, 1.0, None, direction)
    assert TortoiseEP._null_input_sends(factor) is sends
    # The pairs this guard reads are the SAME definition the engine computes with.
    fwd, bwd = direction_flows(direction)
    if fwd or bwd:
        assert TortoiseEP._factor_pairs(op_type, inputs, fwd and bwd)


def test_an_id_less_claim_in_scope_is_refused_even_when_it_only_receives(sdk):
    """#9275 (round 10): the affected-set arm is a DIFFERENT question, by design.

    The factor arm asks "does this NULL INPUT influence a named claim?" and is
    sender-gated. The affected arm asks "can the run ANSWER FOR this claim?" — a
    member of the scope is hydrated, run through its factors and written back by
    id, so an id-less member cannot be answered for even when it cannot influence
    anyone. `origin/main` leaves it naively unstamped and RETURNS a run that
    silently omits a claim it collected (measured: the named claims' posteriors
    flushed, the id-less node left null); refusing is the fail-closed answer, and
    the refusal says which arm fired so a caller is not told to repair an
    influence that does not exist.

    The shape is the issue's own: a SEEDED operator (the one admission arm that
    can put an id-less claim into the scope) whose id-less input only RECEIVES
    under `->`.
    """
    proj = sdk._get_proj()
    a = sdk._create_point("statement", "InScopeA", status="live")
    sdk._set_point_baseline(a["id"], 3.0, 1.0)
    proj.g.query("CREATE (n:Point {pointKind:'statement', status:'live'})")
    proj.g.query(
        # `direction` is read from the OPERATOR node (`_affected_factors` Batch
        # 1), NOT from the member edges — a bare edge property leaves the factor
        # 'bidirectional', which would make the id-less input a SENDER and this
        # test would then pass via the FACTOR arm instead of the arm it names.
        "CREATE (op:Point {id:'op-9275-inscope', is_operator:true, "
        "direction:'->', pointKind:'statement', status:'live'})")
    proj.g.query(
        "MATCH (op:Point {id:'op-9275-inscope'}), (a:Point {id:$a}), (n:Point) "
        "WHERE n.id IS NULL "
        "CREATE (op)-[:IMPL {direction:'->'}]->(a) "
        "CREATE (op)-[:IMPL {direction:'->'}]->(n)", params={"a": a["id"]})

    ep = sdk._get_ep()
    # The arm identity is proven on the FACTOR, not inferred from the message:
    # the same graph's factor must be one the sender-gated arm EXEMPTS.
    scope = None
    with pytest.raises(UnaddressableClaimError) as exc:
        scope = ep._affected_claims(["op-9275-inscope"], 2)
    assert scope is None
    message = str(exc.value)
    assert "its affected set" in message
    # The message distinguishes the two arms, so "repair this node" is not read as
    # "it is influencing someone".
    assert "AFFECTED SET" in message and "SENDING slot" in message
    with pytest.raises(UnaddressableClaimError):
        ep.run(["op-9275-inscope"])

    # The FACTOR arm exempts this shape (the id-less input only receives under the
    # operator's `->`), so the refusal above can only be the unconditional
    # affected-set arm — which is exactly the arm this test names.
    factors = ep._affected_factors({a["id"]})
    assert factors, "no factor assembled for the in-scope fixture"
    star = [f for f in factors if None in f[2]]
    assert star and star[0][5] == "->", star
    assert ep._null_input_sends(star[0]) is False


# ── #16990 — freshly sourced Points inherit before the read gate ──

def test_get_confidence_inherits_fresh_source_tier_before_gate(sdk):
    """#16990: a freshly extractedFrom-sourced Point carries no baseline yet;
    the per-claim read must apply its registered T0 source prior instead of
    raising CalibrationError."""
    ns = uuid.uuid4().hex[:12]
    url = f"https://example.org/16990/source-t0-{ns}"
    sdk.register_source(url, "web", tier="T0")
    p = sdk._create_point(
        "statement", f"Freshly sourced claim {ns}",
        extractedFrom=url, status="live", dedup=False)

    out = sdk._get_confidence(p["id"], require_calibration=True)

    assert out["alpha"] > 1.0
    assert out["beta"] == pytest.approx(1.0)
    assert out["mean"] > 0.5
    assert out["alpha"] == pytest.approx(10.0)

    # An invalidated source tier recomputes on the next read (the gate stamp
    # cleared by _set_source_tier is honoured, not served stale).
    sdk.manage_source_trust(url, tier="T4")
    refreshed = sdk._get_confidence(p["id"], require_calibration=True)
    assert refreshed["alpha"] == pytest.approx(1.1)


def test_get_confidence_unsourced_and_untiered_still_fail_closed(sdk):
    """#16990 keeps the #7739 fail-closed gate AND adds nothing behind it.

    The gate itself is pre-existing behaviour
    (``test_get_confidence_require_calibration_raises`` owns the bare case).
    What THIS row defends is the NEW pre-gate inheritance call: for a claim
    with no source, or with only a NEUTRAL (untiered ``document``) source, the
    call must derive nothing, so the read still raises AND the refused read
    writes no baseline prior (``ep_alpha``/``ep_beta``/``inherited_at``/
    ``confidence``) onto the claim. A neutral source resolving a prior, or the
    block writing before it has derived one, reddens both halves.
    """
    ns = uuid.uuid4().hex[:12]
    bare = sdk._create_point(
        "statement", f"Bare unsourced claim {ns}",
        status="live", dedup=False)
    untiered_url = f"https://example.org/16990/untiered-{ns}"
    sdk.register_source(untiered_url, "document")
    untiered = sdk._create_point(
        "statement", f"Untiered-sourced claim {ns}",
        extractedFrom=untiered_url, status="live", dedup=False)

    g = sdk._get_proj().g

    def _calib_state(pid):
        return g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.baseline_set, "
            "       n.baseline_source, n.ep_alpha, n.ep_beta, "
            "       n.inherited_at, n.confidence",
            params={"id": pid}).result_set

    pids = (bare["id"], untiered["id"])
    before = {pid: _calib_state(pid) for pid in pids}
    for pid in pids:
        with pytest.raises(CalibrationError, match=r"get_confidence.*uncalibrated"):
            sdk._get_confidence(pid, require_calibration=True)
    # The refused read wrote nothing: no baseline, no prior, no gate stamp.
    assert {pid: _calib_state(pid) for pid in pids} == before
    _bs, _bsrc, alpha, beta, inherited_at, conf = _calib_state(untiered["id"])[0]
    assert alpha is None and beta is None
    assert inherited_at is None and conf is None


def test_get_confidence_opt_out_read_does_not_persist_inheritance(sdk):
    """The ``require_calibration=False`` opt-out (#7478) is a topology-only
    read, so the #16990 pre-gate inheritance — which PERSISTS a baseline via
    ``_set_point_baseline`` — must not run on it: a freshly sourced Point read
    with the opt-out leaves no baseline prior on the graph."""
    ns = uuid.uuid4().hex[:12]
    url = f"https://example.org/16990/optout-{ns}"
    sdk.register_source(url, "web", tier="T0")
    p = sdk._create_point(
        "statement", f"Opt-out sourced claim {ns}",
        extractedFrom=url, status="live", dedup=False)

    g = sdk._get_proj().g

    def _calib_state():
        return g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.baseline_set, "
            "       n.baseline_source, n.ep_alpha, n.ep_beta, "
            "       n.inherited_at",
            params={"id": p["id"]}).result_set

    before = _calib_state()
    out = sdk._get_confidence(p["id"], require_calibration=False)
    assert _calib_state() == before, (
        "a require_calibration=False read must not persist a source baseline")
    assert "mean" in out


def test_rank_options_resolves_fresh_source_priors_without_writing(sdk):
    """#16990: rank_options on a decision backed by freshly sourced T0/T1
    evidence Points must resolve their tier priors in memory (differentiated,
    non-0.50 scores) and leave committed graph state byte-identical."""
    ns = uuid.uuid4().hex[:12]
    opt_a = sdk.create_entity(
        "object", f"T0-supported option {ns}",
        objectKind="WorkItem", status="draft")["node"]["id"]
    opt_b = sdk.create_entity(
        "object", f"T1-supported option {ns}",
        objectKind="WorkItem", status="draft")["node"]["id"]
    dec = sdk.create_entity(
        "event", f"Source-prior decision {ns}", eventKind="decision")["node"]["id"]
    sdk.link_entities("consideredIn", opt_a, dec)
    sdk.link_entities("consideredIn", opt_b, dec)
    sdk.link_entities("selectedIn", opt_a, dec)

    url_t0 = f"https://example.org/16990/rank-t0-{ns}"
    url_t1 = f"https://example.org/16990/rank-t1-{ns}"
    sdk.register_source(url_t0, "web", tier="T0")
    sdk.register_source(url_t1, "web", tier="T1")
    ev_t0 = sdk._create_point(
        "statement", f"T0 evidence for A {ns}",
        extractedFrom=url_t0, status="live", dedup=False)["id"]
    ev_t1 = sdk._create_point(
        "statement", f"T1 evidence for B {ns}",
        extractedFrom=url_t1, status="live", dedup=False)["id"]
    sdk._create_operator("IMPL", ev_t0, [opt_a], direction="->")
    sdk._create_operator("IMPL", ev_t1, [opt_b], direction="->")

    g = sdk._get_proj().g

    def _snapshot():
        nodes = g.ro_query(
            "MATCH (n) WHERE n:Point OR n:Subject OR n:Object OR n:Event "
            "RETURN coalesce(n.id, n.eventId), n.confidence, n.posterior_alpha, "
            "       n.posterior_beta, n.ep_alpha, n.ep_beta, n.ep_dirty, "
            "       n.ep_dirty_at, n.ep_version, n.baseline_set, "
            "       n.baseline_source, n.baseline_alpha, n.baseline_beta, "
            "       n.inherited_at, n.credibility, n.baseline_system_default "
            "ORDER BY coalesce(n.id, n.eventId)").result_set
        edges = g.ro_query(
            "MATCH (a)-[r:IMPL|NAND]->(b) "
            "RETURN coalesce(a.id, a.eventId), coalesce(b.id, b.eventId), "
            "       r.msg_alpha, r.msg_beta, r.back_msg_alpha, r.back_msg_beta "
            "ORDER BY coalesce(a.id, a.eventId), coalesce(b.id, b.eventId)"
        ).result_set
        meta = g.ro_query("MATCH (m:EpMeta) RETURN m.ep_version").result_set
        return repr((nodes, edges, meta, sorted(sdk._evidence.items()),
                     sorted(sdk._dirty_roots)))

    before = _snapshot()
    ranked = sdk._rank_options(dec)
    assert _snapshot() == before, (
        "rank_options mutated committed graph state for freshly sourced "
        "evidence Points")

    rows = {row["option_id"]: row for row in ranked["options"]}
    assert rows[opt_a]["confidence"] > rows[opt_b]["confidence"]
    assert rows[opt_b]["confidence"] > 0.5
    assert rows[opt_a]["confidence"] != pytest.approx(0.5)
