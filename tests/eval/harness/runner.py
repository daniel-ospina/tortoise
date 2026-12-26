"""W3 harness runner (issue #2099 W3-a) — hermetic REAL-seam replay.

Replays the committed Cat-34-style corpus through the REAL product seams:

* **write path** — fixture turns render to the ``pi`` store shape, round-trip
  through the REAL ``session_import`` parser, then land via the REAL
  ``capture_session`` write path (deterministic M2 echo lane in CI via
  ``TORTOISE_SESSION_LLM_MOCK=1`` + ``TORTOISE_SESSION_EXTRACTOR=m2``; the
  LLM product lane otherwise).
* **recall path** — continuity READER sessions query the pair's graph with
  the REAL ``recall_state``; the surfaced content grades the reader cell.
* **reflex decision seam** — the graded seam for the know_to_ask / push
  suites.  ``config.reflex`` selects the lane: ``graded`` replays every user
  turn through the REAL ``tortoise.volunteer.decide`` reflex (the product's
  own decision layer, real hybrid search) after an **EP warm-start** on the
  graded cell, and grades the injected pointers in the harness vocabulary;
  ``null`` never injects (the honest pre-W4 baseline, kept for debug runs
  and for the record of the first numbers).  #8125 flipped the default to
  ``graded`` — the standing kta / false-fire bars are only live under a
  graded-reflex baseline, so a null-reflex lane made them permanently
  inactive.

### EP warm-start (issue #8125)

A captured cell carries NO persisted prior in the deterministic echo lane:
``_promote_and_dream`` no-ops when the extractor minted no claim/operator,
so every point reads the Beta(1,1) neutral 0.5 and the reflex's 0.7 EP gate
can never pass — the named under-fire class of the first graded measurement
(4 of 4 know-to-ask turns missed at ``d1f2d345c``).  ``ep_warm_start`` gives
the graded cell the epistemic state the product write path builds: the
canonical #2199 ``system-default`` starting belief (Beta(3,1)) on every live
belief point that has no persisted prior, then the REAL EP pass
(``sdk.dream(mode="full")``) so operator structure propagates.  It is
applied to the GRADED cells only (a null-reflex lane injects nothing, so
there is nothing for a posterior to decide) and it never overwrites a
persisted prior.

Cells: each session replays into a hermetic per-run graph keyed by its
CELL (team name for the isolation suite, the continuity pair's writer id,
else the session id) — per-team/per-pair graphs make the source-isolation
gate (E2E-4, this issue's own pass gate) assert the rig's routing, and the
multi-turn writer/reader continuity pairs share one graph.

Run topology mirrors write_path/runner.py (preflight → replay → grade →
aggregate → compare → receipt; the umbrella aggregates receipts, never exit
codes; a skipped session never counts as pass).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # harness pkg
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # tests/

from eval.harness import corpus, grading, schema
from eval.write_path import runner as wp

HARNESS_DIR = corpus.HARNESS_DIR
REPO_ROOT = HARNESS_DIR.parent.parent.parent

# The mechanical grading protocol id — the deterministic graders (schema
# vocabulary + grading.py) are the "judge"; a change to either is a
# protocol change (protocol_bless), never a silent compare.
JUDGE_PIN = "w3-volunteering-memory-mechanical-v1"

RUN_STATUS_VALUES = frozenset({"pending", "completed", "failed"})
FAILURE_ORIGIN_VALUES = frozenset(
    {None, "runner_error", "hash_mismatch", "config_mismatch",
     "judge_pin_mismatch", "gate_regression"}
)

REPLAY_HARNESS = "pi"  # the seam's store shape for role/content conversations

# Reflex lanes (``config.reflex``).  ``graded`` = the real decision layer
# (tortoise.volunteer.decide) over an EP-warmed cell; ``null`` = never
# injects (the honest pre-#8125 baseline).
REFLEX_NULL = "null"
REFLEX_GRADED = "graded"
REFLEX_VALUES = frozenset({REFLEX_NULL, REFLEX_GRADED})

# The reflex's EP gate (tortoise.volunteer defaults) — the product bar the
# graded replay decides on.  Pinned here so a corpus replay states the exact
# gate it graded against instead of inheriting whatever the product default
# happens to be on the day.
REFLEX_MIN_CONFIDENCE = 0.7
REFLEX_MAX_POINTERS = 3


class RunError(Exception):
    """A harness-run control error (preflight, parser drift, replay fault)."""


def _env_posture() -> str:
    """The extractor posture comes from the ENV seam only: TORTOISE_SESSION_
    EXTRACTOR=m2 selects the deterministic echo lane; anything else is the
    LLM product lane.  A caller config may never relabel the run's posture."""
    if os.environ.get("TORTOISE_SESSION_EXTRACTOR", "").strip() == "m2":
        return "m2"
    return "llm"


def _cell_key(session_id: str, fixture: dict, gold: dict) -> str:
    """The graph cell a session replays into.

    * isolation suite — the team id (both teams' sessions keep SEPARATE
      graphs; routing is what the isolation grader asserts).
    * continuity suite — the WRITER session id (writer + reader share one
      graph so the reader's recall sees the writer's write-back).
    * otherwise — the session id itself.
    """
    team = fixture.get("team")
    if team:
        return f"org_{team}"
    if fixture.get("suite") == "continuity" or gold.get("suite") == "continuity":
        spec = (gold.get("continuity") or {})
        writer = spec.get("writer_session") or session_id
        return f"pair_{writer}"
    return f"sess_{session_id}"


def _session_graph(cells: dict[str, object], key: str, run_id: str) -> object:
    """Lazily open one hermetic per-cell graph (cached per run).

    Cell isolation is the E2E-4 rig property: each cell (team / pair /
    session) gets its OWN graph — server-namespace under TORTOISE_DB_URI,
    transient embedded file otherwise (mirrors write_path's hermetic SDK
    open, with the cell folded into the namespace).  A stale graph left by a
    CRASHED prior run with the same fixed run_id would contaminate grading
    (double sessionCaptured events), so server-lane graphs are wiped
    on-open (review round-1 P2)."""
    from tortoise.sdk import TortoiseSDK

    sdk = cells.get(key)
    if sdk is None:
        uri = os.environ.get("TORTOISE_DB_URI", "").strip()
        ns_slug = re.sub(r"[^a-zA-Z0-9_]", "", key)
        namespace = f"w3h_{run_id}_{ns_slug}"
        if uri and os.environ.get("TORTOISE_TEST_MODE") != "1":
            sdk = TortoiseSDK(namespace=namespace)
            # Wipe-on-open: a fresh run must never replay over a dead run's
            # graph (best-effort — a wipe failure surfaces at capture).
            import contextlib

            with contextlib.suppress(Exception):
                sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        else:
            tmp = Path(tempfile.mkdtemp(prefix="w3h_graph_")) / f"{key}.db"
            sdk = TortoiseSDK(db_path=str(tmp), namespace=namespace)
        cells[key] = sdk
    return sdk


def _teardown_cells(cells: dict[str, object]) -> None:
    import contextlib

    for sdk in cells.values():
        with contextlib.suppress(Exception):
            sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        with contextlib.suppress(Exception):
            sdk.close()
    cells.clear()


def iso_sids_for(selected: list[str], root: Path, team: str) -> str | None:
    """The first SELECTED isolation session of a team (the graded result's
    key sid).  None when the team's isolation sessions were not selected."""
    for sid in selected:
        fixture = corpus.load_fixture(sid, root)
        if fixture.get("team") == team and fixture.get("suite") == "isolation":
            return sid
    return None


def _team_anchor_map(root: Path = HARNESS_DIR,
                     session_ids: list[str] | None = None) -> dict[str, list[str]]:
    """Team → anchors authored under that team, across the (optionally
    restricted) session set — isolation-gold team maps, write_back planted
    points, continuity reader_planted anchors.  The E2E-4 isolation gate
    probes a team's cell with the OTHER team's full authored set — Mercury,
    Atlas AND Orion (review round-1 P1 fix).  Sourced from the RUN's
    sessions only (round-2: holdout/reserved golds never leak probes into a
    BPRE gate run)."""
    per_team: dict[str, set[str]] = {}
    sids = corpus.session_ids(root) if session_ids is None else session_ids
    for sid in sids:
        fixture = corpus.load_fixture(sid, root)
        team = fixture.get("team")
        if not team:
            continue
        gold = corpus.load_gold(sid, root)
        suite = gold.get("suite")
        if suite == "isolation":
            for other, spec in (gold.get("teams") or {}).items():
                per_team.setdefault(other, set()).update(
                    (spec or {}).get("anchors", [])
                )
        elif suite == "write_back":
            per_team.setdefault(team, set()).update(
                (gold.get("write_back") or {}).get("planted_points", [])
            )
        elif suite == "continuity":
            per_team.setdefault(team, set()).update(
                (gold.get("continuity") or {}).get("reader_planted", [])
            )
    return {team: sorted(anchors) for team, anchors in per_team.items()}


# ── Pre-flight (mirrors write_path; harness corpus surface) ────────────────

def preflight(root: Path = HARNESS_DIR, *, posture: str = "llm") -> dict:
    """Corpus integrity + baseline readiness before a run.  Returns
    {"ok", "issues", "fixtures_hash", "baseline"}."""
    issues: list[str] = []
    verification = corpus.verify_manifest(root)
    if not verification["ok"]:
        if verification["malformed"]:
            issues.append(f"manifest verification failed: {verification['malformed']}")
        for rel in verification["missing"]:
            issues.append(f"manifest verification failed: missing {rel}")
        for rel in verification["extra"]:
            issues.append(f"manifest verification failed: extra {rel}")
        for rel in verification["mismatched"]:
            issues.append(f"manifest verification failed: mismatched {rel}")
    for sid in corpus.session_ids(root):
        fixture = corpus.load_fixture(sid, root)
        gold = corpus.load_gold(sid, root)
        issues.extend(f"fixture {sid}: {i}" for i in schema.validate_fixture(fixture))
        issues.extend(f"gold {sid}: {i}" for i in schema.validate_gold(gold, fixture))
        issues.extend(
            f"{sid}: {i}"
            for i in schema.fixture_gold_consistent(fixture, gold, sid)
        )
        if gold.get("suite") in ("know_to_ask", "push") and not gold.get("per_turn"):
            issues.append(f"gold {sid}: suite {gold.get('suite')} requires per_turn labels")
        # Continuity pairing: a reader fixture's gold must name an EXISTING
        # writer fixture, and a writer fixture must have a reader.
        cont = (gold.get("continuity") or {})
        writer_session = cont.get("writer_session")
        if (fixture.get("suite") == "continuity" and writer_session
                and writer_session not in corpus.session_ids(root)):
            issues.append(
                f"gold {sid}: continuity writer {writer_session!r} not in corpus"
            )
        if fixture.get("writer") and gold.get("suite") == "continuity":
            reader_sid = sid.replace("writer", "reader")
            if reader_sid not in corpus.session_ids(root):
                issues.append(f"fixture {sid}: writer has no reader session {reader_sid}")
    n = len(corpus.session_ids(root))
    n_holdout = len(corpus.holdout_ids(root))
    if n and (n_holdout / n) < 0.05:
        issues.append(f"holdout set too small: {n_holdout}/{n} < 5%")
    # Both teams' isolation fixtures must be present in the GATE corpus
    # (non-holdout — round-2 P2: a holdout-pinned team fixture must not
    # satisfy the preflight while the BPRE run loses that leak direction;
    # the run itself enforces every mode-corpus team grades).
    teams = set()
    for sid in corpus.session_ids(root):
        if sid in corpus.holdout_ids(root):
            continue
        fixture = corpus.load_fixture(sid, root)
        if fixture.get("team") and fixture.get("suite") == "isolation":
            teams.add(fixture.get("team"))
    if len(teams) < 2:
        issues.append(
            f"isolation suite needs ≥ 2 teams in the gate corpus (found {sorted(teams)})"
        )
    # Suite-denominator floor (review round-1 P1/C): every suite present in
    # the corpus must grade a NON-EMPTY denominator on the gate corpus — a
    # suite with no demands trivially scores its floor (a 0-denominator
    # minimize rate collapses to WORST, but the corpus must still exercise
    # each suite so no suite is silently absent from the gate).
    suite_denominators: dict[str, bool] = {}
    for sid in corpus.session_ids(root):
        if sid in corpus.holdout_ids(root):
            continue
        fixture = corpus.load_fixture(sid, root)
        suite = fixture.get("suite")
        suite_denominators.setdefault(suite, False)
        if suite in ("know_to_ask", "push"):
            suite_denominators[suite] = suite_denominators[suite] or any(
                e.get("should_retrieve") for e in
                (corpus.load_gold(sid, root).get("per_turn") or [])
            )
        elif suite == "write_back":
            suite_denominators[suite] = suite_denominators[suite] or bool(
                (corpus.load_gold(sid, root).get("write_back") or {})
                .get("planted_points")
            )
        elif suite == "continuity":
            suite_denominators[suite] = suite_denominators[suite] or bool(
                (corpus.load_gold(sid, root).get("continuity") or {})
                .get("reader_planted")
            )
    for suite, exercised in suite_denominators.items():
        if suite == "isolation":
            # Isolation's graded demand is the cross-team probe surface —
            # exercised whenever ≥ 2 teams are in the gate corpus (checked
            # above); its metric is a raw violation count.
            exercised = exercised or len(teams) >= 2
        if not exercised:
            issues.append(
                f"gate corpus suite {suite!r} has no graded demand "
                "(0-denominator — the metric is vacuous; author the suite "
                "so it exercises the graded surface)"
            )
    fixtures_hash = corpus.compute_fixtures_hash(root)
    baseline = corpus.load_baseline(root, posture=posture)
    baseline_issues = schema.validate_baseline(baseline)
    if baseline_issues:
        issues.extend(f"baseline ({posture}): {i}" for i in baseline_issues)
    if baseline.get("fixtures_hash") != fixtures_hash:
        issues.append(
            "baseline.fixtures_hash != on-disk corpus hash "
            f"({baseline.get('fixtures_hash')} vs {fixtures_hash}) — corpus drift"
        )
    cfg_posture = (baseline.get("config") or {}).get("extractor_posture")
    if cfg_posture != posture:
        issues.append(
            f"baseline config posture {cfg_posture!r} != run posture {posture!r}"
        )
    return {
        "ok": not issues,
        "issues": issues,
        "fixtures_hash": fixtures_hash,
        "baseline": baseline,
    }


# ── Snapshot + recall helpers (REAL seams) ─────────────────────────────────

def snapshot_points(sdk, session_id: str) -> list[dict]:
    """The session's memory points (points stamped with the session's
    sessionCaptured eventId, excluding the episodic turn echo — same surface
    write_path/runner.snapshot_session reads; ported to return points only)."""
    snap = wp.snapshot_session(sdk, session_id)
    return snap["points"]


def recall_texts(sdk, query: str, *, limit: int = 8) -> list[str]:
    """Real recall_state over the cell graph → the surfaced content texts."""
    results = sdk._recall_state(query=query, limit=limit)
    texts: list[str] = []
    for result in results:
        content = result.get("content")
        if isinstance(content, str) and content.strip():
            texts.append(content)
    return texts


def cell_points(sdk) -> list[dict]:
    """ALL points in a cell graph (no session filter) — the isolation
    grading surface.  A leak is OTHER-team content anywhere in my team's
    cell graph; per-session eventId snapshots would hide a misrouted write
    (team B content written into team A's graph still stamps team B's
    eventId), so the isolation pass reads the whole cell."""
    proj = sdk._get_proj()
    # Share write_path's projection — cell_points reads the WHOLE cell (no eids
    # filter) but must never re-declare the column list: a private copy drifted
    # to 9 columns when is_operator landed and broke every isolation pass
    # (ValueError: not enough values to unpack (expected 10, got 9)).
    rows = proj.g.query(
        f"MATCH (p:Point) RETURN {wp.MEMORY_ROW_COLUMNS}"
    ).result_set
    points: list[dict] = []
    for row in rows:
        point = wp._row_to_point(row)
        points.append(point)
    return points


# ── The graded reflex lane (issue #8125) ──────────────────────────────

#: Live belief points that carry content are the reflex's candidate pool
#: (structural/operator rows never fire — the volunteer pipeline's own
#: EXCLUDED_POOL_KINDS contract).  The warm-start seeds exactly the rows the
#: pipeline could decide on, and never a draft turn echo.
_WARM_START_CANDIDATE_CYPHER = (
    "MATCH (p:Point) "
    "WHERE (p.is_operator IS NULL OR p.is_operator = false) "
    "AND p.status = 'live' "
    "AND coalesce(p.baseline_set, false) = false "
    "AND p.posterior_alpha IS NULL "
    "AND p.content IS NOT NULL AND p.content <> '' "
    "RETURN p.id"
)


def ep_warm_start(sdk, *, log: list[str] | None = None) -> dict:
    """EP warm-start on a GRADED cell (issue #8125 — the named under-fire fix).

    The deterministic echo lane's capture mints no claim/operator, so
    ``_promote_and_dream`` no-ops and every point keeps the Beta(1,1) neutral
    0.5 posterior mean — below the reflex's 0.7 EP gate, so the reflex can
    never fire (measured 4 of 4 know-to-ask turns missed at ``d1f2d345c``).
    This restores the epistemic state the PRODUCT write path builds:

    1. **starting belief** — the canonical #2199 ``system-default`` prior
       (``credibility_prior(DECIDE_DEFAULT_CREDIBILITY)`` = Beta(3,1)) on
       every live belief point that has NO persisted prior.  A declared
       baseline is a documented prior-only state (``ep_measurement_state``:
       ``baseline``), read at its PRIOR mean by the gate — it is not a
       fabricated measurement, and it never overwrites a real one (the
       Cypher excludes ``baseline_set`` rows and persisted posteriors).
    2. **the real EP pass** — ``sdk.dream(mode="full")``, so any operator
       structure the lane DID mint propagates.  On an operator-less echo
       cell this is a scan (``scanned_count``), not a no-op-by-accident:
       the pass still runs and is reported.

    Returns a disclosure dict (seeded count + the dream result keys) that the
    run's notes/receipt carry — the warm-start is a protocol step, never a
    silent graph mutation.
    """
    log = log if log is not None else []
    # Lazy (the harness package is imported by hermetic schema tests that must
    # not pay the SDK import chain).
    from tortoise.source_credibility import credibility_prior

    proj = sdk._get_proj()
    rows = proj.g.query(_WARM_START_CANDIDATE_CYPHER).result_set
    alpha, beta = credibility_prior("medium")
    seeded = 0
    for (pid,) in rows:
        sdk._set_point_baseline(pid, alpha, beta, source="system-default")
        seeded += 1
    dreamed = sdk._dream(mode="full", require_calibration=False,
                        warm_start=True)
    disclosure = {
        "seeded": seeded,
        "prior": f"system-default Beta({alpha:g},{beta:g})",
        "dream_mode": dreamed.get("mode"),
        "dream_affected": dreamed.get("total_affected"),
        "dream_scanned": dreamed.get("scanned_count"),
        "dream_converged": dreamed.get("converged_all"),
    }
    log.append(
        f"EP warm-start: {seeded} live belief point(s) seeded with the "
        f"#2199 {disclosure['prior']} starting belief; EP pass "
        f"mode={disclosure['dream_mode']} "
        f"affected={disclosure['dream_affected']} "
        f"scanned={disclosure['dream_scanned']}"
    )
    return disclosure


def replay_reflex(sdk, turns: list[dict], *, log: list[str] | None = None
                  ) -> dict[int, list[str]]:
    """Replay the turn window through the REAL reflex → injected pointers.

    One ``volunteer.decide`` call per USER turn with the window so far (the
    product's own per-turn shape), carrying the canonical prior-context block
    forward so cross-turn re-mention suppression is exercised exactly as in
    the product.  Returns the harness's ``injected`` vocabulary:
    ``{fixture-turn-index: [point ids]}``.
    """
    log = log if log is not None else []
    from tortoise.volunteer import build_block, decide

    proj = sdk._get_proj()
    window: list[dict] = []
    prior_context: str | None = None
    injected: dict[int, list[str]] = {}
    for index, turn in enumerate(turns, start=1):
        window.append(turn)
        if turn.get("role") != "user":
            continue
        decision = decide(
            proj, window, prior_context=prior_context,
            min_confidence=REFLEX_MIN_CONFIDENCE,
            max_pointers=REFLEX_MAX_POINTERS,
            _search_fn=sdk._tortoise_fts_query,
            # #12297: graded-reflex eval — the same re-owned-order seam as the
            # product read; a re-picked page would move the injected pointer set.
            _search_kwargs={"_rerank_candidates": False},
        )
        if not decision["fire"]:
            continue
        injected[index] = list(decision["pointer_ids"])
        prior_context = build_block(
            decision["pointers"],
            [{"label": p["label"], "band": "medium"}
             for p in decision["pointers"]],
        )
    log.append(
        f"graded reflex: fired on {len(injected)} turn(s) "
        f"(min_confidence={REFLEX_MIN_CONFIDENCE}, "
        f"max_pointers={REFLEX_MAX_POINTERS})"
    )
    return injected


def push_gold_grounding(gold: dict, points: list[dict]) -> dict:
    """Can this push session's gold express POINTER IDENTITY on the graph?

    ``grade_push`` scores precision/recall over gold pointer ids, so the gold
    must be able to name a real point.  A gold entry is graph-grounded when
    it is a mapping with a content ``anchor`` that resolves to a point in the
    cell, or a bare id that IS a point id in the cell.  The committed push
    gold carries the SYMBOLIC ids the corpus was written with
    (``pt_lumen_boundary`` …) — no point in any cell can ever mint them, so
    today the push suite grades fire/no-fire but not pointer identity.

    This is computed, never configured: the push precision floor activates on
    its own the moment the gold carries a resolvable anchor, and until then a
    0.000 push precision is disclosed as NOT EVALUABLE instead of reading as
    a quality regression the reflex could never have avoided.
    """
    point_ids = {p.get("id") for p in points if p.get("id")}
    contents = [
        (p.get("content") or "").lower() for p in points if p.get("content")
    ]
    total = 0
    grounded = 0
    for entry in gold.get("per_turn", []):
        for pointer in entry.get("pointers") or []:
            total += 1
            if isinstance(pointer, dict):
                anchor = (pointer.get("anchor") or "").strip().lower()
                if anchor and any(anchor in content for content in contents):
                    grounded += 1
            elif isinstance(pointer, str) and pointer in point_ids:
                grounded += 1
    return {"grounded": grounded, "total": total,
            "evaluable": bool(total) and grounded == total}


# ── Per-session replay + grade ─────────────────────────────────────────────

def replay_and_grade(
    session_id: str,
    fixture: dict,
    gold: dict,
    sdk,
    *,
    workdir: Path,
    log: list[str] | None = None,
    reflex: str = REFLEX_NULL,
) -> dict:
    """Replay ONE session through the real seams and grade it.

    Returns the session result dict consumed by schema.aggregate_metrics.
    ``sdk`` is the cell's SDK (the caller opened it — cell routing is the
    caller's job so pair/team sharing works).  ``reflex`` selects the
    know_to_ask / push lane: ``graded`` warms the cell's EP state and replays
    the REAL ``volunteer.decide`` reflex; ``null`` injects nothing.
    """
    log = log if log is not None else []
    suite = gold.get("suite")
    conversation = fixture["turns"]
    # Write path: real parser round-trip, then the REAL capture_session.
    parsed = wp.parse_roundtrip(
        session_id, conversation, REPLAY_HARNESS, workdir=workdir, log=log
    )
    capture = sdk._capture_session(
        parsed, session_id=session_id, harness=REPLAY_HARNESS
    )
    if capture.get("ok") is not True:
        raise RunError(
            f"session {session_id}: capture ok={capture.get('ok')} "
            f"(errors={capture.get('errors')})"
        )
    if suite in ("know_to_ask", "push"):
        # Reflex lane.  ``graded`` = the REAL decision layer over an
        # EP-warmed cell (#8125); ``null`` injects nothing (the honest
        # pre-W4 baseline, retained for debug runs and for the record of
        # the first numbers).
        injected: dict[int, list[str]] = {}
        warm_start: dict | None = None
        if reflex == REFLEX_GRADED:
            warm_start = ep_warm_start(sdk, log=log)
            injected = replay_reflex(sdk, conversation, log=log)
        else:
            log.append(
                f"{session_id}: null reflex — no pointers injected "
                "(debug lane; the graded reflex is the default)"
            )
        if suite == "know_to_ask":
            result = grading.grade_kta(session_id, gold, injected)
        else:
            result = grading.grade_push(session_id, gold, injected)
            # Disclosed per session: can this gold express pointer identity
            # at all?  (see push_gold_grounding — computed, never assumed)
            result["push_gold_grounding"] = push_gold_grounding(
                gold, cell_points(sdk)
            )
        result["capture_ok"] = True
        result["reflex"] = reflex
        result["injected"] = {str(k): v for k, v in injected.items()}
        if warm_start is not None:
            result["ep_warm_start"] = warm_start
        return result
    if suite == "write_back":
        points = snapshot_points(sdk, session_id)
        result = grading.grade_write_back(session_id, gold, points)
        result["capture_ok"] = True
        result["memory_point_count"] = len(points)
        return result
    if suite == "continuity":
        spec = (gold.get("continuity") or {})
        if fixture.get("writer"):
            # Writer cell: the decision lands via capture; nothing graded
            # on the writer turn itself (the READER cell is graded).
            result = {
                "session_id": session_id,
                "suite": "continuity",
                "continuity": {
                    "surfaced": 0, "total": 0,
                    "writer_session": session_id,
                },
                "emitted": True,
                "capture_ok": True,
            }
            return result
        queries = spec.get("reader_queries", [])
        if not queries:
            raise RunError(f"session {session_id}: reader has no reader_queries")
        transcript: list[str] = []
        for query in queries:
            transcript.extend(recall_texts(sdk, query))
        result = grading.grade_continuity(session_id, gold, transcript)
        result["capture_ok"] = True
        return result
    if suite == "isolation":
        # The write path runs here; the ISOLATION GRADE is a per-CELL
        # post-pass (run_benchmark grades each team cell once against the
        # whole cell graph — see cell_points).  The session result is
        # emitted-but-ungraded; the pass appends the graded result.
        return {
            "session_id": session_id,
            "suite": "isolation",
            "emitted": True,
            "capture_ok": True,
            "isolation": None,  # graded in the cell post-pass
        }
    raise RunError(f"session {session_id}: ungraded suite {suite!r}")


# ── The run ────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _git_head() -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if out.returncode == 0:
            return out.stdout.strip() or "unknown"
    except Exception:
        pass
    return "unknown"


def run_benchmark(
    *,
    root: Path = HARNESS_DIR,
    session_ids: list[str] | None = None,
    sdk=None,
    run_id: str | None = None,
    notes: list[str] | None = None,
    log: list[str] | None = None,
    reflex: str | None = None,
    config: dict | None = None,
    progress=None,
) -> dict:
    """Full harness run: preflight → cell replay → grade → aggregate.

    ``progress`` is an optional file-like for per-session progress lines
    (the llm product lane is slow; a silent run is undiagnosable).

    ``reflex`` overrides ``config.reflex`` (``null`` | ``graded``) — the
    graded lane (#8125) warms each graded cell's EP state and replays the
    REAL ``volunteer.decide`` reflex; the resolved value is what the run's
    config snapshot and the committed baseline compare on.

    Returns the run report (receipt-ready)::

        {"run_id", "date", "run_status", "verdict", "failure_origin",
         "commit", "corpus_hash", "judge_pin", "resolved_config", "cost_usd",
         "metrics", "session_results": [...], "notes": [...], "log": [...]}
    """
    log = log if log is not None else []
    run_id = run_id or f"w3h-{uuid.uuid4().hex[:12]}"
    notes = list(notes or [])
    env_posture = _env_posture()
    # A3 confound guard (issue indicator 2, plan §6.5): the m2 echo lane is
    # ONLY hermetic when the LLM seam is mocked — an m2-labeled run with an
    # ambient provider key but no mock would silently extract with the REAL
    # LLM (LLM data compared vs an m2 baseline — the exact confound the
    # harness exists to kill). Fail closed: m2 posture requires the mock.
    if env_posture == "m2" and os.environ.get("TORTOISE_SESSION_LLM_MOCK", "").strip().lower() != "1":
        raise RunError(
            "env posture m2 (TORTOISE_SESSION_EXTRACTOR=m2) requires "
            "TORTOISE_SESSION_LLM_MOCK=1 — without the mock seam an ambient "
            "provider key would run the real LLM (A3 confound); set both or "
            "unset EXTRACTOR"
        )
    resolved_config = dict(corpus.BASELINE_CONFIG)
    resolved_config.pop("extractor_posture", None)  # env owns the posture
    if reflex is not None:
        if reflex not in REFLEX_VALUES:
            # Fail closed BEFORE any graph work: an unknown lane string must
            # never silently take the default lane (a typo'd "grade" would
            # publish a null-reflex number under a graded label).
            return _failed_report(
                run_id, _now_iso(), _git_head(),
                corpus.compute_fixtures_hash(root), resolved_config,
                origin="runner_error",
                detail=f"unknown reflex lane {reflex!r} (expected one of "
                       f"{sorted(REFLEX_VALUES)})",
                log=log,
            )
        resolved_config["reflex"] = reflex
    if config is not None:
        config_posture = config.get("extractor_posture")
        if config_posture is not None and config_posture != env_posture:
            raise ValueError(
                "extractor_posture in config "
                f"({config_posture!r}) contradicts the env lane selector "
                f"({env_posture!r}) — the env seam owns the posture"
            )
        resolved_config.update(config)
    resolved_config["extractor_posture"] = env_posture
    # BPRE (default): the gate corpus EXCLUDES the pinned holdout fixtures
    # (the frozen evaluation set reserved for the W4 reflex).  --full opts
    # into the whole corpus (mode=full).
    hard_stop_usd = float(os.environ.get("HARD_STOP_USD", "0") or 0)
    if hard_stop_usd:
        notes.append(f"HARD_STOP_USD={hard_stop_usd} armed")
    date = _now_iso()
    commit = _git_head()

    pf = preflight(root, posture=env_posture)
    if not pf["ok"]:
        return _failed_report(
            run_id, date, commit, pf["fixtures_hash"], resolved_config,
            origin="hash_mismatch" if any(
                "corpus drift" in i or i.startswith("manifest verification failed")
                for i in pf["issues"]
            ) else "runner_error",
            detail="; ".join(pf["issues"][:8]), log=log,
        )
    baseline = pf["baseline"]
    fixtures_hash = pf["fixtures_hash"]
    run_mode = resolved_config.get("mode", "BPRE")
    if run_mode not in ("BPRE", "full"):
        # Fail-closed posture (round-3 P2): an unknown mode string must not
        # silently take the full-corpus branch (a typo'd 'bpre' would grade
        # the frozen W4 holdout).
        return _failed_report(
            run_id, date, commit, corpus.compute_fixtures_hash(root),
            resolved_config,
            origin="runner_error",
            detail=f"unknown mode {run_mode!r} (expected 'BPRE' or 'full')",
            log=log,
        )
    # mode_corpus = the MODE-IMPLIED session set (the comparison surface a
    # committed BPRE baseline is blessed against): BPRE excludes the pinned
    # holdout; full includes it.  Independent of any explicit session_ids.
    if run_mode == "BPRE":
        mode_corpus = [s for s in corpus.session_ids(root)
                       if s not in corpus.holdout_ids(root)]
    else:
        mode_corpus = corpus.session_ids(root)
    if session_ids is not None:
        selected = list(session_ids)
        partial = set(selected) != set(mode_corpus)
    else:
        selected = mode_corpus
        partial = False
    # holdout_excluded derives from the ACTUAL replay selection (review
    # round-2 P1): an explicit session_ids that includes pinned holdout
    # sessions must not bless/compare under a config claiming exclusion —
    # the audit record never lies about which fixtures produced the numbers.
    selected_holdout = set(selected) & set(corpus.holdout_ids(root))
    resolved_config["holdout_excluded"] = not bool(selected_holdout)
    if selected_holdout and run_mode == "BPRE":
        notes.append(
            "explicit session_ids includes pinned holdout fixtures "
            f"({sorted(selected_holdout)}) under mode=BPRE — the run's "
            "config records holdout_excluded=false (incomparable vs a BPRE "
            "committed baseline: config mismatch => inconclusive)"
        )
    elif session_ids is None and run_mode == "BPRE":
        notes.append(
            f"BPRE mode: {len(corpus.holdout_ids(root))} holdout fixtures "
            f"excluded; gate corpus = {len(selected)} sessions"
        )
    missing = [s for s in selected if s not in corpus.session_ids(root)]
    if missing:
        return _failed_report(
            run_id, date, commit, fixtures_hash, resolved_config,
            origin="runner_error", detail=f"unknown sessions: {missing}", log=log,
        )
    if partial:
        notes.append(
            "PARTIAL selection: explicit session_ids differs from the "
            f"mode-implied corpus ({len(selected)} of {len(mode_corpus)} "
            "sessions) — debug-only; the run is forced INCONCLUSIVE (never "
            "passes a committed baseline; a session-level excision would "
            "otherwise duck a one-fixture regression — round-3 P1)"
        )

    cells: dict[str, object] = {}
    session_results: list[dict] = []
    runner_errors: list[str] = []
    total_cost = 0.0
    cost_tracked = True
    try:
        workdir = Path(tempfile.mkdtemp(prefix=f"w3h_{run_id}_"))
        # Order continuity WRITERS before their READERS (a reader's recall
        # must see the writer's write-back): readers sort after everything
        # else; within a suite authoring order holds.
        def _reader_last(sid: str) -> tuple[int, str]:
            fx = corpus.load_fixture(sid, root)
            return (1 if fx.get("suite") == "continuity" and not fx.get("writer") else 0, sid)

        ordered = sorted(
            (s for s in corpus.session_ids(root) if s in selected),
            key=_reader_last,
        )
        for session_id in ordered:
            fixture = corpus.load_fixture(session_id, root)
            gold = corpus.load_gold(session_id, root)
            key = _cell_key(session_id, fixture, gold)
            cell_sdk = _session_graph(cells, key, run_id)
            try:
                result = replay_and_grade(
                    session_id, fixture, gold, cell_sdk,
                    workdir=workdir, log=log,
                    reflex=resolved_config["reflex"],
                )
                result["cell"] = key
                session_results.append(result)
                telemetry = {}
                notes.append(f"{session_id}: cell={key} suite={gold.get('suite')}")
                if progress is not None:
                    print(
                        f"[{date}] {session_id} ({gold.get('suite')}, "
                        f"cell={key}) ok", file=progress, flush=True
                    )
            except Exception as exc:
                runner_errors.append(
                    f"{session_id}: replay raised {type(exc).__name__}: {exc}"
                )
                telemetry = {}
                if progress is not None:
                    print(
                        f"[{date}] {session_id} raised "
                        f"{type(exc).__name__}: {exc}", file=progress, flush=True
                    )
            session_cost = telemetry.get("llm_cost_usd")
            if session_cost is None:
                cost_tracked = False
            else:
                total_cost += float(session_cost)
        # Isolation post-pass: grade each TEAM cell once against the WHOLE
        # cell graph (see cell_points) — the E2E-4 surface.  The violation
        # vocabulary is the UNION of the other team's anchors across the
        # mode corpus's suites (Mercury + Atlas + Orion — review round-1
        # P1).  Every mode-corpus team with isolation fixtures MUST grade —
        # a silently-skipped direction (review round-2 P1/P2) fails the run.
        team_anchors = _team_anchor_map(root, session_ids=mode_corpus)
        iso_teams = sorted({
            corpus.load_fixture(s, root).get("team")
            for s in mode_corpus
            if corpus.load_fixture(s, root).get("suite") == "isolation"
        })
        graded_teams: set[str] = set()
        for key in sorted(cells):
            if not key.startswith("org_"):
                continue
            team = key[len("org_"):]
            if team not in iso_teams:
                continue
            sid = iso_sids_for(ordered, root, team)
            if sid is None:
                # The team's cell exists but its isolation sessions were not
                # selected — the direction is ungraded; the runner error
                # below catches it (no silent skip).
                continue
            try:
                points = cell_points(cells[key])
                other_anchors = sorted(set(
                    anchor for other_team, anchors in team_anchors.items()
                    if other_team != team for anchor in anchors
                ))
                result = grading.grade_isolation_vs(
                    sid, points, own_team=team,
                    own_anchors=sorted(team_anchors.get(team, [])),
                    other_anchors=other_anchors,
                )
                result["cell"] = key
                result["capture_ok"] = True
                result["memory_point_count"] = len(points)
                # Replace the graded sid's ungraded placeholder (grade once
                # per cell); the SAME cell's other isolation sessions keep
                # their rows but are marked covered-by so the receipt never
                # shows a silently-ungraded isolation session (round-1 P2:
                # scoped to this cell's rows — never another team's).
                session_results = [
                    r for r in session_results if r["session_id"] != sid
                ]
                session_results.append(result)
                for r in session_results:
                    if (r.get("suite") == "isolation"
                            and r.get("isolation") is None
                            and r.get("cell") == key):
                        r["isolation"] = {"covered_by_cell": key}
                graded_teams.add(team)
                notes.append(
                    f"isolation {key}: own {result['isolation']['own_anchors_present']}/"
                    f"{result['isolation']['own_anchors_total']} present, "
                    f"{result['isolation']['other_anchors_probed']} other-team "
                    f"anchors probed, violations={result['isolation']['violations']}"
                )
            except Exception as exc:
                runner_errors.append(
                    f"isolation pass {key}: raised {type(exc).__name__}: {exc}"
                )
        ungraded_teams = sorted(set(iso_teams) - graded_teams)
        if ungraded_teams:
            runner_errors.append(
                f"isolation direction ungraded for mode-corpus teams "
                f"{ungraded_teams} (E2E-4 must fail LOUD, never silently "
                "lose a leak direction)"
            )
    finally:
        _teardown_cells(cells)

    # Run-level suite coverage (review rounds 1-2): the MODE-IMPLIED corpus's
    # suites must ALL be graded by this run — absolute, regardless of an
    # explicit session_ids (a partial selection that drops a suite would
    # read that suite's metric at its vacuous floor; the isolation suite's
    # raw count has no denominator to collapse, so dropping it must fail
    # LOUD, never pass).
    if not selected:
        runner_errors.append("no sessions selected for the run")
    graded_suites = {r.get("suite") for r in session_results if r.get("suite")}
    corpus_suites = {
        corpus.load_fixture(s, root).get("suite") for s in mode_corpus
    }
    missing_suites = sorted(corpus_suites - graded_suites)
    if missing_suites:
        runner_errors.append(
            f"run did not grade mode-corpus suites {missing_suites} "
            "(the mode-implied gate corpus must be fully graded — a dropped "
            "suite reads its metric at the vacuous floor; partial session_ids "
            "selections are debug-only and can never pass a committed baseline)"
        )

    if runner_errors:
        report = _failed_report(
            run_id, date, commit, fixtures_hash, resolved_config,
            origin="runner_error", detail="; ".join(runner_errors[:8]),
            log=log, session_results=session_results,
        )
        report["metrics"] = _safe_metrics(session_results)
        report["judge_pin"] = JUDGE_PIN
        return report

    metrics = schema.aggregate_metrics(session_results)
    log.append(
        "metrics: " + json.dumps({
            k: round(v, 4) if isinstance(v, float) else v
            for k, v in metrics.items()
        })
    )
    if resolved_config["reflex"] == REFLEX_NULL:
        notes.append(
            "no-reflex: know_to_ask/push graded on the NULL reflex (nothing "
            "injected) — the kta failure / push precision numbers are the "
            "honest pre-graded-reflex baseline; the standing kta/false-fire/"
            "push bars activate when a baseline is published with "
            "config.reflex=graded"
        )
    else:
        warm_starts = [r["ep_warm_start"] for r in session_results
                       if r.get("ep_warm_start")]
        notes.append(
            "graded-reflex: know_to_ask/push replayed through the REAL "
            f"volunteer.decide reflex (min_confidence={REFLEX_MIN_CONFIDENCE}, "
            f"max_pointers={REFLEX_MAX_POINTERS}) on EP-warmed cells; the "
            "standing kta / false-fire / push bars are LIVE under this "
            "baseline's config.reflex=graded (issue #8125)"
        )
        if warm_starts:
            notes.append(
                "EP warm-start: "
                + "; ".join(
                    f"{r['session_id']} seeded={r['ep_warm_start']['seeded']} "
                    f"prior={r['ep_warm_start']['prior']}"
                    for r in session_results if r.get("ep_warm_start")
                )
                + " — without it the cells carry no persisted prior and the "
                "0.7 EP gate reads the Beta(1,1) neutral 0.5 (the named "
                "under-fire class)"
            )
    # Push pointer identity: the gold must be able to NAME a real point for
    # ``grade_push``'s precision/recall to mean anything.  On the committed
    # corpus it names the symbolic ids the fixtures were authored with, so
    # precision is not EVALUABLE — disclosed here (and in the receipt) and
    # gated accordingly, never silently read as a quality regression.
    push_grounding = [
        r["push_gold_grounding"] for r in session_results
        if r.get("push_gold_grounding")
    ]
    push_grounded = bool(push_grounding) and all(
        g["evaluable"] for g in push_grounding
    )
    ungrounded = [r["session_id"] for r in session_results
                  if r.get("push_gold_grounding")
                  and not r["push_gold_grounding"]["evaluable"]]
    if ungrounded:
        notes.append(
            "push pointer identity NOT EVALUABLE: gold pointer ids resolve to "
            f"no point in the replay cell for {ungrounded} — the gold names "
            "the symbolic ids the fixtures were authored with "
            "(pt_lumen_boundary…), which no cell can mint. The push "
            "precision/recall numbers record honestly, and the standing push "
            "precision floor is not applied to this run (a floor whose "
            "signal does not exist cannot regress) — it activates "
            "automatically once the gold carries a resolvable content anchor "
            "(fix-wave: #9081)"
        )
    verdict = schema.compare_run(
        metrics, baseline,
        resolved_config=resolved_config,
        run_fixtures_hash=fixtures_hash,
        run_judge_pin=JUDGE_PIN,
        push_grounded=push_grounded,
    )
    failure_origin = None
    if verdict == schema.VERDICT_REGRESSION:
        failure_origin = "gate_regression"
    elif verdict == schema.VERDICT_INCONCLUSIVE:
        if fixtures_hash != baseline.get("fixtures_hash"):
            failure_origin = "hash_mismatch"
        elif resolved_config != baseline.get("config"):
            failure_origin = "config_mismatch"
        elif baseline.get("judge_pin") and baseline.get("judge_pin") != JUDGE_PIN:
            failure_origin = "judge_pin_mismatch"
        elif not (baseline.get("metrics") or {}):
            failure_origin = None  # first-run-pending
    # Round-3 P1: a PARTIAL selection (explicit session_ids ≠ the
    # mode-implied corpus) is NEVER a surface-valid comparison — a
    # within-suite session excision would otherwise duck a one-fixture
    # regression with a byte-identical config (P3 widening: subset metrics
    # are not comparable against full-corpus aggregates in EITHER
    # direction, so a would-be REGRESSION is inconclusive too, never a
    # misleading gate_regression).
    if partial and verdict != schema.VERDICT_INCONCLUSIVE:
        verdict = schema.VERDICT_INCONCLUSIVE
        failure_origin = "config_mismatch"  # selection ≠ blessed corpus
        notes.append(
            "partial-selection run forced INCONCLUSIVE (config_mismatch): "
            "the selection does not reproduce the mode-implied gate corpus"
        )
    if not cost_tracked:
        notes.append(
            "cost not tracked: the capture seam reported no llm_cost_usd — "
            "receipt cost_usd is 0.0 with this note, never a silently-fake "
            "measured figure"
        )
    return {
        "run_id": run_id,
        "date": date,
        "run_status": "completed",
        "verdict": verdict,
        "failure_origin": failure_origin,
        "commit": commit,
        "corpus_hash": fixtures_hash,
        "judge_pin": JUDGE_PIN,
        "resolved_config": resolved_config,
        "cost_usd": round(total_cost, 6),
        "metrics": metrics,
        "session_results": session_results,
        "reflex_gate": {
            "reflex": resolved_config["reflex"],
            "min_confidence": REFLEX_MIN_CONFIDENCE,
            "max_pointers": REFLEX_MAX_POINTERS,
            "push_pointer_identity_evaluable": push_grounded,
            "push_bar_applied": bool(
                resolved_config["reflex"] == REFLEX_GRADED and push_grounded
            ),
            "kta_bar_applied": resolved_config["reflex"] == REFLEX_GRADED,
        },
        "notes": notes,
        "log": log,
    }


def _safe_metrics(session_results: list[dict]) -> dict:
    if not session_results:
        return {}
    return schema.aggregate_metrics(session_results)


def _failed_report(
    run_id: str, date: str, commit: str, fixtures_hash: str,
    resolved_config: dict, *, origin: str, detail: str,
    log: list[str] | None = None, session_results: list[dict] | None = None,
) -> dict:
    log = log or []
    log.append(f"failed: {detail}")
    return {
        "run_id": run_id,
        "date": date,
        "run_status": "failed",
        "verdict": schema.VERDICT_INCONCLUSIVE,
        "failure_origin": origin,
        "commit": commit,
        "corpus_hash": fixtures_hash,
        "judge_pin": None,
        "resolved_config": resolved_config,
        "cost_usd": 0.0,
        "metrics": {},
        "session_results": session_results or [],
        "notes": [],
        "log": log,
    }


# ── Receipt (same shape discipline as write_path §6.6) ─────────────────────

def build_receipt(report: dict, *, justification: str | None = None) -> dict:
    receipt = {
        "receipt_version": 1,
        "run_id": report.get("run_id"),
        "date": report.get("date"),
        "run_status": report.get("run_status"),
        "verdict": report.get("verdict"),
        "failure_origin": report.get("failure_origin"),
        "commit": report.get("commit"),
        "corpus_hash": report.get("corpus_hash"),
        "judge_pin": report.get("judge_pin"),
        "resolved_config": report.get("resolved_config"),
        "cost_usd": report.get("cost_usd"),
        "metrics": report.get("metrics"),
        "reflex_gate": report.get("reflex_gate"),
        "justification": justification,
        "session_results": [
            {
                "session_id": r["session_id"],
                "suite": r["suite"],
                "cell": r.get("cell"),
                "emitted": r["emitted"],
                "capture_ok": r.get("capture_ok"),
                "kta": r.get("kta"),
                "false_fire": r.get("false_fire"),
                "push": r.get("push"),
                "write_back": r.get("write_back"),
                "continuity": r.get("continuity"),
                "isolation": r.get("isolation"),
                "memory_point_count": r.get("memory_point_count"),
                # #8125: the graded lane's own evidence — which reflex ran,
                # what it injected per turn, and the EP warm-start that made
                # the decision possible.  An auditor must be able to re-read
                # the decision, not just the aggregate.
                "reflex": r.get("reflex"),
                "injected": r.get("injected"),
                "ep_warm_start": r.get("ep_warm_start"),
                "push_gold_grounding": r.get("push_gold_grounding"),
            }
            for r in report.get("session_results", [])
        ],
        # First-class elision marker (second-model P2): a receipt built from
        # a report with no per-session rows says so EXPLICITLY — the marker
        # is produced by the builder, never hand-authored.
        "session_results_elided": not bool(report.get("session_results")),
        "notes": report.get("notes", []),
        "log": report.get("log", []),
    }
    return receipt


def validate_receipt(receipt: dict) -> list[str]:
    issues: list[str] = []
    if not isinstance(receipt, dict):
        return ["receipt: not an object"]
    for key in ("run_id", "date", "commit", "corpus_hash", "judge_pin"):
        value = receipt.get(key)
        if key == "judge_pin":
            if receipt.get("run_status") == "completed" and (
                not isinstance(value, str) or not value.strip()
            ):
                issues.append("receipt.judge_pin: completed run requires a pinned judge")
        elif not isinstance(value, str) or not value.strip():
            issues.append(f"receipt.{key}: expected a non-empty string, got {value!r}")
    if receipt.get("run_status") not in RUN_STATUS_VALUES:
        issues.append(f"receipt.run_status: unexpected {receipt.get('run_status')!r}")
    if receipt.get("verdict") not in schema.VERDICT_VALUES:
        issues.append(f"receipt.verdict: unexpected {receipt.get('verdict')!r}")
    origin = receipt.get("failure_origin")
    if origin not in FAILURE_ORIGIN_VALUES:
        issues.append(
            f"receipt.failure_origin: unexpected {origin!r}"
        )
    metrics = receipt.get("metrics")
    if not isinstance(metrics, dict):
        issues.append("receipt.metrics: expected an object")
    elif receipt.get("run_status") == "completed":
        missing = sorted(schema.METRIC_VALUES - set(metrics))
        if missing:
            issues.append(f"receipt.metrics: completed run missing metrics {missing}")
    # Evidentiality (review round-2 P2): a COMPLETED run's receipt must
    # carry per-session rows an auditor can tie to the aggregate metrics —
    # empty session_results on a completed receipt is only legal with an
    # explicit elision marker (the pre-persistence llm-lane receipt).
    session_rows = receipt.get("session_results")
    elided = receipt.get("session_results_elided")
    if receipt.get("run_status") == "completed":
        if elided is not None and not isinstance(elided, bool):
            issues.append("receipt.session_results_elided: expected a boolean")
        if (not isinstance(session_rows, list)
                or (not session_rows and elided is not True)):
            issues.append(
                "receipt.session_results: completed run requires per-session "
                "rows (or an explicit session_results_elided=true marker)"
            )
    elif not isinstance(session_rows, list):
        issues.append("receipt.session_results: expected a list")
    if not isinstance(receipt.get("resolved_config"), dict):
        issues.append("receipt.resolved_config: expected an object")
    # #8125: the reflex gate block states which standing bars the run applied
    # (and why a bar was not applicable) — a publish artifact must say so,
    # never leave a reader inferring it from the metric values.
    gate = receipt.get("reflex_gate")
    if gate is not None:
        if not isinstance(gate, dict):
            issues.append("receipt.reflex_gate: expected an object or null")
        else:
            if gate.get("reflex") not in REFLEX_VALUES:
                issues.append(
                    f"receipt.reflex_gate.reflex: unexpected {gate.get('reflex')!r}"
                )
            for key in ("push_pointer_identity_evaluable", "push_bar_applied",
                        "kta_bar_applied"):
                if not isinstance(gate.get(key), bool):
                    issues.append(f"receipt.reflex_gate.{key}: expected a boolean")
            if gate.get("push_bar_applied") and not gate.get(
                    "push_pointer_identity_evaluable"):
                issues.append(
                    "receipt.reflex_gate: push precision floor claimed applied "
                    "while the gold is not graph-grounded"
                )
    if isinstance(receipt.get("cost_usd"), bool) or not isinstance(
        receipt.get("cost_usd"), (int, float)
    ):
        issues.append("receipt.cost_usd: expected a number")
    elif receipt.get("cost_usd") < 0:
        issues.append(f"receipt.cost_usd: expected >= 0, got {receipt.get('cost_usd')!r}")
    return issues


# ── CLI ────────────────────────────────────────────────────────────────────

def _write_json(path: Path, doc: dict) -> None:
    path.write_text(
        (json.dumps(doc, indent=2, sort_keys=True) + "\n"), encoding="utf-8"
    )


def _bless_main(root: Path, posture: str, justification: str, run_id: str | None,
                corpus_bless: bool, protocol_bless: bool, notes: list[str],
                reflex: str | None = None) -> int:
    """--bless: run (if needed) then bless the run's metrics into the
    posture's committed baseline."""
    baseline_path = corpus.baseline_path(root, posture=posture)
    pending = corpus.load_baseline(root, posture=posture)
    # No pre-emptive block here: bless_baseline's guards are authoritative
    # (drift / config-mismatch / inconclusive raise; a regression re-publish
    # records its verdict in history per the fix-wave protocol).  A re-bless
    # MUST carry a justification naming the correction.
    report = None
    last_log: list[str] = []
    for attempt in range(1, 4):
        report = run_benchmark(root=root, run_id=run_id, notes=notes,
                               reflex=reflex, progress=sys.stderr)
        last_log = report.get("log", [])
        if report["run_status"] == "completed":
            break
        flake = any(
            "no JSON block" in line or "S2 failed" in line or "capture ok=False" in line
            for line in last_log
        )
        if not flake:
            break  # deterministic failure — retrying won't help
        print(
            f"run attempt {attempt} hit a capture flake (LLM extraction); "
            f"retrying the whole hermetic run (attempt {attempt + 1}/3)",
            file=sys.stderr,
        )
    if report["run_status"] != "completed":
        print(
            f"run failed ({report['failure_origin']}): "
            + "; ".join(last_log[-4:])
        )
        return 2
    try:
        # failure_classes names ACTUAL failure signals (second-model P3):
        # the null-reflex class when the reflex seam is null, plus any
        # session-level failures from the run — never the operational notes.
        failure_classes = []
        if report.get("resolved_config", {}).get("reflex") == "null":
            failure_classes.append("no-reflex")
        gate = report.get("reflex_gate") or {}
        if (report.get("resolved_config", {}).get("reflex") == "graded"
                and not gate.get("push_pointer_identity_evaluable")):
            # The graded measurement's own finding, named at publish time
            # (fix-wave protocol): the push suite grades fire/no-fire, but
            # pointer IDENTITY is ungradeable on the committed gold, so the
            # push precision floor is not applied to this run.
            failure_classes.append(
                "push-identity-not-evaluable: gold pointer ids are symbolic "
                "and resolve to no cell point — grade_push precision/recall "
                "record honestly, the push precision floor is not applied "
                "(fix-wave: the gold needs content anchors)"
            )
        failure_classes.extend(
            line for line in report.get("log", [])
            if "raised" in line or "capture ok=False" in line
        )
        blessed = schema.bless_baseline(
            pending, {
                "date": report["date"],
                "fixtures_hash": report["corpus_hash"],
                "judge_pin": report["judge_pin"],
                "config": report["resolved_config"],
                "metrics": report["metrics"],
                "failure_classes": failure_classes[:4],
            },
            justification=justification,
            corpus_bless=corpus_bless, protocol_bless=protocol_bless,
        )
    except ValueError as exc:
        print(f"bless rejected: {exc}")
        return 3
    _write_json(baseline_path, blessed)
    # Persist the validated receipt NEXT TO the bless (the publish artifact
    # pins the run that PRODUCED the blessed numbers — never a later,
    # jitter-different replay).
    receipt = build_receipt(report, justification=justification)
    receipt_issues = validate_receipt(receipt)
    if receipt_issues:
        print("RECEIPT ISSUES: " + "; ".join(receipt_issues))
        return 3
    receipts_dir = corpus.RECEIPTS_DIR
    receipts_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = receipts_dir / f"w3h-{report['run_id']}.json"
    _write_json(receipt_path, receipt)
    print(
        f"blessed {baseline_path.name}: "
        + json.dumps({
            k: round(v, 4) if isinstance(v, float) else v
            for k, v in report["metrics"].items()
        })
    )
    print(f"receipt: {receipt_path}")
    return 0


def _main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    run_only = not any(
        flag in args for flag in
        ("--bless", "--compare", "--bless-corpus", "--bless-protocol")
    )
    if "--compare" in args or run_only:
        progress = None
        if "--progress" in args:
            progress = sys.stderr
        run_config = None
        if "--full" in args:
            run_config = {"mode": "full"}  # include the pinned holdout
        report = run_benchmark(progress=progress, config=run_config,
                               reflex=_arg_value(args, "--reflex"))
        print(
            f"run {report['run_id']}: status={report['run_status']} "
            f"verdict={report['verdict']} origin={report['failure_origin']}"
        )
        print(
            "metrics: " + json.dumps({
                k: round(v, 4) if isinstance(v, float) else v
                for k, v in report["metrics"].items()
            })
        )
        if report["run_status"] != "completed":
            print("log: " + "; ".join(report["log"][-5:]))
            # Exit-code contract (aligned with W2-b; review round-1 P2):
            # 1 = gate failure / runner error (CI must fail), 2 =
            # inconclusive (not a pass, but nothing regressed — pending
            # first-run or cross-config compare).  Never 0 for either.
            return 1
        receipt = build_receipt(report)
        issues = validate_receipt(receipt)
        if issues:
            print("RECEIPT ISSUES: " + "; ".join(issues))
            return 1
        if report["verdict"] == schema.VERDICT_PASS:
            return 0
        if report["verdict"] == schema.VERDICT_REGRESSION:
            return 1  # gate regression — CI fails
        return 2  # inconclusive (pending / config / hash / pin mismatch)
    if "--bless" in args or "--bless-corpus" in args or "--bless-protocol" in args:
        posture = "m2" if os.environ.get("TORTOISE_SESSION_EXTRACTOR") == "m2" else "llm"
        justification = _arg_value(args, "--justification")
        if not justification:
            print("--bless requires --justification <text>")
            return 3
        return _bless_main(
            HARNESS_DIR, posture, justification,
            run_id=_arg_value(args, "--run-id"),
            corpus_bless="--bless-corpus" in args,
            protocol_bless="--bless-protocol" in args,
            notes=["blessed via CLI"],
            reflex=_arg_value(args, "--reflex"),
        )
    print(__doc__)
    return 0


def _arg_value(args: list[str], flag: str) -> str | None:
    try:
        index = args.index(flag)
    except ValueError:
        return None
    if index + 1 < len(args):
        return args[index + 1]
    return None


if __name__ == "__main__":
    raise SystemExit(_main())
