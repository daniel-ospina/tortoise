"""W2-b write-path benchmark runner (issue #2098, epic #2080 W2-b).

Replays the committed planted-gold corpus (W2-a, merged via #2155) through
the REAL session→graph write path and grades the written graph against the
sealed gold:

    preflight → per-session replay (store-file render → REAL session-import
    parser round-trip → SDK ``capture_session`` on a hermetic graph → dream
    EP pass) → mechanical grading (grading.py, authoritative) → aggregate
    the canonical 6-metric vocabulary → ``--compare`` verdict vs the
    committed baseline (schema.compare_run) → validated receipt.

Blindness / grading discipline:

* **Mechanical checks are authoritative** over judge output (issue grading
  hierarchy).  BPRE (the default mode) runs the mechanical arm only and
  records ``JUDGE_PIN_MECHANICAL`` — numbers are publishable against a
  pinned judge (the schema requires non-null judge_pin on publish).
  ADDITIVE (issue #5085, D14 "two-number split"): ``--judge semantic`` runs
  the blind banded judge BESIDE the mechanical arm and records a
  ``semantic_judge`` block (per-unit bands + band-weighted score + band
  distribution + its own ``SEMANTIC_JUDGE_PIN``).  It is opt-in, refused on
  the deterministic m2 posture, and never enters ``metrics`` — the judged
  lane cannot silently enter the CI gate.  (The earlier note that the
  salience judge was "not yet wired" is now stale: the BLIND banded arm is
  the wired one; the older FULL/PARTIAL/ABSENT ``SalienceJudge`` remains the
  unit-tested protocol from #2098 and is not what the runner invokes.)
  ADDITIVE (issue #5106): an OPTIONAL deterministic first-stage pre-screen
  (``--prescreen lexical|nli|jev``, OFF by default) may short-circuit only the
  confident ends (``same_fact`` / ``likely_not``) before the LLM judge sees
  them.  It fails OPEN (an abstain/error/unavailable result goes to the LLM
  judge; no unit is ever dropped), it is not an exemption from the §J4
  blindness guard, and with it off the receipt block is byte-identical to
  the #5085 shape.  It reuses the already-declared ``embeddings`` extra —
  no dependency is added (see ``prescreen.py`` for the recorded decision).
  ``jev`` (the owner's 2026-09-27 answer on #5106) asks the closed-schema
  decision seam (``tortoise/s2_decision_seam.py``, the ``nli-v3`` rung) instead
  of a generation LLM or a downloaded checkpoint; it fails OPEN when no
  credential resolves.
  ``runner prescreen-audit`` measures it offline over any judged receipt
  produced WITHOUT the pre-screen — a receipt that already ran the screen
  carries the screen's own verdict on those units, so they are excluded from
  the reported agreement (auditing them would score the screen against
  itself; see ``audit_receipt``).
* **Verbatim control lane**: every session's gold is ALSO graded against a
  control memory (the conversation written back verbatim).  Control macro
  survival is 1.0 by construction; anything less is a CORPUS/GRADER bug
  (the anchor is not recoverable from the verbatim transcript) and aborts
  the run as a runner_error — the pre-flight never lets a broken corpus
  silently punish (or flatter) the pipeline.
* **Sessions-emitting invariant**: a replayed session that produced no
  memory points (capture error / silent extraction skip) is a runner-level
  failure with a named origin — a session is NEVER dropped from the report
  (skipped never counts as pass).
* **Hermeticity**: replay runs on a per-run hermetic graph (namespace-scoped
  server graph under TORTOISE_DB_URI, transient embedded file otherwise);
  deterministic offline replay is the ``TORTOISE_SESSION_LLM_MOCK=1`` +
  ``TORTOISE_SESSION_EXTRACTOR=m2`` seam (content-preserving echo, no
  network — the CI lane); the real v2 extractor (provider key) is the
  product-parity lane used for first-baseline publishes.  The extractor
  posture (``llm`` | ``m2``) is part of the resolved-config comparability
  surface (REVIEW-FIX, PR #2183 findings 1+4): a run on one lane never
  compares against a baseline on the other (config mismatch ⇒
  inconclusive); the m2 lane blesses its own committed m2.json baseline
  (determinism gate) while the llm lane owns main.json + the standing
  leakage quality bar.
* **Cost (G9, round-3)**: receipts record ``cost_usd`` from capture
  telemetry ``llm_cost_usd`` when the extractor seam reports it, with an
  explicit cost-not-tracked / cost-partial note otherwise. Today NO seam
  reports ``llm_cost_usd`` (the mock never does; the real v2 extractor's
  telemetry does not yet surface it), so real-LLM-lane runs record 0.0 with
  the note — HARD_STOP_USD / per-run cost guarding cannot operate until the
  extractor seam reports cost (fix-wave item for the W5 wave; disclosed,
  never silently faked).

Receipts follow the epic §6.6 contract (run_status / verdict /
failure_origin / commit / corpus_hash / judge_pin / resolved_config /
cost_usd) plus the run detail an auditor needs to reproduce the number.
Validated by ``validate_receipt`` before any commit.

⚠️ **Key source — start the llm lane through the wrapper (#2718 / #4860).**
This runner reads provider keys straight from the process env and never loads
the repo ``.env`` (the repo's only ``.env`` loader,
``mcp_server._load_dotenv``, is not imported here — and where it does run it
only fills keys that are ABSENT, never overriding an ambient one). So a shell
that exported ``OPENROUTER_API_KEY`` / ``DEEPSEEK_API_KEY`` is what gets
billed. On 2026-09-23 the sealed #2552 run billed an exhausted ambient
OpenRouter key (HTTP 403, 7/7 sessions aborted) while a healthy evals key sat
in ``.env`` — and the receipt named no key. Always start the llm lane with
``tools/run-with-eval-keys.sh``: it strips the ambient provider keys, loads
the repo-root ``.env`` with override, prints the ``source`` + fingerprint of
each key it set, and execs the command. Paste that block into the receipt::

    PYTHONPATH=$PWD TORTOISE_TEST_CARVE_OUT=1 \
      tools/run-with-eval-keys.sh \
        .venv/bin/python -m tests.eval.write_path.runner run --out <receipt>

Exit contract (CLI): 0 = completed non-regression, 1 = regression or
runner_error (the CI-gate signal), 2 = inconclusive (nothing committed yet /
config, corpus, or judge-pin drift — the umbrella aggregates receipts, never exit
codes; a CI wiring must map 2 explicitly, never treat it as pass).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Module root helpers — this file doubles as the CLI entry
# (``python -m tests.eval.write_path.runner``), so the repo root must be
# importable whether it is run from the repo root or via a path.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.eval.write_path import corpus, grading, judge, schema  # noqa: E402
from tests.eval.write_path import prescreen as prescreen_mod  # noqa: E402

RUNS_DIR = Path(__file__).resolve().parent / "runs"

# §6.6 receipt vocabulary
RUN_STATUS_VALUES = frozenset({"completed", "failed", "skipped"})
VERDICT_VALUES = schema.VERDICT_VALUES
FAILURE_ORIGIN_VALUES = frozenset(
    {"config_mismatch", "hash_mismatch", "judge_pin_mismatch",
     "runner_error", "gate_regression", None}
)

# CLI exit codes
EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_INCONCLUSIVE = 2
EXIT_RUNNER_ERROR = 1


class RunError(Exception):
    """Runner-level failure with a §6.6 failure_origin (runner_error by default)."""

    def __init__(self, message: str, *, origin: str = "runner_error") -> None:
        super().__init__(message)
        self.origin = origin


# ── Pre-flight (S4: manifest/hash/baseline/config) ──────────────────────────


def _env_posture() -> str:
    """Extractor posture for the current run (REVIEW-FIX, PR #2183 findings
    1+4): ``TORTOISE_SESSION_EXTRACTOR=m2`` selects the deterministic echo
    lane; anything else (incl. absent) is the product ``llm`` lane.
    """
    if os.environ.get("TORTOISE_SESSION_EXTRACTOR", "").strip() == "m2":
        return "m2"
    return "llm"


def preflight(root: Path = corpus.WRITE_PATH_DIR, *, posture: str = "llm") -> dict:
    """Pre-flight gate: manifest coverage, corpus validity, baseline validity.

    Returns ``{"ok": bool, "issues": [...], "fixtures_hash": str,
    "baseline": dict}``.  Every committed fixture + gold validates against
    its schema (cross-checked pair-wise), the manifest covers the on-disk
    corpus byte-for-byte, the committed baseline for the run's ``posture``
    validates (first-run-pending or published), and every gold carries ≥1
    graded salient unit (a vacuum 1.0 denominator would rubber-stamp).
    """
    issues: list[str] = []
    verify = corpus.verify_manifest(root)
    if not verify["ok"]:
        detail = verify.get("malformed") or ""
        issues.append(
            f"manifest verification failed (missing={verify['missing']}, "
            f"extra={verify['extra']}, mismatched={verify['mismatched']}){detail}"
        )
    else:
        manifest = corpus.load_manifest(root)
        m_issues = schema.validate_manifest(manifest)
        issues.extend(f"manifest: {i}" for i in m_issues)
    baseline = corpus.load_baseline(root, posture=posture)
    b_issues = schema.validate_baseline(baseline)
    issues.extend(f"baseline ({posture}): {i}" for i in b_issues)
    for session_id in corpus.session_ids(root):
        fixture = corpus.load_fixture(session_id, root)
        issues.extend(f"fixture {session_id}: {i}" for i in schema.validate_fixture(fixture))
        gold = corpus.load_gold(session_id, root)
        issues.extend(
            f"gold {session_id}: {i}" for i in schema.validate_gold(gold, fixture)
        )
        if not gold.get("salient_units"):
            issues.append(f"gold {session_id}: has no graded salient units (vacuum 1.0)")
    fixtures_hash = corpus.compute_fixtures_hash(root)
    if baseline.get("fixtures_hash") != fixtures_hash:
        issues.append(
            "baseline.fixtures_hash != on-disk corpus hash "
            f"({baseline.get('fixtures_hash')} vs {fixtures_hash}) — corpus drift"
        )
    return {
        "ok": not issues,
        "issues": issues,
        "fixtures_hash": fixtures_hash,
        "baseline": baseline,
    }


# ── Store-file render + parser round-trip (S1 real parser seam) ─────────────


def _monotonic_ts(turn_index: int) -> str:
    """A deterministic, lexicographically MONOTONIC ISO-8601 stamp.

    ``parse_openclaw`` sorts a session's records by the raw ``ts`` STRING, so
    the stamp must sort with the turn index for every index, not just the
    first hundred: interpolating the index into a seconds field emits invalid
    times at 60+ and stops sorting at 100 (``00:00:100Z`` < ``00:00:11Z``).
    """
    return (datetime(2026, 1, 1, tzinfo=UTC) +
            timedelta(seconds=turn_index)).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_store_lines(session_id: str, conversation: list[dict], harness: str) -> str:
    """Deterministic store-format render of the fixture conversation.

    Renders the canonical conversation into the harness's REAL session-store
    shape so the REAL ``session_import`` parser (not a fixture parser) is the
    replay seam.  One record per turn; content is a single text part so the
    parser's flatten is byte-identical (a multi-part render would exercise
    the flatten join — byte-parity with the fixture is what the round-trip
    asserts).
    """
    lines: list[str] = []
    for i, turn in enumerate(conversation):
        role = turn.get("role", "user")
        content = turn.get("content", "")
        if harness == "codex":
            part_type = "input_text" if role == "user" else "output_text"
            record = {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"type": part_type, "text": content}],
                },
            }
        elif harness == "pi":
            # #3667: Pi has its OWN store shape (type == "message" →
            # message.{role,content}), NOT codex's `payload` shape. The pi
            # branch must render the REAL Pi record or the round-trip parses
            # 0 turns and the graded pi lane is vacuous.
            record = {
                "type": "message",
                "message": {
                    "role": role,
                    "content": [{"type": "text", "text": content}],
                },
            }
        elif harness == "claude-desktop":
            record = {
                "message": {
                    "role": role,
                    "content": [{"type": "text", "text": content}],
                }
            }
        elif harness == "openclaw":
            # #2120: OpenClaw's replay seam is the plugin's OWN spool — one
            # JSONL record per turn, written by
            # `tortoise/openclaw-plugin/index.mjs::captureRecords` and filed by
            # `session_import.parsers.parse_openclaw`.  It is NOT a harness
            # session-store render (OpenClaw keeps its runtime transcript in
            # SQLite with no documented file contract): the plugin owns the
            # format, so the matrix row must render the plugin's shape or it
            # grades a format nothing writes.
            # `ts` is the parser's within-session SORT KEY
            # (`parse_openclaw` does `sorted(..., key=lambda row: row[0])`), so
            # it is rendered from a REAL advancing timestamp: length-padded
            # fields stay lexicographically monotonic past turn 59/99, which a
            # seconds-only interpolation does not (``00:00:60Z`` is not a time,
            # and ``00:00:100Z`` sorts before ``00:00:11Z``).
            record = {
                "session_key": session_id,
                "role": role,
                "text": content,
                "ts": _monotonic_ts(i),
            }
        else:
            raise RunError(f"no store render for harness {harness!r}")
        lines.append(json.dumps(record, sort_keys=True))
    return "\n".join(lines) + "\n"


def parse_roundtrip(
    session_id: str,
    conversation: list[dict],
    harness: str,
    *,
    workdir: Path,
    log: list[str] | None = None,
) -> list[dict]:
    """Render → REAL parser → assert byte-parity with the fixture conversation.

    Returns the parser's canonical turns.  Raises RunError when the parser
    round-trip is not byte-identical with the fixture conversation (parser
    drift would silently change what the graded write path ingests).
    """
    from tortoise.session_import import parsers

    store = workdir / f"{session_id}.jsonl"
    store.write_text(render_store_lines(session_id, conversation, harness), encoding="utf-8")
    parsed = parsers.parse_transcript(store, harness)
    expected = [{"role": t.get("role"), "content": t.get("content")} for t in conversation]
    if parsed != expected:
        raise RunError(
            f"session {session_id}: parser round-trip drift ({harness}) — parsed "
            f"{len(parsed)} turns vs fixture {len(conversation)}"
        )
    if log is not None:
        log.append(f"parser round-trip ok ({harness}, {len(parsed)} turns)")
    return parsed


# ── Graph snapshot (memory layer of one session) ────────────────────────────


def _row_to_point(row: tuple) -> dict:
    """Map a MEMORY_ROW_QUERY result row to a SessionPoint for grading.

    Column order (see MEMORY_ROW_QUERY): id, content, eventId, extractedFrom,
    status, confidence, lastDreamedAt, pointKind, is_episodic, is_operator.
    """
    (pid, content, event_id, extracted_from, status,
     confidence, last_dreamed, point_kind, is_episodic, is_operator) = row
    return {
        "point_id": pid,
        "content": content or "",
        "provenance_present": bool(event_id) or bool(extracted_from),
        "ep_updated": confidence is not None or last_dreamed is not None,
        "status": status,
        "point_kind": point_kind,
        "is_episodic": is_episodic,
        "is_operator": bool(is_operator),
        "event_id": event_id,
    }


SESSION_EVENT_QUERY = (
    # The sessionCaptured Event carries no sessionId — the capture path
    # links it through the typed agentSession Source it materializes
    # (sdk.capture_session: Source {sessionId} -[references]-> Event); the
    # extracted points are stamped with the Event's eventId (#1417).
    "MATCH (src:Source {sessionId: $sid})-[:references]->"
    "(e:Event {eventKind: 'sessionCaptured'}) "
    "RETURN coalesce(e.eventId, e.id)"
)
SESSION_TURN_QUERY = (
    "MATCH (s:Session {id: $sid})-[:CONTAINS]->(p:Point) "
    "RETURN p.id"
)
# Turn points carry the deterministic ``{sid}_t{i}`` id the capture loop
# writes (sdk.capture_session).  The Session ALSO CONTAINS extracted claims
# on some paths — the id pattern is the reliable turn/claim discriminator.
def _turn_id_pattern(session_id: str) -> str:
    return re.compile(rf"^{re.escape(session_id)}_t\d+$")
# The single projection every consumer of _row_to_point must share.  Keep it a
# named constant: a duplicated copy in another module silently drops a column the
# moment this one grows (harness cell_points did exactly that when is_operator
# landed — p.id..p.is_operator is TEN columns, and a 9-column copy raises
# "ValueError: not enough values to unpack (expected 10, got 9)").
MEMORY_ROW_COLUMNS = (
    "p.id, p.content, p.eventId, p.extractedFrom, p.status, "
    "p.confidence, p.lastDreamedAt, p.pointKind, p.is_episodic, p.is_operator"
)
MEMORY_ROW_QUERY = (
    "MATCH (p:Point) WHERE p.eventId IN $eids "
    f"RETURN {MEMORY_ROW_COLUMNS}"
)
OPERATOR_EDGE_QUERY = (
    "MATCH (a:Point)-[r]->(b:Point) "
    "WHERE a.id IN $ids AND b.id IN $ids "
    "RETURN type(r), a.id, b.id"
)
# #2552: cross-session CORRECTS — the planted SUPERSEDE is CROSS-SESSION by
# construction (a point-level supersession only forms when the superseded
# claim already exists in-graph; the scoping note 2026-09-07-2514-).  The
# session-scoped OPERATOR_EDGE_QUERY above requires BOTH endpoints in the
# session's ``seen`` set, so a CORRECTS whose TARGET lives in the earlier
# session was invisible to the audit — the cross-session SUPERSEDE graded
# ``edge_missing`` even when the write path wired it correctly.  Surface
# every CORRECTS whose SOURCE is in this session (the new/active endpoint).
CORRECTS_EDGE_QUERY = (
    "MATCH (a:Point)-[r:CORRECTS]->(b:Point) "
    "WHERE a.id IN $ids "
    "RETURN type(r), a.id, b.id"
)
# #2514: reified operator-mediated edges — operator nodes are :Point
# {is_operator:true} WITHOUT eventId, so they never enter the eventId-keyed
# memory layer and the query above (both endpoints in the seen set) never
# matches their (op)-[:IMPL|NAND]->(endpoint) fan-out.  This query surfaces
# them: every operator node that touches a session memory point, with its
# mechanism (op_type property), direction, semantic label, and per-endpoint
# INPUT index (idx 0 = the epistemically active source).
OPERATOR_NODE_EDGE_QUERY = (
    "MATCH (o:Point {is_operator:true})-[r]->(p:Point) "
    "WHERE p.id IN $ids AND type(r) <> 'INPUT' "
    "RETURN o.id, o.op_type, o.direction, o.label, type(r) AS rtype, p.id, r.idx"
)
# #2514: mitigation Points on operators that touch the session —
# (op)-[:mitigated_by]->(m) with m.content the mitigation reason (the write
# path passes the src point's content as mitigate_operator's reason).
MITIGATION_QUERY = (
    "MATCH (o:Point {is_operator:true})-[r]->(p:Point) "
    "WHERE p.id IN $ids AND type(r) <> 'INPUT' "
    "WITH DISTINCT o "
    "MATCH (o)-[mb:mitigated_by]->(m:Point) "
    "RETURN o.id, m.id, m.content"
)


def snapshot_session(sdk, session_id: str) -> dict:
    """Snapshot one session's memory layer + operator edges from the graph.

    Returns ``{"points": [SessionPoint...], "rephrase_edges": [(a, b)...],
    "turn_ids": [...]}``.  Memory points EXCLUDE the episodic turn echo
    (the graded layer is what the write path minted on top of the
    transcript).

    The session→memory link is the PROVENANCE surface the capture stamps:
    every extracted point carries ``eventId`` = the id of the session's
    ``sessionCaptured`` Event (sdk.capture_session, #1417 — provenance is
    the point's eventId property, shared by BOTH extractor branches).  Turn
    points are the transcript, not memory — excluded by id (``{sid}_t{i}``)
    and by the ``is_turn_echo`` discriminator (belt + braces).
    """
    proj = sdk._get_proj()
    g = proj.g
    eids = [r[0] for r in g.query(
        SESSION_EVENT_QUERY, params={"sid": session_id}
    ).result_set]
    turn_pattern = _turn_id_pattern(session_id)
    turn_ids = {
        r[0] for r in g.query(
            SESSION_TURN_QUERY, params={"sid": session_id}
        ).result_set
        if r[0] and turn_pattern.match(r[0])
    }
    points: list[dict] = []
    # #2552 (layer-2 WIRE — the structural leg): reified operator Points are
    # stamped with the sessionCaptured eventId by the capture path (sdk.
    # capture_session) so they ENTER the eventId-keyed memory layer — but they
    # are structure, not claims. They are split out here so the claim-level
    # survival/leakage/provenance metrics keep their pinned semantics while
    # the operator surface carries the retrievability assertion
    # (``operator_nodes`` — every operator node, with its eventId).
    operator_nodes: list[dict] = []
    seen: set[str] = set()
    if eids:
        rows = g.query(
            MEMORY_ROW_QUERY, params={"eids": eids}
        ).result_set
        for row in rows:
            point = _row_to_point(row)
            pid = point["point_id"]
            if pid in seen or pid in turn_ids:
                continue
            seen.add(pid)
            if grading.is_turn_echo(point.get("content") or ""):
                continue
            if point.get("is_operator"):
                operator_nodes.append(point)
                continue
            points.append(point)
    # Operator edges among the memory layer (the REPHRASE dedup surface + the
    # raw IMPL/NAND counts the report audits).
    rephrase_edges: list[tuple[str, str]] = []
    operator_counts: dict[str, int] = {}
    direct_edges: list[dict] = []
    if seen:
        edge_rows = g.query(
            OPERATOR_EDGE_QUERY, params={"ids": list(seen)}
        ).result_set
        # #2552: operators are structure, not claims — excluded from the
        # point→point ``direct_edges`` surface (an unfiltered query would
        # admit every point→operator INPUT edge once operators are in
        # ``seen``).
        operator_id_set = {p["point_id"] for p in operator_nodes}
        for etype, a, b in edge_rows:
            operator_counts[etype] = operator_counts.get(etype, 0) + 1
            if etype == "REPHRASE":
                rephrase_edges.append((a, b))
            if a not in operator_id_set and b not in operator_id_set:
                direct_edges.append(
                    {"rel_type": etype, "from_id": a, "to_id": b})
        # #2552: cross-session CORRECTS among this session's source points
        # (deduped against the session-scoped edges above).
        known_edges = {(e["rel_type"], e["from_id"], e["to_id"])
                       for e in direct_edges}
        for etype, a, b in g.query(
                CORRECTS_EDGE_QUERY, params={"ids": list(seen)}).result_set:
            key = (etype, a, b)
            if key in known_edges:
                continue
            known_edges.add(key)
            direct_edges.append({"rel_type": etype, "from_id": a, "to_id": b})
    # #2514: the reified-operator surface (operator nodes + mitigation Points
    # touching this session's memory points) — additive snapshot keys the
    # planted-operator grader consumes (see grading.py).
    operator_edges: list[dict] = []
    mitigations: list[dict] = []
    if seen:
        op_rows = g.query(
            OPERATOR_NODE_EDGE_QUERY, params={"ids": list(seen)}
        ).result_set
        by_op: dict[str, dict] = {}
        for oid, op_type, direction, label, _rtype, pid, idx in op_rows:
            entry = by_op.setdefault(
                oid,
                {"op_id": oid, "op_type": op_type, "direction": direction,
                 "label": label, "endpoints": {}, "source_id": None},
            )
            entry["endpoints"][pid] = idx
        for entry in by_op.values():
            idx0 = [pid for pid, i in entry["endpoints"].items() if i == 0]
            entry["source_id"] = idx0[0] if len(idx0) == 1 else None
            operator_edges.append(entry)
        mit_rows = g.query(
            MITIGATION_QUERY, params={"ids": list(seen)}
        ).result_set
        for oid, mid, content in mit_rows:
            mitigations.append({"op_id": oid, "point_id": mid, "content": content or ""})
    return {
        "points": points,
        "rephrase_edges": rephrase_edges,
        "turn_ids": sorted(turn_ids),
        "operator_counts": operator_counts,
        "direct_edges": direct_edges,
        "operator_edges": operator_edges,
        "mitigations": mitigations,
        # #2552: operators that entered the retrievable memory layer
        # (eventId-stamped) — the structural surface the runner audit
        # asserts on. An operator node ABSENT here on a capture that wrote
        # operators is the pre-fix drop (no eventId → not retrievable).
        "operator_nodes": operator_nodes,
        "operators_total": len(operator_nodes),
        "operators_provenanced": sum(
            1 for p in operator_nodes if p.get("event_id")),
    }


# ── #8444 report-only graph census (E1 Object composition, E3 edge anchors) ──
#
# `#7949` E1 and E3 are the two criteria whose numbers had NO home in a run's
# own artifact (`#8444`): the gated `METRIC_VALUES` vocabulary has no
# object-composition member, `provenance_accuracy` is a Point-level PRESENCE
# test (`bool(eventId) or bool(extractedFrom)`, `_row_to_point`) that never
# reads `sourceVersion`, and `snapshot_session` reads `:Point` only — so no
# receipt could say whether the `^the <X>` Object class shrank or whether a
# derivation edge carried its #5199/#5256 version anchor.
#
# This census is REPORT-ONLY, on the `operator_audit`/`semantic_judge`
# precedent: it is NOT a `METRIC_VALUES` member (that would force a baseline
# re-bless on every existing receipt), it never enters `metrics`, and it moves
# no verdict. It answers two questions off the graph the run itself wrote:
#
#   E1 — how many `:Object`s were written for this session, and what share
#        carry a definite description (`^the <X>`, the pre-registered
#        instrument).
#   E3 — how many derivation edges the capture wrote, and how many carry a
#        non-empty `sourceVersion`. The anchored predicate is the writer's own
#        (`projection/edges.py::_anchor_on_create`: NULL and `''` are both
#        "not anchored" — `''` is the auto-created-Source placeholder and
#        compares equal to a missing hash).
#
# BOUNDS, stated because a census that reports a zero from an instrument that
# cannot see the writer is the `#8501` defect class:
#
#   * Objects are scoped to this session by the `(Point)-[:aboutObject]->
#     (Object)` edge from the session's own memory Points. `:Object` carries
#     no session property, so an Object no surviving Point references is
#     INVISIBLE here — this is a session-scoped census, not a graph-wide one.
#   * An empty denominator reports `None`, never `0.0`: a `0.0` share would
#     read as "the class is gone" when the truth is that the session emitted
#     no Objects to divide by.
#   * A graph error is REPORTED (`{"error": ...}` + a run note), never
#     flattened into zeros.
#
# `objects.with_derivation_link` exists because E3's criterion is "every
# derived node carries its version anchor — `:Object`/`:Event` included, not
# just `Point`s". Whether an Object HAS a derivation link at all is a fact this
# census measures and the Point-level anchor count cannot: an Object reached
# only by `aboutObject` has no link to mark stale when its transcript is
# revised (#7949 E3).

#: `#7949` E1's instrument — the SAME predicate, character for character, that
#: produced the measured figure the epic reports:
#: `docs/evidence/7949-capstone/probes/e1_e2_probe.py::THE_PREFIX`
#: (`re.compile(r"^the\s", re.IGNORECASE)`), which restates the architecture
#: document's rule (§1:85 — a definite description is an Object whose name
#: begins with `the `). There is deliberately ONE definition per side and NO
#: second, subtly stricter copy: an earlier `the\s+\S` here made the census a
#: strict SUBSET of the probe (a name of exactly `"the "` matched the probe and
#: not the census) — two instruments under one name, with E1's whole claim to
#: authority being that there is one. They are pinned identical by
#: `tests/test_graph_census_7949.py`,
#: `test_the_census_uses_the_same_instrument_as_the_e1_probe`.
#:
#: The `^` is carried by `.match` below as well as by the pattern, so an
#: unanchored read — "policy on the rollout" counted as a definite description
#: — needs a visible `.search` change.
#:
#: NOT checkable against a pre-registration artifact: the `PREREG_ARTIFACT` the
#: probe names (`docs/evidence/7949-capstone/preregistration.json`) is ABSENT
#: from the tree, so the probe reports the run as `UNPREREGISTERED` pending
#: `#9075`. "Pre-registered instrument" means the frozen rule the probe
#: implements, not a frozen-thresholds file.
_THE_DEFINITE_DESCRIPTION = re.compile(r"^the\s", re.IGNORECASE)

#: Objects are deduped and re-addressed by their BACKEND id, not by `o.id`:
#: `:Object` always carries an `id` on the write path, but a legacy or
#: connector-minted node may not, and `DISTINCT NULL` would then collapse two
#: real Objects into one row (an undercount that would read as E1 moving).
SESSION_OBJECT_QUERY = (
    "MATCH (p:Point)-[:aboutObject]->(o:Object) WHERE p.id IN $pids "
    "RETURN DISTINCT ID(o), o.name"
)
#: Does the Object carry a link to the artifact it was derived from at all?
#: `extractedFrom` is the #5256 derivation predicate; `references` is the
#: #5199 identity/mention surface (property-free for Objects by the owner's
#: option-A ruling — this query counts the LINK, never its properties).
OBJECT_DERIVATION_LINK_QUERY = (
    "MATCH (o:Object) WHERE ID(o) IN $nids "
    "MATCH (o)-[:extractedFrom|references]->() "
    "RETURN count(DISTINCT ID(o))"
)
#: #11237: the Object→Object edges the session's Objects are the SOURCE of,
#: grouped by type. ⚠️ CONTEXT, NOT ATTRIBUTION: ``:Object`` is MERGEd by
#: ``(name, label)``, so two sessions that name the same object share ONE node —
#: an edge another session wrote through a shared Object is counted here too
#: (measured: this read reported ``related: 1`` for a session whose own leg
#: wrote zero), and an edge into an Object no session Point links via
#: ``aboutObject`` is missed. The E6 number is ``object_edges`` below, which is
#: attributable by construction; this row is kept as context and is never the
#: number a receipt reports as the channel's own work (#11548 review, P2).
SESSION_OBJECT_EDGES_QUERY = (
    "MATCH (a:Object) WHERE ID(a) IN $nids "
    "MATCH (a)-[r]->(b:Object) "
    "RETURN type(r), count(*)"
)
#: #11237: does the graph hold the ONE edge the session's write leg recorded?
#: Verified by (src id, dst id, relationship type) — never by name, never by
#: "an edge exists somewhere", and never through a Point→Object link the edge
#: does not actually need. This is what makes the E6 row attributable to the
#: session that wrote it (#11548 review, P2): the leg's own record is the
#: CLAIM and this read is the graph TRUTH, so a claim the graph does not hold
#: is reported as a miss instead of being counted.
WRITTEN_EDGE_VERIFY_QUERY = (
    "MATCH (a {id: $src})-[r]->(b {id: $dst}) "
    "WHERE type(r) = $rel "
    "RETURN count(*)"
)
#: Anchored/total for one derivation predicate out of this session's nodes.
#: The anchored predicate is the writer's own (`_anchor_on_create`).
DERIVATION_ANCHOR_QUERY = (
    "MATCH (a)-[r:%s]->() WHERE a.id IN $ids "
    "RETURN count(r), sum(CASE WHEN r.sourceVersion IS NULL "
    "OR r.sourceVersion = '' THEN 0 ELSE 1 END)"
)
#: The `references` leg, scoped by the session's `:Source` rather than by an
#: `id`. A session Source is addressed by `url`/`sessionId` and its `id`
#: property is NULL — the shape `(s:Source {sessionId:$sid})-[r:references]->`
#: is the one that finds the edge, and an `a.id IN $ids` filter over the
#: session's Source silently yields 0/0 (a "nothing to anchor" reading of a
#: graph that HAS an anchor — measured on the session-capture path).
#:
#: ⚠️ THE PARTITION IS THE WRITER'S RULE, NOT THE TARGET'S LABEL. The label
#: alone cannot answer "is this edge a derivation":
#:
#:   * a DERIVATION link is written for `_DERIVATION_REFERENCES_LABELS` =
#:     `{Event, Document}`, and D10 remaps `Document` onto `:Source` — so a
#:     DOCUMENT derivation link is stored as `(Source)-[:references]->(Source)`
#:     and it CARRIES `sourceVersion` (`projection/edges.py::link_source_to_entity`
#:     decides `_is_derivation` on the CALLER's label, before the remap).
#:     Excluding every `:Source` target would hide that anchored derivation
#:     edge — the one the hosted lane writes (`hosted_api` →
#:     `link_source_to_entity(…, "Document")`) — from BOTH sides, which is the
#:     `#8501` failure mode one label over: an anchor a later regression could
#:     drop without moving any number.
#:   * an IDENTITY/MENTION link is written for `Object` with NO property at all
#:     (`projection/edges.py::link_source_to_entity`'s docstring — "this writer
#:     sets no property on them at all"), so
#:     counting one as a failed anchor is a FALSE RED on an edge the model
#:     deliberately leaves bare (`entities.py` writes
#:     `(Source)-[:references]->(:Object)` on the connector path).
#:   * REFERENTIAL CONTAINMENT — `(Source)-[:references]->(:Source)` with NO
#:     `sourceVersion`, written by the `hosted_api` session→external MERGE
#:     outside the anchored path — is likewise non-derivation by design.
#:
#: So the derivation population is "every `references` edge EXCEPT those two
#: named, anchor-free classes", each excluded class reported separately and by
#: COUNT (`containment_excluded`, `identity_excluded`) so neither can vanish
#: silently, and any UNKNOWN target label stays IN the population (reported as
#: a failure) instead of dropping out of it. A `:Source` target that carries an
#: anchor is by definition a `Document` derivation and lands in
#: `total`/`anchored`.
#:
#: ⚠️ NAMED RESIDUAL — this partition is correct where the graph can decide, and
#: it CANNOT decide everywhere. The stored edge does not record the relation
#: spelling that made it derivation or containment, so an UNANCHORED
#: `(Source)-[:references]->(:Source)` edge is reported under
#: `containment_excluded` whichever of the two it is. The consequence is
#: one-directional and stated rather than hidden: a regression that DROPS the
#: anchor from a `Document` derivation link moves `anchored` and `total` down
#: by one and `containment_excluded` up by one — visible to a reader, but not
#: counted as an E3 failure. Closing it needs a graph-side discriminator; a
#: target `documentKind` is a CANDIDATE and not an answer (the `Document` stub
#: mint does not guarantee one), so it is not asserted here. Pinned by
#: `test_an_unanchored_source_target_is_reported_as_containment_a_named_residual`.
SESSION_REFERENCES_ANCHOR_QUERY = (
    "MATCH (s:Source {sessionId: $sid})-[r:references]->(t) "
    "RETURN "
    # total: not identity/mention, and not an UNANCHORED Source target.
    "sum(CASE WHEN t:Object THEN 0 WHEN t:Source AND "
    "(r.sourceVersion IS NULL OR r.sourceVersion = '') THEN 0 ELSE 1 END), "
    # anchored: of that same population, the ones carrying the writer's anchor.
    "sum(CASE WHEN t:Object THEN 0 WHEN t:Source AND "
    "(r.sourceVersion IS NULL OR r.sourceVersion = '') THEN 0 "
    "WHEN r.sourceVersion IS NULL OR r.sourceVersion = '' THEN 0 ELSE 1 END), "
    # containment_excluded: Source targets with NO anchor (by design).
    "sum(CASE WHEN t:Source AND "
    "(r.sourceVersion IS NULL OR r.sourceVersion = '') THEN 1 ELSE 0 END), "
    # identity_excluded: Object targets — anchor-free by design.
    "sum(CASE WHEN t:Object THEN 1 ELSE 0 END)"
)


def graph_census(sdk, session_id: str, point_ids: list[str],
                 relation_write: dict | None = None,
                 relation_leg_error: str | None = None) -> dict:
    """The report-only graph census for ONE session (#8444, for `#7949`).

    ``point_ids`` is the session's memory layer (claims AND reified operator
    Points — the operator surface is `:Point` too, so an Object it binds is
    the session's Object). The census reads the graph the run wrote; it
    returns

        {"session_id",
         "objects": {"total", "the_prefixed", "the_share",
                     "with_derivation_link"},
         "derivation_edges": {
             "extractedFrom": {"total", "anchored"},
             "references": {"total", "anchored",
                            "containment_excluded", "identity_excluded"}}}

    ``references.total`` is the DERIVATION population only: the two anchor-free,
    non-derivation classes are excluded by the WRITER's rule and reported by
    count (see ``SESSION_REFERENCES_ANCHOR_QUERY``).

    and does not swallow a graph failure: the runner ALWAYS reaches it through
    ``census_or_error`` precisely so that a failure is reported and can never
    be read as a measured zero.
    """
    g = sdk._get_proj().g
    pids = sorted({pid for pid in point_ids if pid})
    object_rows: list[tuple] = []
    if pids:
        object_rows = list(g.query(
            SESSION_OBJECT_QUERY, params={"pids": pids}).result_set)
    names = [name or "" for _oid, name in object_rows]
    the_prefixed = sum(
        1 for name in names if _THE_DEFINITE_DESCRIPTION.match(name))
    node_ids = [nid for nid, _name in object_rows if nid is not None]
    with_derivation_link = 0
    if node_ids:
        rows = g.query(
            OBJECT_DERIVATION_LINK_QUERY,
            params={"nids": node_ids}).result_set
        with_derivation_link = int(rows[0][0] or 0) if rows else 0
    derivation_edges: dict[str, dict[str, int]] = {}
    extracted_rows = g.query(
        DERIVATION_ANCHOR_QUERY % "extractedFrom", params={"ids": pids}
    ).result_set if pids else []
    references_rows = g.query(
        SESSION_REFERENCES_ANCHOR_QUERY, params={"sid": session_id}
    ).result_set
    for rel, rows in (("extractedFrom", extracted_rows),
                      ("references", references_rows)):
        total = anchored = containment = identity = 0
        if rows:
            total, anchored = int(rows[0][0] or 0), int(rows[0][1] or 0)
            if len(rows[0]) > 3:
                containment = int(rows[0][2] or 0)
                identity = int(rows[0][3] or 0)
        derivation_edges[rel] = {
            "total": total, "anchored": anchored,
            **({"containment_excluded": containment,
                "identity_excluded": identity}
               if rel == "references" else {}),
        }
    # #11237: the E6 row, in TWO measures, because one cannot answer the
    # question the epic asks.
    #
    # ``object_edges`` is the ATTRIBUTABLE one: every edge this session's write
    # leg RECORDED (``relation_write['edges']``) whose ``(src_id, dst_id, type)``
    # the graph actually holds. It cannot call another session's write its own
    # (only this capture's record is read), it sees Subject-targeted edges
    # (``ownedBy``/``managedBy``) as well as Object→Object ones, and it does not
    # depend on any Point→Object link. ⚠️ It is a per-session count of WRITE
    # CLAIMS, not a count of DISTINCT graph edges: ``:Object`` is MERGEd by
    # ``(name, label)``, so when two sessions state the same pair the one graph
    # edge is counted once per session (measured: five ids in
    # ``w2b-relations-2026-11-08-11237.json`` belong to more than one session).
    # ``object_edges_missing`` names every claim the graph does NOT hold — a
    # write reported and not found is a failure, never a zero (#11548 review,
    # P2).
    #
    # ``object_edges_incident`` keeps the older source-bounded read as CONTEXT
    # only (see ``SESSION_OBJECT_EDGES_QUERY`` for why it is not the number).
    object_edges: dict[str, int] = {}
    object_edges_missing: list[dict] = []
    block = relation_write if isinstance(relation_write, dict) else None
    written_rows = (block or {}).get("edges") or []
    for row in written_rows:
        if not isinstance(row, dict):
            continue
        src, dst = row.get("src_id"), row.get("dst_id")
        rel = row.get("predicate")
        if not (src and dst and rel):
            continue
        found = g.query(
            WRITTEN_EDGE_VERIFY_QUERY,
            params={"src": src, "dst": dst, "rel": str(rel)}).result_set
        if found and int(found[0][0] or 0):
            object_edges[str(rel)] = object_edges.get(str(rel), 0) + 1
        else:
            object_edges_missing.append({
                "session_id": session_id, "src_id": src, "dst_id": dst,
                "predicate": str(rel),
                "stated_predicate": row.get("stated_predicate"),
            })
    object_edges_incident: dict[str, int] = {}
    if node_ids:
        for rel, count in g.query(
                SESSION_OBJECT_EDGES_QUERY,
                params={"nids": node_ids}).result_set:
            object_edges_incident[str(rel)] = int(count or 0)
    return {
        "session_id": session_id,
        "objects": {
            "total": len(object_rows),
            "the_prefixed": the_prefixed,
            # A zero denominator is None, never 0.0 (see the block comment).
            "the_share": (the_prefixed / len(object_rows))
            if object_rows else None,
            "with_derivation_link": with_derivation_link,
        },
        "derivation_edges": derivation_edges,
        "object_edges": object_edges,
        "object_edges_missing": object_edges_missing,
        # Which fact the row IS. Three states, because collapsing any two would
        # make a failure look like a measurement:
        #   * `write-leg-record-verified` — the leg ran and its record was
        #     checked against the graph (an empty `object_edges` here means it
        #     wrote nothing: a MEASURED zero);
        #   * `leg-raised` — the leg itself threw, so nothing could be checked
        #     (`object_edges_error` carries the reason);
        #   * `absent` — the capture never entered the leg and stated no
        #     relations, so the E6 row is not answerable from it.
        # ⚠️ A receipt may also carry `incident-source-bounded`, which THIS
        # function never emits: it marks a census block written before the
        # attributable read existed, whose `object_edges` is therefore the
        # source-bounded incident read rather than the measure. The aggregate
        # accepts it as a basis name and REFUSES to sum such a row
        # (`object_edges_unattributed`), so a superseded reading can never
        # re-enter the E6 number through a historical artifact.
        "object_edges_basis": (
            "leg-raised" if relation_leg_error is not None
            else "write-leg-record-verified" if block is not None
            else "absent"),
        **({"object_edges_error": str(relation_leg_error)}
           if relation_leg_error is not None else {}),
        "object_edges_incident": object_edges_incident,
    }


def census_or_error(sdk, session_id: str, point_ids: list[str],
                    relation_write: dict | None = None,
                    relation_leg_error: str | None = None) -> dict:
    """``graph_census`` with the graph error REPORTED instead of raised.

    Fail-closed in the direction that matters: an unreadable graph yields
    ``{"session_id", "error": "<type>: <message>"}`` — never a census of
    zeros, which would be indistinguishable from a measured empty session.
    """
    try:
        return graph_census(sdk, session_id, point_ids,
                            relation_write=relation_write,
                            relation_leg_error=relation_leg_error)
    except Exception as exc:  # reported, never swallowed
        return {"session_id": session_id,
                "error": f"{type(exc).__name__}: {exc}"}


def aggregate_graph_census(per_session: dict[str, dict]) -> dict:
    """Sum the per-session censuses; recompute the share from the sums.

    A ratio of sums, never a mean of shares: sessions emit different Object
    counts, so averaging their shares would weight a one-Object session the
    same as a twenty-Object one. Sessions that reported an error contribute
    nothing and are NAMED, so a partial aggregate can never be read as whole.
    """
    objects_total = objects_the = objects_linked = 0
    edges = {rel: {"total": 0, "anchored": 0}
             for rel in ("extractedFrom", "references")}
    object_edges: dict[str, int] = {}
    object_edges_incident: dict[str, int] = {}
    object_edges_missing: list[dict] = []
    object_edges_basis: dict[str, int] = {}
    object_edges_unattributed: list[dict] = []
    sessions_with_object_edges: list[str] = []
    errored = sorted(
        sid for sid, census in per_session.items() if "error" in census)
    sessions_with_objects = 0
    for census in per_session.values():
        obj = census.get("objects") or {}
        objects_total += int(obj.get("total") or 0)
        objects_the += int(obj.get("the_prefixed") or 0)
        objects_linked += int(obj.get("with_derivation_link") or 0)
        if obj.get("total"):
            sessions_with_objects += 1
        # #11237: summed per edge type, exactly like the derivation counters.
        # The two measures are summed SEPARATELY and never mixed: `object_edges`
        # is the attributable one (the write leg's own record, verified in the
        # graph) and `object_edges_incident` is context that over-counts across
        # sessions sharing an Object node.
        #
        # ⛔ ONLY a `write-leg-record-verified` row is the E6 number. A receipt
        # whose basis says the row came from ANY other read is not the measure
        # `graph_census` defines, so summing it would let a superseded reading
        # back into the single number the E6 pre-registration is read against —
        # and the superseded one is the SOURCE-BOUNDED read, which counts
        # another session's edge through a shared `:Object` node (measured on
        # the committed `w2b-relations-2026-11-08-11237.json`: `wp05` reported
        # `related: 1` while its own leg wrote ZERO). Such a row is not
        # discarded silently: it is NAMED in `object_edges_unattributed` and in
        # `graph_census_notes`, and its numbers stay available under the
        # session's own `object_edges_incident`.
        # ⛔ A census this run could not READ is its own state, not "absent".
        # The two error shapes this file produces (`build_graph_census`'s
        # `{"session_id", "error": "snapshot raised: …"}` and
        # `census_or_error`'s `{"session_id", "error": …}`) carry no basis at
        # all, so defaulting them to `absent` filed an UNREADABLE session under
        # the word that means "the capture never entered the leg and stated no
        # relations" — inflating the answerability count the reader is told to
        # read `object_edges_total` WITH, and naming only E1/E3 in the run note.
        # That is the same fail-silent #11237 fixed one layer down for the leg
        # ("a crashed leg would read as a measured 'nothing stated'"), left
        # unfixed for the census read (#11548 review cycle 2, P2).
        _basis = ("census-error" if "error" in census
                  else str(census.get("object_edges_basis") or "absent"))
        object_edges_basis[_basis] = object_edges_basis.get(_basis, 0) + 1
        _attributable = dict(census.get("object_edges") or {})
        if _basis == "write-leg-record-verified":
            for rel, count in _attributable.items():
                object_edges[str(rel)] = object_edges.get(str(rel), 0) + int(
                    count or 0)
        elif _attributable:
            object_edges_unattributed.append({
                "session_id": census.get("session_id") or "",
                "basis": _basis,
                "object_edges": {str(k): int(v or 0)
                                 for k, v in _attributable.items()},
            })
        for rel, count in (census.get("object_edges_incident") or {}).items():
            object_edges_incident[str(rel)] = object_edges_incident.get(
                str(rel), 0) + int(count or 0)
        object_edges_missing.extend(census.get("object_edges_missing") or [])
        if _basis == "write-leg-record-verified" and _attributable:
            sessions_with_object_edges.append(census.get("session_id") or "")
        for rel, counts in (census.get("derivation_edges") or {}).items():
            if rel not in edges:
                continue
            for key, value in counts.items():
                # EVERY per-session counter is summed, not just total/anchored:
                # the excluded populations (`containment_excluded`,
                # `identity_excluded`) are part of the measurement, and an
                # aggregate that dropped them would leave the corpus-level
                # figure — the one the receipt carries — silent about exactly
                # the edges the census chose not to judge.
                edges[rel][key] = edges[rel].get(key, 0) + int(value or 0)
    return {
        "sessions": len(per_session),
        "sessions_with_objects": sessions_with_objects,
        "sessions_errored": errored,
        "objects": {
            "total": objects_total,
            "the_prefixed": objects_the,
            "the_share": (objects_the / objects_total)
            if objects_total else None,
            "with_derivation_link": objects_linked,
        },
        "derivation_edges": edges,
        # #11237: the write leg's own row, summed over sessions.
        # `object_edges_total` is the single number the E6 pre-registration
        # reads against its before-arm of 0, and it is the ATTRIBUTABLE count
        # (write-leg record, verified in the graph) — not the incident read.
        # ⚠️ THREE caveats a reader must carry, none of which is a defect:
        #
        # 1. It counts WRITE CLAIMS per session, so a pair two sessions both
        #    stated adds 2 for the one graph edge: read it with
        #    `object_edges_basis` (how many sessions could answer at all) and
        #    `object_edges_missing` (claims the graph did not hold), never on
        #    its own.
        # 2. ⛔ It is NOT "Object→Object ONLY", which is how the E6
        #    pre-registration words its row
        #    (`docs/plans/2026-11-04-5087-epic-decomposition.md` §E6: *written
        #    Object→Object edges*, before-arm 0). The attributable read verifies
        #    every edge the leg RECORDED, and the structural arm writes
        #    `ownedBy`/`managedBy` to SUBJECTS as well — on the committed
        #    `w2b-relations-2026-11-08-11237.json` that split is 24
        #    Object→Object vs 11 Subject-targeted. **The widening is
        #    deliberate**: those are edges this leg wrote, and excluding them
        #    was the `#10000` pin's own blind spot. So the E6 after-arm must
        #    compare a POST-DIFF `object_edges_total` against the before-arm
        #    with that difference STATED, never treating the two as the same
        #    population (#11548 review, context note).
        # 3. The split needs no new write: each per-edge row of
        #    `relation_write['edges']` carries its `predicate` and both ids.
        "object_edges": object_edges,
        "object_edges_total": sum(object_edges.values()),
        "object_edges_basis": object_edges_basis,
        "object_edges_missing": object_edges_missing,
        # Rows this aggregate REFUSED to sum into the E6 number, with the basis
        # that disqualified each one. Empty on a run the leg measured.
        "object_edges_unattributed": object_edges_unattributed,
        "object_edges_sessions": sorted(s for s in sessions_with_object_edges),
        "object_edges_incident": object_edges_incident,
        "object_edges_incident_total": sum(object_edges_incident.values()),
    }


def build_graph_census(sdk, surfaces_by_session: dict[str, dict],
                       snapshot_errors: dict[str, str] | None = None,
                       relation_write_by_session: dict[str, dict]
                       | None = None,
                       relation_leg_failures: dict[str, str]
                       | None = None) -> dict:
    """The report-level census: per session plus one aggregate (#8444).

    ``surfaces_by_session`` is the runner's ``snapshot_session`` output per
    session (post-dream), so the census reads exactly the graph the graded
    numbers were taken from. An unreadable session is carried as an ``error``
    entry, never dropped and never zeroed.

    ``snapshot_errors`` maps a session id to the failure that stopped the
    runner reading its snapshot at all. Such a session has NO surface to
    census: the runner substitutes an empty stand-in so the rest of the run can
    continue, and a census over that stand-in would report `objects.total = 0`,
    `the_share = None` and `0/0` edges — a MEASURED-EMPTY entry with no
    ``error`` key, because ``census_or_error`` guards the GRAPH read and this
    failure is one level up. So the fact is carried into the census instead of
    being re-derived from a zeroed snapshot, and the run note names the session
    like any other unreadable one.
    """
    snapshot_errors = dict(snapshot_errors or {})
    relation_write_by_session = dict(relation_write_by_session or {})
    relation_leg_failures = dict(relation_leg_failures or {})
    per_session: dict[str, dict] = {}
    for sid, snap in surfaces_by_session.items():
        if sid in snapshot_errors:
            per_session[sid] = {
                "session_id": sid,
                "error": f"snapshot raised: {snapshot_errors[sid]}",
            }
            continue
        per_session[sid] = census_or_error(
            sdk, sid,
            [p["point_id"]
             for p in snap.get("points", []) + snap.get("operator_nodes", [])],
            relation_write=relation_write_by_session.get(sid),
            relation_leg_error=relation_leg_failures.get(sid),
        )
    return {
        "sessions": per_session,
        "aggregate": aggregate_graph_census(per_session),
    }


def graph_census_notes(census: dict | None) -> list[str]:
    """The census note(s) a run report carries; ``[]`` when every session read.

    The m2/llm asymmetry the operator audit has does NOT apply here: the census
    counts what the write path wrote on either lane, so it needs no posture
    caveat. What it does need is the FAILURE note — a receipt whose E1/E3 rows
    are silently absent because a graph read failed must say so, or a reader
    takes an unmeasured session for a measured empty one.
    """
    if not census:
        return []
    aggregate = census.get("aggregate") or {}
    notes: list[str] = []
    # #11237: the E6 row has its own answerability, separate from the graph
    # read. A session whose relation-write leg RAISED, or whose capture never
    # entered it, contributes nothing to `object_edges_total` — so a reader who
    # saw only the total would read an unmeasured row as the pre-registration's
    # before-arm of 0 (#11548 review round 4, P2).
    raised = sorted(
        sid for sid, entry in (census.get("sessions") or {}).items()
        if (entry or {}).get("object_edges_basis") == "leg-raised")
    if raised:
        notes.append(
            "relation write leg RAISED for "
            f"{len(raised)} of {aggregate.get('sessions')} session(s) — the E6 "
            "row is NOT answerable for them: " + "; ".join(
                f"{sid}: {(census.get('sessions') or {}).get(sid, {}).get('object_edges_error')}"
                for sid in raised))
    # A capture that never entered the leg (`absent`) is NOT a note: the
    # aggregate's `object_edges_basis` counts it, and most runs of most corpora
    # state no relations at all, so a note per such run would be noise that
    # trains a reader to skip the channel. A RAISED leg is different — that is
    # a failure, and it is named above.
    #
    # A row that exists but whose basis the E6 number REFUSES is a note, because
    # the reader would otherwise see a non-empty `object_edges` on the session
    # and a smaller total on the aggregate with no explanation. `absent` and
    # `leg-raised` never reach here (they carry no `object_edges`).
    unattributed = list(aggregate.get("object_edges_unattributed") or [])
    if unattributed:
        notes.append(
            "E6 row NOT summed for "
            f"{len(unattributed)} of {aggregate.get('sessions')} session(s) — "
            "its basis is not `write-leg-record-verified`, so the numbers are "
            "NOT the attributable measure and `object_edges_total` EXCLUDES "
            "them (they remain on the session as `object_edges_incident`): "
            + "; ".join(
                f"{row.get('session_id')}: basis={row.get('basis')!r} "
                f"{row.get('object_edges')}" for row in unattributed))
    errored = list(aggregate.get("sessions_errored") or [])
    if not errored:
        return notes
    details = "; ".join(
        f"{sid}: {(census.get('sessions') or {}).get(sid, {}).get('error')}"
        for sid in errored)
    notes.append(
        "graph census unavailable for "
        f"{len(errored)} of {aggregate.get('sessions')} session(s) — E1/E3/E6 "
        "are NOT answerable from this receipt for them (reported, never "
        f"zeroed): {details}"
    )
    return notes


# ── Per-session grading ─────────────────────────────────────────────────────


def grade_session(
    session_id: str,
    gold: dict,
    conversation: list[dict],
    points: list[dict],
    rephrase_edges: list[tuple[str, str]] | None = None,
) -> dict:
    """Grade one session's gold against its memory layer → session result.

    The result feeds ``grading.aggregate_metrics``; see grading.py for the
    pinned metric semantics.  Every session contributes its unit-level detail
    (macro/strict + named failure) so the run report names failure classes.
    """
    rephrase_edges = rephrase_edges or []
    macro = grading.macro_survival_counts(gold, points, rephrase_edges)
    strict = grading.strict_survival_counts(gold, points, rephrase_edges)
    leaked = grading.distractor_leakage(gold, points)
    quotes = grading.quote_fidelity_counts(gold, points, conversation)
    provenance = grading.provenance_counts(points)
    emitted = grading.session_emitted(points)
    unit_detail = grading.unit_level_detail(gold, points, rephrase_edges)
    control = judge.control_macro_counts(gold, conversation)
    return {
        "session_id": session_id,
        "gold_total_units": macro["total"],
        "macro": macro,
        "strict": strict,
        "leaked": leaked,
        "quotes": quotes,
        "provenance": provenance,
        "emitted": emitted,
        "unit_detail": unit_detail,
        "control_macro_survived": control["survived"],
        "control_macro_total": control["total"],
        "memory_point_count": len([p for p in points if not grading.is_turn_echo(p.get("content") or "")]),
        "turn_count": len(conversation),
    }


# ── The run ─────────────────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# ── Additive banded semantic judge arm (issue #5085) ───────────────────────


def _semantic_memory_contents(points: list[dict]) -> list[str]:
    """The graded memory layer as judge-visible content strings.

    Identical surface to the one the mechanical arm grades (the snapshot's
    memory points, turn echo and operator nodes already excluded).
    """
    return [
        p["content"]
        for p in points
        if isinstance(p.get("content"), str) and p["content"].strip()
    ]


def _model_id_family(model_id: str) -> str:
    """Normalise a wire model id for the judge/extractor independence check.

    The extractor's ``TORTOISE_EXTRACT_MODEL`` may name the direct lane
    (``deepseek-v4-flash``) while a judge adapter carries the OpenRouter id
    (``upstage/solar-pro4``) — only the final path segment identifies the
    model, so comparisons run on that, lowercased.  Comparing a MODELS
    registry KEY to a wire id instead is a namespace mismatch that can
    assert an independence that does not hold.
    """
    return model_id.rsplit("/", 1)[-1].strip().lower()


def _run_semantic_judge(
    sdk,
    selected: list[str],
    root: Path,
    *,
    samples: int,
    judge_model: str | None = None,
    paraphrase_model: str | None = None,
    temperature: float = judge.DEFAULT_JUDGE_TEMPERATURE,
    judge_factory=None,
    notes: list[str] | None = None,
    prescreen: str = prescreen_mod.PRESCREEN_OFF,
    prescreen_model: str | None = None,
) -> dict:
    """Run the ADDITIVE blind banded judge over every session's memory layer.

    Returns the ``semantic_judge`` block recorded in the run report + receipt.
    The mechanical metrics are untouched: this arm publishes BESIDE them (the
    #5085 D14 "two-number split"), never inside ``metrics``, so the baseline
    comparability surface is unchanged.

    Raises ``judge.JudgeBlindnessError`` — the caller converts it into a
    runner error, because judge-blindness is load-bearing (plan §J4: a
    violation is a HARNESS failure, never a soft note).  Any other judge
    exception is the caller's to capture into ``status: "failed"`` so an LLM
    outage cannot invalidate the authoritative mechanical numbers.
    """
    notes = notes if notes is not None else []
    model_name = judge_model or judge.DEFAULT_JUDGE_MODEL
    para_name = paraphrase_model or model_name
    # #5106: the deterministic first stage.  ``off`` (the default) builds no
    # stage at all, so the arm — and its receipt block — is exactly the #5085
    # shape.  The stage is consulted INSIDE ``judge_units`` (after the
    # blindness guard, over the same probe surface) and can only skip
    # confident work; it can never drop a unit or fail the arm closed.
    screen = prescreen_mod.build_prescreen(
        prescreen,
        **({"model": prescreen_model} if prescreen_model else {}),
    )
    units: list[dict] = []
    memory_by_session: dict[str, list[str]] = {}
    cost_usd = 0.0
    priced_calls = 0
    judge_calls = 0
    paraphrase_calls = 0
    leak_retries = 0
    leak_rejections = 0
    logprob_samples: list[float] = []
    judge_model_id = ""
    prescreen_totals = {
        "units_screened": 0,
        "screened_same_fact": 0,
        "screened_likely_not": 0,
        "screen_errors": 0,
        "probe_chars_removed": 0,
        "sessions_fully_screened": 0,
        "judge_calls_avoided": 0,
    }
    for session_id in selected:
        gold = corpus.load_gold(session_id, root)
        fixture = corpus.load_fixture(session_id, root)
        snapshot = snapshot_session(sdk, session_id)
        memory = _semantic_memory_contents(snapshot.get("points", []))
        memory_by_session[session_id] = memory
        anchors = [
            u.get("survival", {}).get("via_anchor")
            or u.get("verbatim_anchor")
            or ""
            for u in gold.get("salient_units", [])
            if isinstance(u, dict)
        ]
        arm = judge.BandedSalienceJudge(
            model_name=model_name,
            model_factory=judge_factory,
            paraphrase_model_name=para_name,
            samples=samples,
            temperature=temperature,
            anchors=[a for a in anchors if a],
        )
        probes = arm.synthesize_probes(gold, fixture)
        verdicts = arm.judge_units(probes, memory, prescreen=screen)
        per_session_screen = arm.prescreen_audit()
        for unit_id, record in verdicts.items():
            units.append(
                {
                    "session_id": session_id,
                    "unit_id": unit_id,
                    "probe": probes.get(unit_id),
                    **record,
                }
            )
        cost_usd += arm.cost_usd
        priced_calls += arm.cost_priced_calls
        judge_calls += arm.judge_call_count
        paraphrase_calls += arm.paraphrase_call_count
        leak_retries += arm.leak_retries_used
        leak_rejections += arm.leak_rejections
        logprob_samples.extend(arm.logprob_samples)
        judge_model_id = arm.judge_model_id
        if per_session_screen is not None:
            prescreen_totals["units_screened"] += per_session_screen["units_screened"]
            prescreen_totals["screened_same_fact"] += per_session_screen["screened_same_fact"]
            prescreen_totals["screened_likely_not"] += per_session_screen["screened_likely_not"]
            prescreen_totals["screen_errors"] += per_session_screen["screen_errors"]
            prescreen_totals["probe_chars_removed"] += per_session_screen["probe_chars_removed"]
            prescreen_totals["sessions_fully_screened"] += per_session_screen["sessions_fully_screened"]
            prescreen_totals["judge_calls_avoided"] += per_session_screen["judge_calls_avoided"]
    # Two DIFFERENT error counters must both reach the receipt.  The stage's own
    # ``audit()["errors"]`` catches failures the stage swallowed internally
    # (both built-in stages fail OPEN inside ``screen()``); ``prescreen_errors``
    # catches an exception that escaped a foreign stage.  Reporting only the
    # latter read 0 on a run where the stage errored on EVERY unit.
    screen_stage_audit = screen.audit() if screen is not None else None
    screen_errors_total = prescreen_totals["screen_errors"] + int(
        (screen_stage_audit or {}).get("errors") or 0
    )
    aggregate = judge.aggregate_banded(units)
    # Self-preference bias (documented): the judge must not grade a model's
    # own output.  Record the extractor model the run used, and state the
    # independence honestly — including residual family overlap, if any.
    extractor_model = (
        os.environ.get("TORTOISE_EXTRACT_MODEL", "").strip()
        or "deepseek/deepseek-v4-flash"
    )
    # The comparison must be wire-id-vs-wire-id (see _model_id_family): the
    # judge adapter's resolved id vs the extractor's resolved id.
    independent = _model_id_family(judge_model_id) != _model_id_family(extractor_model)
    independence = (
        "judge model differs from the extractor's resolved model — the "
        "default judge (upstage/solar-pro4) is a different provider family "
        "from the deepseek extractor default; residual overlap is a shared "
        "vendor only if an operator overrides --judge-model"
        if independent
        else "WARNING: judge model == extractor model — self-preference bias "
             "is NOT mitigated on this run"
    )
    if (judge_calls + paraphrase_calls) and not priced_calls:
        notes.append(
            "semantic judge cost unavailable: the serving route reported no "
            "charge (last_cost_usd is None) — recorded as 0.0, never a "
            "fabricated figure"
        )
    notes.append(
        "semantic judge (additive, NOT a gated metric): "
        f"band-weighted={aggregate['band_weighted_score']} "
        f"probability_mean={aggregate['probability_mean']} "
        f"survival>=0.50={aggregate['semantic_survival_rate']} "
        f"dist={aggregate['band_distribution']}"
    )
    return {
        "status": "completed",
        "pin": (
            judge.SEMANTIC_JUDGE_PIN if screen is None
            else judge.SEMANTIC_JUDGE_PIN_PRESCREEN
        ),
        "protocol": judge.SEMANTIC_PROMPT_VERSION,
        "model": model_name,
        "model_id": judge_model_id,
        "paraphrase_model": para_name,
        "extractor_model": extractor_model,
        "model_independence": independence,
        "temperature": temperature,
        "samples": samples,
        "orders": list(judge.PROMPT_ORDERS),
        "band_thresholds": {
            band: lower for lower, band in judge.BAND_THRESHOLDS
        },
        "band_weights": dict(judge.BAND_WEIGHTS),
        "units": units,
        "memory_by_session": memory_by_session,
        "logprobs": judge.logprob_crosscheck_from_samples(logprob_samples),
        "cost_usd": round(cost_usd, 6),
        "cost_priced_calls": priced_calls,
        # ``judge_calls`` counts VERDICT calls only (the paraphrase stage's
        # calls are ``paraphrase_calls``); ``prompt_count`` would overstate it.
        "judge_calls": judge_calls,
        "paraphrase_calls": paraphrase_calls,
        # Blindness audit: a paraphrase that echoed an anchor was rejected and
        # re-synthesized this many times (0 on a clean run); a leak that
        # survives the bounded retries raises and fails the run instead.
        "paraphrase_leak_retries": leak_retries,
        "paraphrase_leak_rejections": leak_rejections,
        # #5106: present ONLY when the pre-screen ran — a default (screen-off)
        # receipt block is byte-identical to the #5085 shape.  ``abstained``,
        # ``unavailable`` and ``errors`` are the fail-open audit: an abstain is
        # a unit the LLM judge still decided.
        **({"prescreen": {
            "name": prescreen,
            **prescreen_totals,
            # The SUM of the stage's internal errors and the arm's escape
            # counter — see ``screen_errors_total`` above.
            "screen_errors": screen_errors_total,
            "units_total": len(units),
            "abstained": len(units) - prescreen_totals["units_screened"],
            "experimental": True,
            "note": (
                "deterministic first-stage pre-screen (off by default). It "
                "only SKIPS the confident ends — same_fact requires an "
                "entailment verdict AND the claim-critical guard; likely_not "
                "requires a CONTRADICTION verdict, never merely the absence "
                "of entailment. Any abstain/error/unavailable result goes to "
                "the LLM judge (fail-open): no unit is dropped. No dependency "
                "was added — the NLI stage reuses the already-declared "
                "embeddings extra and reports unavailable when absent."
            ),
            "stage": screen_stage_audit,
        }} if screen is not None else {}),
        **aggregate,
    }


def _validate_semantic_units(units: object, issues: list[str]) -> None:
    """Per-unit consistency for the additive ``semantic_judge`` block (#5085).

    The band is DERIVED from the probability (``aggregate_banded`` writes it
    back), so a receipt whose stored band disagrees with the banding function
    is self-inconsistent — exactly the band-mapping drift the two-number
    split must not publish.
    """
    if not isinstance(units, list):
        return
    labelled = "receipt.semantic_judge.units"
    for index, unit in enumerate(units):
        where = f"{labelled}[{index}]"
        if not isinstance(unit, dict):
            issues.append(f"{where}: expected an object, got {unit!r}")
            continue
        probability = unit.get("probability")
        if (
            isinstance(probability, bool)
            or not isinstance(probability, (int, float))
            or not (0.0 <= float(probability) <= 1.0)
        ):
            issues.append(
                f"{where}.probability: expected a fraction in [0, 1], "
                f"got {probability!r}"
            )
            continue
        expected_band = judge.band_for_probability(float(probability))
        if unit.get("band") != expected_band:
            issues.append(
                f"{where}.band: {unit.get('band')!r} disagrees with "
                f"band_for_probability({probability}) = {expected_band!r}"
            )
        votes_yes, votes_total = unit.get("votes_yes"), unit.get("votes_total")
        if (
            isinstance(votes_yes, int)
            and not isinstance(votes_yes, bool)
            and isinstance(votes_total, int)
            and not isinstance(votes_total, bool)
            and (votes_yes < 0 or votes_total < 0 or votes_yes > votes_total)
        ):
            issues.append(
                f"{where}.votes: {votes_yes}/{votes_total} is not a valid "
                "vote tally"
            )


def run_benchmark(
    *,
    root: Path = corpus.WRITE_PATH_DIR,
    config: dict | None = None,
    session_ids: list[str] | None = None,
    sdk=None,
    workdir: Path | None = None,
    ep_pass: bool = True,
    run_id: str | None = None,
    notes: list[str] | None = None,
    log: list[str] | None = None,
    judge_mode: str = "mechanical",
    judge_samples: int = judge.DEFAULT_JUDGE_SAMPLES,
    judge_model: str | None = None,
    paraphrase_model: str | None = None,
    judge_temperature: float = judge.DEFAULT_JUDGE_TEMPERATURE,
    judge_factory=None,
    prescreen: str = prescreen_mod.PRESCREEN_OFF,
    prescreen_model: str | None = None,
) -> dict:
    """Full benchmark run: preflight → replay → grade → aggregate.

    ``sdk`` may be an existing open SDK (tests own their hermetic graph) or
    None (the CLI opens one from the ambient env posture — namespace-scoped
    server graph under TORTOISE_DB_URI, transient embedded file otherwise).

    ``judge_mode`` (issue #5085): ``"mechanical"`` (default) is the gated
    BPRE lane — byte-identical to the pre-#5085 runner.  ``"semantic"``
    ADDITIONALLY runs the blind banded judge and records its additive
    ``semantic_judge`` block (per-unit bands + band-weighted score + band
    distribution) in the report/receipt; it never touches ``metrics`` or the
    ``judge_pin``, and it is REFUSED on the deterministic ``m2`` posture so
    the CI lane can never silently acquire a non-reproducible number.

    Returns ``{"run_id", "date", "run_status", "verdict", "failure_origin",
     "commit", "corpus_hash", "judge_pin", "resolved_config", "cost_usd",
     "metrics", "session_results": [...], "notes": [...]}`` — plus, on a
    completed run, the additive ``operator_audit`` (issue #2514 planted-
    operator layer-2 grading: ``{planted, edge_correct, content_ok,
    operators_total, operators_provenanced, by_session}`` — NOT a gated
    metric in this change). ``operators_*`` is the #2552 structural probe:
    reified operator Points that entered the retrievable memory layer
    (eventId-stamped by the capture path).
    Also on a completed run, the additive ``graph_census`` (``#8444``, for
    `#7949` E1/E3): per session and aggregated, the `:Object` count and its
    `^the <X>` share, plus the anchored/total counts of the capture's
    ``extractedFrom``/``references`` derivation edges — REPORT-ONLY, not a
    gated metric, so no baseline is re-blessed and no verdict moves.
    On a pre-flight failure or a control-lane violation the report comes back
    with run_status "failed" + the named origin — it NEVER raises mid-run
    (the umbrella aggregates receipts).
    """
    log = log if log is not None else []
    run_id = run_id or f"w2b-{uuid.uuid4().hex[:12]}"
    notes = list(notes or [])
    # REVIEW-FIX (round-3 F3): the extractor posture is derived EXCLUSIVELY
    # from the env seam (TORTOISE_SESSION_EXTRACTOR=m2 selects the echo
    # lane). BASELINE_CONFIG carries a posture DEFAULT (llm) for snapshot
    # shape, but it is NOT part of the caller-overridable surface: a
    # caller-supplied ``config`` may NOT relabel the run's posture (an
    # llm-labeled run executed under m2 env, or an m2-labeled run under llm
    # env, would compare against the wrong lane's baseline and/or dodge the
    # llm standing leakage bar — the dishonest cross-extractor compare
    # finding 4 was meant to forbid). Any config posture that contradicts
    # the env seam is rejected; the env always wins.
    env_posture = _env_posture()
    resolved_config = dict(corpus.BASELINE_CONFIG)
    resolved_config.pop("extractor_posture", None)  # env owns it (round-3 F3)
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
    posture = env_posture
    date = _now_iso()
    commit = _git_head_short()

    pf = preflight(root, posture=posture)
    if not pf["ok"]:
        # REVIEW-FIX (PR #2183 review finding 6): corpus-hash/manifest drift
        # is the audit-grade ``hash_mismatch`` origin (E2E-2 — a gold-only
        # edit must surface as the hash failure it is), not a generic
        # runner_error. Everything else stays runner_error. Round-3 F7: the
        # classifier keys on the ACTUAL drift issue prefixes (the preflight
        # drift checks that report ``fixtures_hash ... corpus drift`` and the
        # manifest verification failures) rather than substring-matching any
        # issue text that happens to contain "hash"/"manifest" (a malformed
        # manifest schema issue is a corpus-validity failure, not drift).
        drift_issues = [i for i in pf["issues"]
                        if "corpus drift" in i
                        or i.startswith("manifest verification failed")]
        origin = "hash_mismatch" if drift_issues else "runner_error"
        return summary_failed_report(
            run_id, date, commit, pf["fixtures_hash"], resolved_config,
            pf["issues"], origin=origin, label="preflight issues", log=log,
        )
    baseline = pf["baseline"]
    fixtures_hash = pf["fixtures_hash"]
    if judge_mode not in ("mechanical", "semantic"):
        raise ValueError(
            f"unknown judge_mode {judge_mode!r} — one of ('mechanical', 'semantic')"
        )
    if prescreen not in prescreen_mod.PRESCREEN_NAMES:
        raise ValueError(
            f"unknown prescreen {prescreen!r} — one of {prescreen_mod.PRESCREEN_NAMES}"
        )
    if prescreen != prescreen_mod.PRESCREEN_OFF and judge_mode != "semantic":
        # The pre-screen exists to skip work for the JUDGED arm; with the
        # mechanical arm there is nothing to skip, and silently accepting the
        # flag would suggest a number had changed when none could have.
        raise ValueError(
            f"--prescreen {prescreen!r} requires --judge semantic (the pre-screen "
            "feeds the banded judge, which the mechanical arm never runs)"
        )
    if judge_mode == "semantic" and judge_samples < 3:
        # The probability IS an agreement fraction; the owner floor is >=3
        # independent judgements per unit per order.  Below 3 the grid cannot
        # reach every band (and 1 sample collapses it to 0/1), so refuse rather
        # than publish a degenerate number.
        raise ValueError(
            "judge_samples must be >= 3 for the semantic arm (the owner floor "
            f"for an earned agreement fraction), got {judge_samples!r}"
        )
    if judge_mode == "semantic" and posture != "llm":
        # Determinism: the CI lane replays byte-reproducibly on the m2 echo
        # posture; an LLM-judged arm there would be neither meaningful (the
        # echo memory carries the verbatim transcript) nor reproducible.
        # Fail closed rather than silently admit a non-deterministic number.
        return _failed_report(
            run_id, date, commit, fixtures_hash, resolved_config,
            origin="runner_error",
            detail=(
                "--judge semantic requires the llm extractor posture; the "
                f"m2 deterministic lane is refused (posture={posture!r}) — "
                "the judged lane must never enter the CI gate"
            ),
            log=log,
        )
    selected = session_ids or corpus.session_ids(root)
    missing = [s for s in selected if s not in corpus.session_ids(root)]
    if missing:
        return _failed_report(
            run_id, date, commit, fixtures_hash, resolved_config,
            origin="runner_error",
            detail=f"unknown sessions: {missing}", log=log,
        )

    judge_pin = judge.JUDGE_PIN_MECHANICAL
    owned_sdk = sdk is None
    if owned_sdk:
        sdk = _open_hermetic_sdk(run_id)
    session_results: list[dict] = []
    #: #11237: {session_id: the capture receipt's `relation_write` block} — the
    #: S5 Job 1 relation write path's own result, per session that stated one.
    relation_runs: dict[str, dict] = {}
    #: #11237: {session_id: the leg's own failure warning}. A relation-write leg
    #: that RAISES leaves `relation_write` absent exactly like a capture that
    #: stated no relations — so without this, a crashed leg would read as a
    #: measured "nothing stated" in the E6 slot (#11548 review round 4, P2).
    #: `sdk._extract_session_v2` names the failure on the capture's `warnings`
    #: channel; this is that fact carried to the census instead of dropped.
    relation_leg_failures: dict[str, str] = {}
    runner_errors: list[str] = []
    semantic_block: dict | None = None
    total_cost: float = 0.0
    cost_tracked: bool = True  # flipped False if any capture lacks a cost figure
    quote_spans_total: int = 0
    try:
        workdir = workdir or Path(tempfile.mkdtemp(prefix=f"w2b_{run_id}_"))
        for session_id in selected:
            fixture = corpus.load_fixture(session_id, root)
            gold = corpus.load_gold(session_id, root)
            conversation = None  # REVIEW-FIX (F5): never leak a prior
            # iteration's parsed conversation into a failed capture's grading.
            try:
                conversation = parse_roundtrip(
                    session_id, fixture["conversation"], fixture["harness"],
                    workdir=workdir, log=log,
                )
                capture = sdk._capture_session(
                    conversation, session_id=session_id, harness=fixture["harness"]
                )
                notes.append(
                    f"{session_id}: capture ok={capture.get('ok')} "
                    f"extraction_mode={capture.get('extraction_mode')} "
                    f"extracted={capture.get('extracted')}"
                )
                if capture.get("ok") is not True:
                    runner_errors.append(
                        capture_failure_detail(session_id, capture)
                    )
                # REVIEW-FIX (cost honesty): accumulate the extractor's
                # reported cost when the capture telemetry carries it; a
                # None/missing figure (mock seam, unknown adapter) flips
                # cost_tracked False so the receipt records an explicit
                # note rather than a silently-fake 0.0.
                telemetry = capture.get("telemetry") or {}
                session_cost = telemetry.get("llm_cost_usd")
                if session_cost is None:
                    cost_tracked = False
                else:
                    total_cost += float(session_cost)
            except Exception as exc:
                runner_errors.append(f"{session_id}: capture raised {type(exc).__name__}: {exc}")
                capture = {}
            snapshot = snapshot_session(sdk, session_id)
            grade_conv = conversation if conversation is not None \
                else fixture["conversation"]
            result = grade_session(
                session_id, gold, grade_conv,
                snapshot["points"], snapshot["rephrase_edges"],
            )
            result["operator_counts"] = snapshot["operator_counts"]
            result["capture_ok"] = capture.get("ok")
            # #8503: the extractor's OWN warnings, per session. The receipts
            # carried none, so an ``edge_missing`` verdict could not be
            # attributed between "the edge was never formed" and "the seam
            # dropped it" (the two mechanisms #8503 refuses to conflate).
            result["extraction_warnings"] = list(capture.get("warnings") or [])
            # #11237: what the S5 Job 1 relation WRITE leg did on THIS session's
            # capture — the per-edge record and the counts, taken from the
            # capture receipt (absent when the extractor stated no relations, so
            # "nothing was stated" stays distinguishable from "nothing was
            # written"). Accumulated below into the run-level block.
            if isinstance(capture.get("relation_write"), dict):
                relation_runs[session_id] = capture["relation_write"]
            else:
                _leg_errors = [
                    w for w in (capture.get("warnings") or [])
                    if "relation write leg failed" in str(w)]
                if _leg_errors:
                    relation_leg_failures[session_id] = str(_leg_errors[0])
            session_results.append(result)
        if ep_pass:
            try:
                dream = sdk._dream(
                    full=True, require_calibration=False, warm_start=False
                )
                notes.append(
                    "dream EP pass: "
                    f"total_affected={dream.get('total_affected')} "
                    f"coverage={dream.get('coverage')} "
                    f"converged_all={dream.get('converged_all')}"
                )
                # Re-grade AFTER the EP pass: strict survival reads the EP
                # state the dream pass left behind.
                re_snapshots = {
                    sid: snapshot_session(sdk, sid) for sid in selected
                }
                fresh: list[dict] = []
                for result in session_results:
                    snap = re_snapshots[result["session_id"]]
                    refreshed = grade_session(
                        result["session_id"],
                        corpus.load_gold(result["session_id"], root),
                        corpus.load_fixture(result["session_id"], root)["conversation"],
                        snap["points"], snap["rephrase_edges"],
                    )
                    refreshed["operator_counts"] = snap["operator_counts"]
                    refreshed["capture_ok"] = result["capture_ok"]
                    # #8503: the warnings belong to the CAPTURE, not to the
                    # re-grade — carry them through the EP-pass refresh so a
                    # completed run never loses the attribution it just
                    # measured.
                    refreshed["extraction_warnings"] = result.get(
                        "extraction_warnings", [])
                    fresh.append(refreshed)
                session_results = fresh
            except Exception as exc:
                runner_errors.append(f"dream EP pass raised {type(exc).__name__}: {exc}")

        # #2514 planted-operator (layer-2) grading — corpus-wide (the cross-
        # session SUPERSEDE resolves its to-anchor in another session's memory
        # layer).  The EP pass only rewrites confidence, so the operator
        # surface is re-snapshotted once here (post-dream state).  Additive
        # AUDIT dimension carried on every run (both lanes) — NOT a
        # METRIC_VALUES member in this change (scoping note 2026-09-07-2514-).
        # On the m2 echo lane the planted edges are graded by a cue-word
        # relation stage, so the score is structurally low and not comparable
        # with the llm lane's — expected and noted, never a quality bar.
        operator_audit = None
        graph_census_report = None
        if not runner_errors:
            golds = {sid: corpus.load_gold(sid, root) for sid in selected}
            points_by_session: dict[str, list] = {}
            surfaces_by_session: dict[str, dict] = {}
            snapshot_errors: dict[str, str] = {}
            for sid in selected:
                try:
                    snap = snapshot_session(sdk, sid)
                except Exception as exc:
                    runner_errors.append(
                        f"{sid}: operator snapshot raised {type(exc).__name__}: {exc}"
                    )
                    # Remembered for the census below: the stand-in snapshot is
                    # NOT a measurement, and a census over it would publish a
                    # zero for a session whose graph was never read.
                    snapshot_errors[sid] = f"{type(exc).__name__}: {exc}"
                    snap = {"points": [], "direct_edges": [],
                            "operator_edges": [], "mitigations": []}
                points_by_session[sid] = snap.get("points", [])
                surfaces_by_session[sid] = snap
            # #8444 (for `#7949` E1/E3): the report-only census, taken off the
            # SAME post-dream snapshot the operator audit reads, so the two
            # dimensions cannot describe different graphs. Additive and NOT a
            # `METRIC_VALUES` member — see the block comment on `graph_census`.
            graph_census_report = build_graph_census(
                sdk, surfaces_by_session, snapshot_errors=snapshot_errors,
                relation_write_by_session=relation_runs,
                relation_leg_failures=relation_leg_failures)
            notes.extend(graph_census_notes(graph_census_report))
            for result in session_results:
                result["graph_census"] = graph_census_report["sessions"].get(
                    result["session_id"])
            if not runner_errors:
                operator_audit = grading.grade_planted_operators(
                    golds, points_by_session, surfaces_by_session
                )
                # #2552 (layer-2 WIRE — the structural leg): operator nodes
                # that entered the retrievable memory layer. The structural
                # fix stamps the capture's operators with the
                # sessionCaptured eventId, so every operator the write path
                # committed is retrievable and provenanced; a total > 0 with
                # provenanced < total is the pre-fix drop signature.
                operator_audit["operators_total"] = sum(
                    s.get("operators_total", 0)
                    for s in surfaces_by_session.values()
                )
                operator_audit["operators_provenanced"] = sum(
                    s.get("operators_provenanced", 0)
                    for s in surfaces_by_session.values()
                )
                # #8503: carry the extractor's own drop warnings beside the
                # verdicts, so an `edge_missing` row is ATTRIBUTABLE from the
                # receipt (never formed by the model vs dropped by the seam).
                operator_audit["drop_warnings"] = operator_drop_warnings(
                    session_results)
                notes.extend(operator_drop_notes(
                    operator_audit["drop_warnings"], posture))
                for result in session_results:
                    sid = result["session_id"]
                    owned = [
                        d for d in operator_audit["results"].values()
                        if d.get("owner_session") == sid
                    ]
                    result["planted_operators"] = owned
                # ``operator_audit_notes`` handles the None case itself, so this
                # needs no guard of its own.
                notes.extend(operator_audit_notes(operator_audit, posture))

        # #5085 additive blind banded judge: runs INSIDE the try (it needs the
        # open SDK and the post-dream memory layer) and only when the
        # mechanical replay is sound — a broken capture must fail the run, not
        # publish a judged number over a memory layer that was never written.
        if judge_mode == "semantic" and not runner_errors:
            try:
                semantic_block = _run_semantic_judge(
                    sdk, selected, root,
                    samples=judge_samples,
                    judge_model=judge_model,
                    paraphrase_model=paraphrase_model,
                    temperature=judge_temperature,
                    judge_factory=judge_factory,
                    notes=notes,
                    prescreen=prescreen,
                    prescreen_model=prescreen_model,
                )
            except judge.JudgeBlindnessError as exc:
                # LOAD-BEARING (plan §J4): a blindness violation is a harness
                # failure — fail the run, never publish a lexically-matched
                # number produced while the judge could see the anchor.
                runner_errors.append(f"semantic judge blindness violation: {exc}")
            except Exception as exc:
                semantic_block = {
                    "status": "failed",
                    "pin": (
                        judge.SEMANTIC_JUDGE_PIN
                        if prescreen == prescreen_mod.PRESCREEN_OFF
                        else judge.SEMANTIC_JUDGE_PIN_PRESCREEN
                    ),
                    "error": f"{type(exc).__name__}: {exc}",
                }
                notes.append(
                    "semantic judge FAILED (additive arm only — the "
                    f"mechanical metrics are unaffected): {type(exc).__name__}: {exc}"
                )
    finally:
        if owned_sdk:
            _close_and_wipe(sdk)

    # Control-lane self-check: verbatim macro survival must be 1.0 across the
    # corpus — a lower value means the corpus/grader cannot even recover the
    # planted anchors from the verbatim transcript (broken corpus, not
    # pipeline), and the run must not publish a number against it.
    control_bad = [
        f"{r['session_id']}: control macro {r['control_macro_survived']}/"
        f"{r['control_macro_total']}"
        for r in session_results
        if r["control_macro_total"]
        and r["control_macro_survived"] < r["control_macro_total"]
    ]
    if control_bad:
        runner_errors.append("control lane < 1.0 (corpus/grader bug): " + "; ".join(control_bad))

    # Sessions that were replayed but did not emit violate the 100% invariant
    # AND any session whose capture failed is a runner error (never dropped).
    no_gold = [r["session_id"] for r in session_results if r["gold_total_units"] == 0]
    if no_gold:
        runner_errors.append(f"sessions with no graded gold units: {no_gold}")

    if runner_errors:
        report = summary_failed_report(
            run_id, date, commit, fixtures_hash, resolved_config,
            runner_errors, origin="runner_error", label="runner_errors",
            log=log, session_results=session_results,
        )
        report["metrics"] = _safe_metrics(session_results)
        report["judge_pin"] = judge_pin
        return report

    metrics = grading.aggregate_metrics(session_results)
    # REVIEW-FIX (F3): surface quote vacuity — a gold corpus that never
    # quotes yields a vacuous quote_fidelity 1.0 (floor, not bar). The
    # graded snapshot stays canonical-6; the REPORT carries the raw span
    # count + a note so the committed 1.0 is never misread.
    quote_spans_total = sum(r["quotes"]["total"] for r in session_results)
    if quote_spans_total == 0:
        notes.append(
            "quote_fidelity 1.0 is VACUOUS: the corpus gold contains no "
            "double-quoted spans (quote_spans_total=0) — this number is a "
            "floor, not a fidelity bar; it will not hold under a future "
            "corpus that quotes"
        )
    log.append(f"metrics: {json.dumps({k: round(v, 4) if isinstance(v, float) else v for k, v in metrics.items()})}")
    verdict = schema.compare_run(
        metrics, baseline,
        resolved_config=resolved_config,
        run_fixtures_hash=fixtures_hash,
        run_judge_pin=judge_pin,  # round-3 G2: protocol-honest compare
    )
    failure_origin = None
    if verdict == schema.VERDICT_REGRESSION:
        failure_origin = "gate_regression"
    elif verdict == schema.VERDICT_INCONCLUSIVE:
        # Distinguish config / hash / judge-pin / pending for the receipt
        # origin (round-3 N3: a pin-drifted inconclusive must not be
        # indistinguishable from a benign first-run-pending one).
        if fixtures_hash != baseline.get("fixtures_hash"):
            failure_origin = "hash_mismatch"
        elif resolved_config != baseline.get("config"):
            failure_origin = "config_mismatch"
        elif baseline.get("judge_pin") and judge_pin != baseline.get("judge_pin"):
            failure_origin = "judge_pin_mismatch"
        elif not (baseline.get("metrics") or {}):
            failure_origin = None  # first-run-pending — nothing to compare yet
    if not cost_tracked:
        if total_cost > 0.0:
            notes.append(
                "cost partial: some sessions reported llm_cost_usd and others "
                "did not — receipt cost_usd is the tracked PARTIAL sum "
                f"({round(total_cost, 6)}), understating true cost; never read "
                "it as a full measured figure"
            )
        else:
            notes.append(
                "cost not tracked: the extractor seam reported no llm_cost_usd "
                "in any session (mock/unknown adapter) — receipt cost_usd is "
                "0.0 with this note, never a silently-fake measured figure"
            )
    return {
        "run_id": run_id,
        "date": date,
        "run_status": "completed",
        "verdict": verdict,
        "failure_origin": failure_origin,
        "commit": commit,
        "corpus_hash": fixtures_hash,
        "judge_pin": judge_pin,
        "resolved_config": resolved_config,
        "cost_usd": round(total_cost, 6),  # partial-sum when mixed; 0.0 + note when untracked
        "metrics": metrics,
        "quote_spans_total": quote_spans_total,
        "operator_audit": operator_audit,
        # #11237: the relationship channel's WRITE half. Present only when at
        # least one session's extraction stated a relation; the receipt then
        # carries both the graph-truth count (``graph_census.aggregate``
        # ``object_edges_total``) and the leg's own per-edge record.
        **({"relation_write": _aggregate_relation_write(relation_runs)}
           if relation_runs else {}),
        "graph_census": graph_census_report,
        "extractor_identity": extractor_identity(),
        # #10360 / #14774 review P1: the ARM this run actually produced, read
        # back through the production resolvers. Without it a receipt's arm is
        # only its FILENAME, and a mislabelled arm is undetectable from every
        # artifact the run commits.
        "arm": extractor_arm_readback(),
        "semantic_judge": semantic_block,
        "session_results": session_results,
        "notes": notes,
        "log": log,
    }


#: The switches a write-path arm can be varied by, recorded on every receipt so
#: an arm can be attributed instead of trusted.
#:
#: ⛔ **Three of these decide whether the S2.2 VET pass runs; the fourth does not.**
#: ``TORTOISE_VET`` and ``TORTOISE_S2_DECISION_SEAM`` are the two terms
#: ``extractor_v2._vet_enabled`` ORs, and ``TORTOISE_VALUE_GATE`` is the sibling
#: term ``extract_session_v2`` ORs alongside it. ``TORTOISE_STATE_VALUE_VERBATIM``
#: is the `#10360` CARVE-OUT's own off-switch — it moves the write-path refusal,
#: never the S2.2 arming — and it is in this tuple because a lane flips it and the
#: receipt must record that it did. This tuple is therefore the arm's SWITCH
#: SURFACE, not "the S2.2 arming terms in production order": the production OR at
#: ``extract_session_v2`` reads ``vet_arbiter is not None or _vet_enabled() or
#: _value_gate_enabled()``, whose order (and whose first term) no env switch can
#: express. ``test_the_arm_switch_surface_names_every_production_arming_read``
#: pins the MEMBERSHIP against the resolvers' own code; nothing pins an order,
#: because no order is a fact about this tuple.
#:
#: ⛔ **AN ABSENT ``TORTOISE_VALUE_GATE`` IS THE *ON* SPELLING** (`#10996`), which
#: is why this tuple exists rather than being inferred from a filename: the
#: ``#14774`` review measured that the documented "flags-OFF" arm —
#: ``env -u TORTOISE_VET -u TORTOISE_VALUE_GATE`` — resolved ``vet_enabled``
#: **True**, i.e. the control arm was a second realization of the treatment and
#: the A/B was a comparison of a run against itself. The same defect is recorded
#: and guarded in ``docs/evidence/7949-capstone/probes/e1_paired_arm.py``
#: (``DEFAULT_ON_KEYS`` / ``off_arm_readback``); this is the write-path runner's
#: copy of that readback, so a receipt can never again claim an arm it did not
#: produce.
ARM_SWITCHES = (
    "TORTOISE_VET",
    "TORTOISE_VALUE_GATE",
    "TORTOISE_S2_DECISION_SEAM",
    "TORTOISE_STATE_VALUE_VERBATIM",
    "TORTOISE_EXTRACTOR_EXPERIMENT",
)


def extractor_arm_readback() -> dict:
    """The arm this run ACTUALLY produced — read back, never asserted.

    The receipt's other arm-side fields cannot answer this: ``resolved_config`` is
    ``dict(corpus.BASELINE_CONFIG)`` (posture/lanes/mode/seed — never env), and
    ``extractor_posture == "llm"`` holds under BOTH arms. So before this block the
    only thing tying a receipt to an arm was its **filename**, and a run whose
    "off" spelling silently resolved ON committed a receipt indistinguishable
    from the treatment arm (`#14774` review P1).

    ``vet_enabled`` is composed through the PRODUCTION terms rather than a mirror
    of them, because the whole failure class is a resolver whose unset value is
    ON: a copy of the rule here would drift from the rule that decides
    (``tortoise.value_gate.resolve_enabled``, `#10996`; `extractor_v2._vet_enabled`
    ORs in `TORTOISE_S2_DECISION_SEAM`, `#5087`).

    ⚠️ An unreadable arming path records ``readable: False`` + the error instead
    of raising: a receipt that says the arm could not be read is honest and is
    REFUSED by the consumer, whereas one that omits the question is a label.
    """
    raw = {key: os.environ.get(key) for key in ARM_SWITCHES}
    try:
        import tortoise.extractor_v2 as ev2
        import tortoise.value_gate as vg

        vet_toggle = bool(ev2._vet_enabled())          # TORTOISE_VET | seam
        seam = bool(ev2._s2_seam_armed())
        value_gate = bool(vg.value_gate_enabled())     # ON unless told otherwise
    except Exception as exc:  # recorded, never swallowed silently
        return {
            "env": raw,
            "readable": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "env": raw,
        "arm_version": 2,
        "readable": True,
        # the three terms `extract_session_v2` ORs, so a reader can attribute the
        # boolean instead of trusting it
        "vet_toggle": vet_toggle,
        "s2_seam": seam,
        "value_gate": value_gate,
        # …and the boolean that decides whether the pass runs **for an env-only
        # run**. ⛔ NOT the whole production condition: ``extract_session_v2``
        # ORs an injected ``vet_arbiter is not None`` ahead of these terms
        # (``extractor_v2.py``, the arming-OR at the call site), and no receipt
        # can observe an injected arbiter — this runner has ONE extraction entry,
        # ``sdk._capture_session`` (``runner.py``), which passes no
        # ``vet_arbiter``, and no call into ``extract_session_v2`` anywhere in
        # ``tortoise/sdk.py`` passes one either (``_commit_session_v2`` and
        # ``_extract_session_v2`` both omit the argument — ``grep -n
        # 'vet_arbiter=' tortoise/sdk.py`` is empty) — so the two agree on every
        # receipt this runner can write.
        # ⛔ The check is NAMED, not offered as a grep on this FILE: the first
        # version of this comment said ``rg 'arbiter' tests/eval/write_path/
        # runner.py`` is empty, and that can never be true while this caveat
        # exists, because the caveat must name the term it excludes — it matched
        # this paragraph AND the ``_ARM_SWITCHES`` block above. An instruction
        # that invalidates itself, on the load-bearing caveat of the one boolean
        # the arm-attribution story rests on (#14774 reviews 7 and 8).
        # ⚠️ No count is quoted here on purpose: a bare hit total drifts with
        # every edit to this comment, which is the class this PR removes.
        # The arbiter is recorded here rather than silently dropped, because it is
        # the one term a future caller could add without moving this field.
        "vet_enabled": bool(vet_toggle or value_gate),
    }


def _validate_arm_block(arm: dict) -> list[str]:
    """Shape-validate the additive ``arm`` block (present-only).

    Shape **plus env-vs-booleans consistency**: a readable block must record every
    switch in ``ARM_SWITCHES``, and its booleans must be what that recorded env
    resolves to through the production resolvers (see the recompute below).
    WHICH arm a receipt belongs to is the consumer's verdict
    (``test_state_value_verbatim_10360.py`` §25), not this function's.
    """
    issues: list[str] = []
    if not isinstance(arm, dict):
        return ["receipt.arm: expected an object"]
    env = arm.get("env")
    if not isinstance(env, dict):
        issues.append("receipt.arm.env: expected an object")
    else:
        unknown = sorted(set(env) - set(ARM_SWITCHES))
        if unknown:
            issues.append(
                "receipt.arm.env: unknown switches "
                f"{unknown} — ARM_SWITCHES is the arming surface; a new switch "
                "must be added there or it is recorded nowhere"
            )
        # ⛔ …AND A READABLE BLOCK MUST RECORD EVERY ONE OF THEM (#14774 review,
        # P3). Refusing only the UNKNOWN keys let a receipt drop the known ones:
        # MEASURED, an `arm.env` of `{"TORTOISE_VALUE_GATE": "0"}` alone validated
        # `[]`, i.e. a receipt that no longer says what its survival number was
        # measured on. `extractor_arm_readback` always writes every switch, so the
        # producer already satisfies this; the check exists to stop a hand-edited
        # or future-narrowed block from passing as `readable`.
        missing = sorted(set(ARM_SWITCHES) - set(env))
        # Receipts sealed before #16175 have four switches and no version.
        if "arm_version" not in arm and missing == ["TORTOISE_EXTRACTOR_EXPERIMENT"]:
            missing = []
        if missing:
            issues.append(
                "receipt.arm.env: missing switches "
                f"{missing} — a readable arm block must record every switch in "
                "ARM_SWITCHES, or the receipt no longer says what its survival "
                "number was measured on"
            )
    if not isinstance(arm.get("readable"), bool):
        issues.append(
            "receipt.arm.readable: expected a bool, got "
            f"{arm.get('readable')!r}"
        )
    elif arm["readable"] and not isinstance(arm.get("vet_enabled"), bool):
        issues.append(
            "receipt.arm.vet_enabled: a readable arm requires a bool, got "
            f"{arm.get('vet_enabled')!r}"
        )
    # ⛔ AND THE BOOLEANS MUST BE WHAT THE **RECORDED ENV** RESOLVES TO (#14774
    # review P2). Shape alone let a receipt claim an arm it did not produce through
    # the block that exists to stop exactly that: a block whose
    # `env.TORTOISE_VALUE_GATE` is ABSENT (``#10996``: absent ⇒ the value gate is
    # ON) while its `value_gate`/`vet_enabled` say False validated as `[]`, and
    # §25 — which compares `vet_enabled` to the FILENAME's arm — certified it too.
    # So the recorded booleans are RECOMPUTED from the recorded env through the
    # PRODUCTION resolvers, over a raw value, so the check cannot drift from the
    # rule that decides: `value_gate.resolve_enabled` (the one default site,
    # `#10996`), `env_truthy.is_truthy` for the two `_vet_enabled` terms, and the
    # same OR `extract_session_v2` composes.
    if (isinstance(env, dict) and isinstance(arm.get("readable"), bool)
            and arm["readable"]):
        from tortoise.env_truthy import is_truthy
        from tortoise.value_gate import resolve_enabled

        experiment = str(env.get("TORTOISE_EXTRACTOR_EXPERIMENT") or "").strip().lower()
        expected_seam = (is_truthy(env.get("TORTOISE_S2_DECISION_SEAM"))
                         or experiment == "option_bc")
        expected_vet = bool(is_truthy(env.get("TORTOISE_VET")) or expected_seam)
        expected_gate = bool(resolve_enabled(env.get("TORTOISE_VALUE_GATE")))
        for field, expected in (
            ("s2_seam", expected_seam),
            ("vet_toggle", expected_vet),
            ("value_gate", expected_gate),
            ("vet_enabled", bool(expected_vet or expected_gate)),
        ):
            if field in arm and arm[field] is not expected:
                issues.append(
                    f"receipt.arm.{field}: the recorded env resolves {expected!r}, "
                    f"but the receipt records {arm[field]!r} — the arm block "
                    "contradicts itself, so the receipt's arm claim cannot be "
                    "attributed (an ABSENT TORTOISE_VALUE_GATE is the ON spelling, "
                    "#10996)"
                )
    return issues


def extractor_identity() -> dict:
    """Which extractor the run actually used — the #9077 anti-monkeypatch leg.

    The module docstring of ``test_write_path_operator_lane`` states the limit
    that makes this necessary: that lane **monkeypatches ``extract_session_v2``**
    with a gold-derived emission, so its 15/15 grades the WIRE and says nothing
    about whether the extractor FORMS the edges. A receipt produced that way
    would publish a wire result as a product number.

    ``resolved_config.extractor_posture`` cannot tell the difference — a patched
    run is still ``llm``. The identity below can: ``sdk._extract_session_v2``
    imports the symbol from ``tortoise.extractor_v2`` at CALL time, so the
    module attribute IS the object that ran. ``real`` is true only for the
    shipped function, and ``tools/operator_receipt_check.py`` rejects a receipt
    whose ``real`` is false or absent.
    """
    import inspect

    try:
        import tortoise.extractor_v2 as ev2
    except Exception as exc:  # pragma: no cover - import-time failure
        return {"module": None, "qualname": None, "source_file": None,
                "real": False, "error": f"{type(exc).__name__}: {exc}"}
    fn = getattr(ev2, "extract_session_v2", None)
    module = getattr(fn, "__module__", None)
    qualname = getattr(fn, "__qualname__", None)
    try:
        source_file = inspect.getsourcefile(fn) if fn is not None else None
    except (TypeError, OSError):  # pragma: no cover - closures/frozen modules
        source_file = None
    return {
        "module": module,
        "qualname": qualname,
        "source_file": source_file,
        # The shipped function lives in ``tortoise/extractor_v2.py`` and is a
        # module-level def; a test seam is a closure or a wrapper defined
        # elsewhere, so BOTH checks must hold.
        "real": bool(
            module == "tortoise.extractor_v2"
            and qualname == "extract_session_v2"
            and (source_file or "").endswith("tortoise/extractor_v2.py")
        ),
    }


def operator_drop_notes(drops: dict, posture: str) -> list[str]:
    """The drop-attribution note(s) for a run (#8503).

    ⛔ THE OPERATOR SENTENCE IS CONDITIONAL ON THE OPERATOR COUNT, ALWAYS. A
    report with drops AND supersede refusals reached a "logged no operator
    drop" branch in an earlier cut (review round 5), so the wording is built
    from the two counts rather than from which branch was entered. Pure (no
    graph, no env) so every branch is unit-testable.

    ⛔ AND ON THE LANE, because the count is only a measurement where the pass
    RUNS. Every marker the classifier looks for is emitted by
    ``tortoise/extractor_v2.py``, and the ``m2`` posture routes capture to the
    M2 extractor, which never runs the product operator pass — so on that lane
    the count is zero BY CONSTRUCTION and "an edge_missing is not an
    EXTRACTOR-side drop" is an inference the measurement cannot make. Printing
    it beside ``operator_audit_notes``' own m2 caveat ("no product relation
    extraction … never a bar") shipped one receipt carrying two notes that
    disagreed about what its zero meant (code-review round 7).
    """
    operator_drops = int(drops.get("operator_drops") or 0)
    refusals = int(drops.get("supersede_refusals") or 0)
    if posture == "m2" and not operator_drops and not refusals:
        return [
            "operator drops (#8503): NOT MEASURED on the m2 echo lane — its "
            "capture routes to the M2 extractor, which never runs the "
            "product operator pass, so this zero (0 drops, 0 refusals) is "
            "structural and says NOTHING about this receipt's edge_missing "
            "rows; the m2 caveat below is the bound that applies"
        ]
    if not operator_drops and not refusals:
        return [
            "operator drops (#8503): the EXTRACTOR logged no operator drop and "
            "no supersede refusal in any session — so an edge_missing verdict "
            "in this receipt is not an EXTRACTOR-side drop. ⛔ This does NOT "
            "cover two seams: the commit layer (apply_payload_operators logs "
            "its skips through _logger, with no warnings sink on the capture); "
            "and a session whose snapshot failed to read (it emits no warnings "
            "at all; graph_census's per-session error names those). Both are "
            "INVISIBLE to this block, which is a named blind spot, not a clean "
            "bill. (#9906 closed the third this note used to name: a "
            "point-level `supersedes` ref on a point that FOLDS — NOOP, MERGE "
            "or a same-session duplicate — is now carried onto the surviving "
            "point and reaches the resolver, so its refusals are counted here "
            "like any emitted point's.)"
        ]
    if not refusals:
        # ⛔ THE DROPS-ONLY CASE IS THE ONE THIS NOTE EXISTS FOR: returning []
        # here shipped a receipt with real operator drops and no drop note at
        # all (review round 6).
        return [
            f"operator drops (#8503): the operator pass logged "
            f"{operator_drops} drop warning(s) — an edge_missing may be a drop "
            "at the operator pass rather than the model never forming the "
            "edge; every line is carried in `extraction_warnings`"
        ]
    operator_clause = (
        "the operator pass logged no drop, but"
        if not operator_drops
        else f"the operator pass logged {operator_drops} drop warning(s), and")
    return [
        f"operator drops (#8503): {operator_clause} the replace/retraction "
        f"channel logged {refusals} refusal(s) — a refused replace or "
        "retraction record is an extractor-side cause of a missing edge too, "
        "so an edge_missing on a SUPERSEDE row may be the resolver rather than "
        "the model"
    ]


def operator_audit_notes(audit: dict | None, posture: str) -> list[str]:
    """The operator-audit note(s) for a run report (#2514/#2552/#4807/#8503).

    The m2-echo-lane caveat — "the m2 echo lane has no product relation
    extraction, so its edge score is not comparable with the llm lane's and is
    never a bar" — is **posture-scoped**. The m2 lane's relation stage is a
    cue-word heuristic, not the product extractor, so its edge score is not
    comparable with the llm lane's; on the llm lane the score IS a genuine
    behavioural signal about emission fidelity, and printing the m2 lane's
    excuse verbatim in that receipt frames a real result as a non-result in the
    very artifact a reader consults.

    #4807: the caveat is DERIVED, never a constant. Its numerator is
    interpolated (``{audit['edge_correct']}/{audit['planted']}``), so the prose
    must stay true for ANY value — a lane grading 2/15 must not sit beside a
    hardcoded "0" (the pre-fix text read "2/15 ... so 0 is structural there",
    a self-contradiction three words apart). The mechanism is likewise the
    **product** extraction the lane lacks (``baselines/m2.json``'s own
    justification wording), never "no relation extraction": the m2 lane's
    cue-word stage DOES emit IMPL/NAND edges, and the edges it grades correct
    are SUPPORTS edges.

    The caveat is emitted ONLY when ``posture == "m2"``; any other value
    (including a future lane) takes the llm-shaped note, whereas the
    pre-refactor code emitted the caveat on every lane. The persistence
    assertion (operators provenanced) rides BOTH lanes and is emitted whenever
    an audit is passed. Pure (no graph, no env) so the posture gate is
    unit-testable without a bench run.
    """
    notes: list[str] = []
    if audit is None:
        return notes
    # ``audit["planted"]`` rather than ``.get`` deliberately preserves the
    # pre-refactor fail-loud behaviour: an audit missing the key must not
    # silently drop the edge note from a receipt whose job is honesty about
    # the audit.
    if audit["planted"]:
        # The m2 clause names the mechanism the lane LACKS (product relation
        # extraction — ``baselines/m2.json``'s wording) and refuses to compare
        # its edge score with the llm lane's. It asserts no constant, so it
        # stays true beside any interpolated numerator (#4807). The separator
        # `); ` and the terminating `.` are load-bearing: the note must read as
        # prose on both lanes. The committed m2 receipt keeps the OLD text; no
        # test reads the receipts and no baseline carries `notes`, so this
        # prose change reaches no hashed surface (#4807 verification).
        tail = (
            "; the m2 echo lane has no product relation extraction, so its "
            "edge score is not comparable with the llm lane's and is never a "
            "bar."
            if posture == "m2" else "."
        )
        notes.append(
            f"operator-edge audit (#2514): {audit['edge_correct']}/"
            f"{audit['planted']} planted operator edges graded edge_correct "
            f"(audit dimension only — not yet a gated metric){tail} "
            "#2552: endpoint anchors + mitigation reasons grade verbatim-first "
            "with the #2405-style paraphrase band — a correctly wired edge "
            "whose endpoint claim was distilled still grades edge_correct"
        )
    notes.append(
        "operator persistence (#2552): "
        f"{audit['operators_provenanced']}/{audit['operators_total']} "
        "reified operator Points entered the retrievable memory layer "
        "(eventId-stamped) — a lower numerator is the structural drop the "
        "layer-2 WIRE fix closed"
    )
    return notes


# #8503: the extractor's operator/edge DROP warnings. An ``edge_missing``
# verdict (both endpoints present, no qualifying edge) has two possible
# mechanisms and they need different fixes: the model never FORMED the edge
# (selection) or the seam DROPPED an edge the model did emit (a write-path
# bug). The receipts carried no extraction warnings at all, so a reader could
# not tell them apart — which is exactly the ambiguity #8503 was filed on.
#
# TWO classes, counted separately, because they answer different questions
# (a first cut merged them and attributed five ENTITY-lifecycle notices as
# "operator drops" — the exact false attribution this block exists to
# prevent):
#   * OPERATOR drops — an operator the model emitted did not reach the graph
#     (unknown op_type, an unresolved src/dst, an unminted entity endpoint, a
#     MITIGATES whose declared target IMPL is absent).
#   * SUPERSEDE refusals — the point/entity replace channel dropped a record
#     (a `supersedes` ref that resolved to nothing, an entity lifecycle the
#     Layer-1 payload cannot express). This is the #8503 `SUPERSEDE` row's
#     mechanism, and it is NOT an operator drop: the operator pass never ran.
# Everything else the extractor warns about (value spans, slot binding,
# search_keys) is neither.
# ⛔ The count is of WARNING LINES, not of operators: one operator whose src
# names an emitted ENTITY logs both `endpoint NOT minted` (the mint refusal)
# and `operator dropped: src/dst did not resolve` (the pass consuming it), and
# a malformed entry never reaches the pass at all. Both of those are drops and
# both markers are needed — a classifier that recognised only the pass's line
# reported `operator_drops == 0` on a run where a non-dict operator entry had
# been skipped (code-review round 3) — but the column must never be read as an
# operator count.
_OPERATOR_DROP_MARKERS = (
    "operator dropped:",
    "operator with unknown op_type",
    "non-dict operator entry",
    "endpoint NOT minted",
    "MITIGATES target edge not emitted",
)
# ⛔ Refusal TAILS, never the `point supersedes=` PREFIX: the recall leg's own
# SUCCESS warning used to share that prefix, so the prefix form counted a
# resolution as a refusal — the same false-attribution class this block exists
# to prevent (code-review finding, #8503). A success line names no refusal.
# ⛔ AND THE FORM MUST BE THE REFUSING ONE: "is not expressible in the
# Layer-1 payload" also matches the `lifecycle='changed'` notice, which drops
# NO supersedes ref (a changed entity's record is still appended), so the
# marker is the superseded-no-ref form only — otherwise the replace channel
# reads ~4x as refusing as it is (code-review round 2, #8503).
_SUPERSEDE_REFUSAL_MARKERS = (
    "matches no S3 prior",
    "is the point itself",
    "supersedes itself",
    # ⛔ NOT the bare "is ambiguous": `entity '<x>' kind '<y>' is ambiguous
    # across namespaces … created with the explicit kind` REFUSES NOTHING (the
    # entity is created), so the bare word reported a replace-channel drop for a
    # successful write (review round 6). Only the resolver's own ambiguous forms.
    # every resolver ambiguity form is `is ambiguous (<detail>)` — the entity
    # name-collision notice is `is ambiguous across namespaces`, which refuses
    # nothing (the entity IS created), so the parenthesised form is the
    # discriminator. Both resolver branches (direction unclear, N priors) and
    # the retraction branch are covered by it.
    "is ambiguous (",
    "matches no S3 prior or same-session point",
    # the retraction branch's own two refusals: a retraction record that is
    # never created is the same extractor-side drop class, and the no-match
    # text above already counts one of its forms — counting two of four is
    # worse than counting none (review round 7).
    "non-dict retraction ref",
    "empty retraction ref",
    "does not resolve to an S3 search result",
    "lifecycle=superseded with no supersedes ref",
    # #9906: the fold-carry's one "cannot carry" form — a ``supersedes`` ref on
    # a point that folded (NOOP/MERGE/duplicate) onto a survivor with no graph
    # id. The ref is NAMED there precisely so the receipt cannot report a false
    # zero; without this marker the warning exists and the count does not see it.
    "with no surviving point id",
)


def _aggregate_relation_write(runs: dict[str, dict]) -> dict:
    """Sum the per-session `relation_write` receipts into one run-level block.

    ``#11237``: the S5 Job 1 channel's WRITE half. Three outcomes are kept apart
    on purpose, because collapsing any two would let one hide a loss:

    * ``written`` / ``dropped`` — what the leg DID, summed over sessions;
    * ``drops`` — every individual refusal WITH its session and reason, so a
      verb that binds no declared path is visible rather than counted;
    * ``collapsed`` / ``folded`` — a stated MEANING absorbed onto an edge that
      did land (``create_direct_edge`` is one edge per (src, tgt, type), so two
      verbs binding one mechanism cannot be two edges). ``folded`` counts
      meanings, so it is the third term that makes
      ``written + dropped + folded`` reconcile with the stated population. A
      fold is recorded only for an edge that was actually WRITTEN.

    ``edges`` keeps the per-edge record (ids, predicate written, the story's own
    verb, the write path, and the declaring pack when one fixed the predicate).
    Pure: same receipts → same block, so a receipt is comparable across runs.
    """
    written = dropped = 0
    write_paths: dict[str, int] = {}
    edges: list[dict] = []
    drops: list[dict] = []
    collapsed: list[dict] = []
    for session_id in sorted(runs):
        block = runs[session_id] or {}
        written += int(block.get("written") or 0)
        dropped += int(block.get("dropped") or 0)
        # #11548 review P2: a FOLDED meaning is its own outcome — neither
        # written as its own edge nor dropped — so it is summed and carried
        # with its session like a drop, or the run-level accounting
        # (written + dropped + folded == stated) would not reconcile.
        collapsed.extend({**fold, "session_id": session_id}
                         for fold in (block.get("collapsed") or []))
        for path, count in (block.get("write_paths") or {}).items():
            write_paths[str(path)] = write_paths.get(str(path), 0) + int(
                count or 0)
        edges.extend({**edge, "session_id": session_id}
                     for edge in (block.get("edges") or []))
        drops.extend({**drop, "session_id": session_id}
                     for drop in (block.get("drops") or []))
    return {
        "sessions": sorted(runs),
        "written": written,
        "dropped": dropped,
        # ⛔ An EXPLICIT marker, and the reason is a review finding (#11548, P2):
        # `validate_receipt` accepts a receipt with no `folded` key (receipts
        # written before the accounting existed), so a receipt that PREDATES the
        # accounting was indistinguishable from one that measured no folds —
        # `written + dropped + folded == stated` could not be demonstrated and
        # nothing said so. A receipt now STATES which shape it has, and
        # `validate_receipt` requires the statement whenever the count is absent.
        "fold_accounting": "recorded",
        "folded": sum(len(fold.get("folded") or []) for fold in collapsed),
        "write_paths": write_paths,
        "edges": edges,
        "drops": drops,
        "collapsed": collapsed,
    }


def operator_drop_warnings(session_results: list[dict]) -> dict:
    """Attribute ``edge_missing``: which sessions had a seam-level drop (#8503).

    Returns ``{"total": int, "operator_drops": int, "supersede_refusals":
    int, "by_session": {sid: [warning, ...]}}``.

    ⛔ ``operator_drops == 0`` means the EXTRACTOR logged no drop — it does
    NOT mean the write path dropped nothing. TWO seams are outside this
    instrument's reach, and the run note names both: the commit layer
    (`commit_ops.apply_payload_operators`) logs its skips through
    ``_logger`` only, with no warnings sink on the capture; and a snapshot that
    never read a session produces no warnings at all (``graph_census``'s
    per-session ``error`` names the ones that did not).
    So a zero is evidence about the operator pass and about nothing else.
    (This docstring counted THREE while ``operator_drop_notes`` enumerated
    three — code-review round 8; the note is the copy a receipt reader sees, so
    the docstring was the stale half. #9906 closed the third: a point-level
    ``supersedes`` ref on a folding point is now CARRIED to the survivor, so it
    reaches the resolver like any other ref and a refusal there is counted.)
    """
    by_session: dict[str, list[str]] = {}
    total = operator_drops = supersede_refusals = 0
    for result in session_results:
        sid = result.get("session_id")
        hits: list[str] = []
        for w in result.get("extraction_warnings") or []:
            if not isinstance(w, str):
                continue
            if any(marker in w for marker in _OPERATOR_DROP_MARKERS):
                operator_drops += 1
            elif any(marker in w for marker in _SUPERSEDE_REFUSAL_MARKERS):
                supersede_refusals += 1
            else:
                continue
            hits.append(w)
        if hits:
            by_session[sid] = hits
            total += len(hits)
    return {"total": total, "operator_drops": operator_drops,
            "supersede_refusals": supersede_refusals,
            "by_session": by_session}


def _safe_metrics(session_results: list[dict]) -> dict:
    """Metrics for a FAILED run — partial, but only when sessions were graded."""
    if not session_results:
        return {}
    return grading.aggregate_metrics(session_results)


def _failed_report(
    run_id: str,
    date: str,
    commit: str,
    fixtures_hash: str,
    resolved_config: dict,
    *,
    origin: str,
    detail: str,
    log: list[str] | None = None,
    session_results: list[dict] | None = None,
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


#: How many failure items the ``detail`` summary carries.  The remainder is
#: carried in full by the run log, so no cause depends on fitting this bound.
SUMMARY_BOUND = 8


def failed_run_diagnostics(report: dict) -> list[str]:
    """The diagnostic log lines a run must echo to stdout.

    A ``completed`` run needs none: its artifact is the receipt.  A FAILED
    run's ``log`` is the diagnosis, and stdio is the one channel that survives
    independently of ``--out``.
    """
    if report.get("run_status") == "completed":
        return []
    return [str(line) for line in (report.get("log") or [])]


def capture_failure_detail(session_id: str, capture: dict) -> str:
    """The diagnostic line for ONE failed capture.

    ``capture["errors"]`` is the customer-facing contract and is deliberately
    generic: ``sdk._capture_resp_error_split`` maps an ``S1 chunk failed:
    HTTPError: 403 …`` to *"Part of the extraction failed partway through.
    Retry the capture — the retry will re-attempt it."*  The raw
    ``S<t>: <TypeName>: <message>`` strings ride the ADDITIVE ``diagnostics``
    list (``tortoise/sdk.py``, #2335 WI-2).  Carry BOTH, plus ``error``: the
    ``capture_session`` result always carries ``diagnostics``, but the
    lighter ``ok=False`` shapes on other seams put their message under
    ``error`` alone, and a diagnostic that names nothing is the defect here.
    """
    return (
        f"{session_id}: capture ok=False "
        f"(errors={capture.get('errors')}; "
        f"diagnostics={capture.get('diagnostics')}; "
        f"error={capture.get('error')})"
    )


def summary_overflow_line(items: list, *, label: str) -> list[str]:
    """The log line carrying what a ``detail`` summary dropped.

    ``_failed_report`` is given a ``SUMMARY_BOUND``-bounded ``detail`` (a
    concise summary for a human reading a receipt).  Items past the bound
    would otherwise exist nowhere at all, so they ride the log — which is what
    reaches stdout.  The bound is read from the one module constant rather
    than taken as a parameter, so the summary and this tail cannot drift apart
    and silently lose the items between them.
    """
    if len(items) <= SUMMARY_BOUND:
        return []
    return [
        f"{label} (all {len(items)}): "
        + "; ".join(str(i) for i in items[SUMMARY_BOUND:])
    ]


def summary_failed_report(
    run_id: str, date: str, commit: str, fixtures_hash: str,
    resolved_config: dict, items: list, *, origin: str, label: str,
    log: list[str] | None = None, session_results: list[dict] | None = None,
) -> dict:
    """A ``_failed_report`` whose log carries ALL ``items``, not just the bound.

    The single place a failure report is built from a list of causes, so the
    summary/overflow pairing is exercised by the tests rather than re-derived
    at each call site.
    """
    report = _failed_report(
        run_id, date, commit, fixtures_hash, resolved_config,
        origin=origin, detail="; ".join(str(i) for i in items[:SUMMARY_BOUND]),
        log=log, session_results=session_results,
    )
    report["log"].extend(summary_overflow_line(items, label=label))
    return report


def _git_head_short() -> str:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if out.returncode == 0:
            return out.stdout.strip() or "unknown"
    except Exception:
        pass
    return "unknown"


def _open_hermetic_sdk(run_id: str) -> object:
    """Open a hermetic per-run graph from the ambient env posture.

    With TORTOISE_DB_URI set: a namespace-scoped server graph named after the
    run (team_w2bench_<run_id>).  Without: a transient embedded file under a
    temp dir.  TORTOISE_TEST_MODE/TORTOISE_TEST_SESSION, when present in the
    environment (pytest session), route the construction through the
    redirect seam like any other test construction.
    """
    from tortoise.sdk import TortoiseSDK

    uri = os.environ.get("TORTOISE_DB_URI", "").strip()
    namespace = f"w2bench_{re.sub(r'[^a-zA-Z0-9_]', '', run_id)}"
    if uri and os.environ.get("TORTOISE_TEST_MODE") != "1":
        # CLI docker posture: team-scoped graph on the URI server.
        return TortoiseSDK(namespace=namespace)
    # Embedded (or test-session redirect): explicit temp path.
    tmp = Path(tempfile.mkdtemp(prefix="w2b_graph_")) / f"{run_id}.db"
    return TortoiseSDK(db_path=str(tmp), namespace=namespace)


def _close_and_wipe(sdk) -> None:
    """Best-effort teardown: detach-delete the run's graph, then close.

    Never raises — hygiene failures must not fail a completed run (the graph
    name is still namespace-scoped + session-journaled under pytest, so the
    session sweep is the backstop).
    """
    with contextlib.suppress(Exception):  # #2174-lint SIM105
        proj = sdk._get_proj()
        proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    with contextlib.suppress(Exception):  # #2174-lint SIM105
        sdk.close()


# ── Receipt build + validation (§6.6) ───────────────────────────────────────


def build_receipt(report: dict, *, justification: str | None = None) -> dict:
    """The §6.6 receipt for a run report (additive detail beyond §6.6 keys).

    The receipt is the audit record the epic's J4/J7 read: run_status,
    verdict, failure_origin, exact commit, corpus hash, judge pin, resolved
    config, cost — plus the metrics snapshot and the per-session results
    (unit-level detail) an auditor needs to reproduce the number.
    """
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
        "quote_spans_total": report.get("quote_spans_total"),
        "justification": justification,
    }
    detail = {
        "session_results": [
            {
                "session_id": r["session_id"],
                "emitted": r["emitted"],
                "macro": {
                    "survived": r["macro"]["survived"],
                    "total": r["macro"]["total"],
                },
                "strict": {
                    "survived": r["strict"]["survived"],
                    "total": r["strict"]["total"],
                },
                "leaked": r["leaked"],
                "quotes": {
                    "grounded": r["quotes"]["grounded"],
                    "total": r["quotes"]["total"],
                },
                "provenance": r["provenance"],
                "memory_points": r["memory_point_count"],
                "operator_counts": r.get("operator_counts", {}),
                # #8503: the extractor's own warnings, so the operator verdicts
                # are attributable from the receipt alone.
                "extraction_warnings": list(
                    r.get("extraction_warnings") or []),
                "planted_operators": [
                    {k: d.get(k) for k in ("id", "expected_kind", "verdict",
                                          "edge_correct", "forms_found")}
                    for d in r.get("planted_operators", []) if isinstance(d, dict)
                ],
                "failed_units": [
                    {"id": uid, "failure": d["failure"]}
                    for uid, d in r.get("unit_detail", {}).items()
                    if d.get("failure")
                ],
            }
            for r in report.get("session_results", [])
        ],
        "notes": report.get("notes", []),
        "log": report.get("log", []),
    }
    receipt["session_results"] = detail["session_results"]
    receipt["notes"] = detail["notes"]
    receipt["log"] = detail["log"]
    # #2514 additive operator-edge audit (a completed-run dimension only).
    audit = report.get("operator_audit")
    if audit is not None:
        receipt["operator_audit"] = {
            "planted": audit.get("planted"),
            "edge_correct": audit.get("edge_correct"),
            "content_ok": audit.get("content_ok"),
            # #2552: operator persistence — operators that entered the
            # retrievable memory layer (eventId-stamped).
            "operators_total": audit.get("operators_total"),
            "operators_provenanced": audit.get("operators_provenanced"),
            # #8503: the drop attribution — `total == 0` is a measurement that
            # no operator was dropped at the seam, which is what turns an
            # `edge_missing` verdict into a selection finding instead of an
            # unexplained miss.
            # ⛔ OMIT the block when the audit carries none: defaulting to
            # zeros would make a receipt that measured nothing assert "0 drops"
            # — the fail-open shape this block exists to prevent.
            **({"drop_warnings": audit["drop_warnings"]}
               if audit.get("drop_warnings") is not None else {}),
            # #9077 (E4): the PER-EDGE evidence the epic's closing rule asks
            # for — every planted edge either wired+persisted or carrying a
            # named cause, each wired edge carrying its pre/post-commit
            # endpoint refs. A numerator alone restates the structural lane and
            # is exactly the gap the issue exists to close.
            "results": {
                eid: {
                    "id": d.get("id"),
                    "expected_kind": d.get("expected_kind"),
                    "verdict": d.get("verdict"),
                    "edge_correct": d.get("edge_correct"),
                    "cause": d.get("cause"),
                    "forms_found": d.get("forms_found") or [],
                    "edge_op_ids": d.get("edge_op_ids") or [],
                    "endpoints": d.get("endpoints") or {"from": [], "to": []},
                    "persisted": d.get("persisted"),
                    "from_session": d.get("from_session"),
                    "to_session": d.get("to_session"),
                    "owner_session": d.get("owner_session"),
                }
                for eid, d in (audit.get("results") or {}).items()
                if isinstance(d, dict)
            },
        }
    # #8444 additive graph census (a completed-run dimension only): the E1
    # object-composition and E3 edge-anchor numbers a `#7949` row reads. NOT a
    # gated metric — no baseline re-bless, no verdict movement.
    census = report.get("graph_census")
    if census is not None:
        receipt["graph_census"] = census
    # #9077 (E4): the extractor that actually ran. ``extractor_posture`` is
    # lane-level (llm | m2) and a monkeypatched seam reads as ``llm`` too, so
    # the identity is what lets the receipt check reject a wire-only number.
    if report.get("extractor_identity") is not None:
        receipt["extractor"] = report["extractor_identity"]
    # #10360 additive ARM readback (a completed-run dimension only): the S2.2
    # arming switches and what the PRODUCTION resolvers made of them. Added only
    # when the report carries it, so every pre-#10360 receipt stays byte-identical
    # and shape-valid — a receipt WITHOUT this block is an arm nobody verified.
    if report.get("arm") is not None:
        receipt["arm"] = report["arm"]
    # #11237 additive relation-write block: the S5 Job 1 channel's WRITE half,
    # added ONLY when the run stated one, so a receipt from a run whose
    # extraction produced no relations is byte-identical to the pre-#11237 one.
    if report.get("relation_write") is not None:
        receipt["relation_write"] = report["relation_write"]
    # #5085 additive banded semantic judge block.  Added ONLY when the arm ran
    # (``--judge semantic``), so a mechanical-lane receipt is byte-identical to
    # the pre-#5085 runner's — the gated ``metrics``/``judge_pin`` surface is
    # untouched and the committed baselines stay comparable.
    semantic = report.get("semantic_judge")
    if semantic is not None:
        receipt["semantic_judge"] = semantic
        receipt["semantic_judge_pin"] = semantic.get("pin")
    return receipt


def validate_receipt(receipt: dict) -> list[str]:
    """Shape-validate a runner receipt (§6.6 + the runner's additive detail)."""
    issues: list[str] = []
    if not isinstance(receipt, dict):
        return ["receipt: not an object"]
    for key in ("run_id", "date", "commit", "corpus_hash", "judge_pin"):
        value = receipt.get(key)
        if key == "judge_pin":
            # null judge_pin only on failed/skipped runs (nothing published)
            if receipt.get("run_status") == "completed" and (
                not isinstance(value, str) or not value.strip()
            ):
                issues.append(f"receipt.{key}: completed run requires a pinned judge")
        elif not isinstance(value, str) or not value.strip():
            issues.append(f"receipt.{key}: expected a non-empty string, got {value!r}")
    if receipt.get("run_status") not in RUN_STATUS_VALUES:
        issues.append(
            f"receipt.run_status: expected one of {sorted(RUN_STATUS_VALUES)}, "
            f"got {receipt.get('run_status')!r}"
        )
    if receipt.get("verdict") not in VERDICT_VALUES:
        issues.append(
            f"receipt.verdict: expected one of {sorted(VERDICT_VALUES)}, "
            f"got {receipt.get('verdict')!r}"
        )
    origin = receipt.get("failure_origin")
    if origin not in FAILURE_ORIGIN_VALUES:
        issues.append(
            f"receipt.failure_origin: expected one of "
            f"{sorted(v for v in FAILURE_ORIGIN_VALUES if v is not None)} or null, "
            f"got {origin!r}"
        )
    metrics = receipt.get("metrics")
    if not isinstance(metrics, dict):
        issues.append("receipt.metrics: expected an object")
    elif receipt.get("run_status") == "completed":
        missing = sorted(schema.METRIC_VALUES - set(metrics))
        if missing:
            issues.append(f"receipt.metrics: completed run missing metrics {missing}")
    if not isinstance(receipt.get("resolved_config"), dict):
        issues.append("receipt.resolved_config: expected an object")
    if isinstance(receipt.get("cost_usd"), bool) or not isinstance(
        receipt.get("cost_usd"), (int, float)
    ):
        issues.append("receipt.cost_usd: expected a number")
    elif receipt.get("cost_usd") < 0:
        issues.append(f"receipt.cost_usd: expected ≥ 0, got {receipt.get('cost_usd')!r}")
    # #5085 additive semantic block — validated only when present, so the
    # mechanical-lane receipt's shape contract is unchanged.
    semantic = receipt.get("semantic_judge")
    if semantic is not None:
        issues.extend(_validate_semantic_block(semantic, receipt))
    # #9077 (E4) additive extractor identity — validated only when present, for
    # the same back-compat reason. SHAPE only: whether the extractor being the
    # real one is a PASS/FAIL verdict, and that belongs to
    # ``tools/operator_receipt_check.py``, not to shape validation (a wire-lane
    # receipt is legitimately shape-valid and legitimately not an E4 number).
    extractor = receipt.get("extractor")
    if extractor is not None:
        if not isinstance(extractor, dict):
            issues.append("receipt.extractor: expected an object")
        elif not isinstance(extractor.get("real"), bool):
            issues.append(
                "receipt.extractor.real: expected a bool, got "
                f"{extractor.get('real')!r}"
            )
    # #10360 additive ARM readback — validated only when present, for the same
    # back-compat reason (pre-#10360 receipts carry no arm block at all). Shape
    # PLUS env-vs-booleans consistency: the recorded booleans are recomputed from
    # the recorded env through the production resolvers, so a block that claims an
    # arm it did not produce is refused here. Whether the arm is the one the
    # FILENAME claims is the consumer's verdict (`test_state_value_verbatim_10360.py`
    # §25), not this check.
    arm = receipt.get("arm")
    if arm is not None:
        issues.extend(_validate_arm_block(arm))
    # #11237 additive relation-write block — SHAPE only, and only when present.
    # Whether the number is GOOD belongs to the write-path lane
    # (``test_write_path_relation_lane``) and to the census, not to a receipt
    # shape check.
    relation_write = receipt.get("relation_write")
    if relation_write is not None:
        if not isinstance(relation_write, dict):
            issues.append("receipt.relation_write: expected an object")
        else:
            for key in ("written", "dropped"):
                value = relation_write.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    issues.append(
                        f"receipt.relation_write.{key}: expected an int, got "
                        f"{value!r}")
            folded = relation_write.get("folded")
            if folded is None:
                # An ABSENT count is allowed only when the receipt SAYS it is
                # absent. Accepting the bare absence made a pre-accounting
                # receipt indistinguishable from one that folded nothing, so
                # `written + dropped + folded == stated` could not be checked
                # and the staleness was invisible by design (#11548 review,
                # P2). A receipt written before the accounting carries
                # `fold_accounting: "absent"` — added deliberately, not
                # inferred from a missing key.
                if relation_write.get("fold_accounting") != "absent":
                    issues.append(
                        "receipt.relation_write.fold_accounting: `folded` is "
                        "absent, so the receipt must declare "
                        "fold_accounting: \"absent\" (a receipt written before "
                        "the fold accounting existed) rather than leave the "
                        "gap silent")
            elif isinstance(folded, bool) or not isinstance(folded, int):
                issues.append(
                    "receipt.relation_write.folded: expected an int, got "
                    f"{folded!r}")
    return issues


def _validate_semantic_block(semantic: object, receipt: dict) -> list[str]:
    """Shape-validate the additive ``semantic_judge`` receipt block (#5085)."""
    issues: list[str] = []
    if not isinstance(semantic, dict):
        return ["receipt.semantic_judge: expected an object"]
    for key in ("pin", "status"):
        value = semantic.get(key)
        if not isinstance(value, str) or not value.strip():
            issues.append(
                f"receipt.semantic_judge.{key}: expected a non-empty string, got {value!r}"
            )
    top_pin = receipt.get("semantic_judge_pin")
    if top_pin is not None and top_pin != semantic.get("pin"):
        issues.append(
            "receipt.semantic_judge_pin: does not match "
            f"semantic_judge.pin ({top_pin!r} vs {semantic.get('pin')!r})"
        )
    if semantic.get("status") == "failed":
        if not isinstance(semantic.get("error"), str) or not semantic["error"].strip():
            issues.append("receipt.semantic_judge.error: a failed arm must name its error")
        return issues
    distribution = semantic.get("band_distribution")
    if not isinstance(distribution, dict) or set(distribution) != set(judge.BAND_ORDER):
        issues.append(
            "receipt.semantic_judge.band_distribution: expected exactly the "
            f"bands {list(judge.BAND_ORDER)}, got {distribution!r}"
        )
    elif any(
        isinstance(count, bool) or not isinstance(count, int) or count < 0
        for count in distribution.values()
    ):
        issues.append(
            "receipt.semantic_judge.band_distribution: counts must be "
            f"non-negative integers, got {distribution!r}"
        )
    else:
        units_total = semantic.get("units_total")
        if (
            isinstance(units_total, int)
            and not isinstance(units_total, bool)
            and sum(distribution.values()) != units_total
        ):
            issues.append(
                "receipt.semantic_judge.band_distribution: counts sum to "
                f"{sum(distribution.values())}, which disagrees with "
                f"units_total={units_total}"
            )
    _validate_semantic_units(semantic.get("units"), issues)
    for key in ("band_weighted_score", "probability_mean",
                "semantic_survival_rate", "same_fact_rate"):
        value = semantic.get(key)
        if value is None:
            continue  # an empty corpus has no fraction — null, never a fake 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not (0.0 <= float(value) <= 1.0):
            issues.append(
                f"receipt.semantic_judge.{key}: expected a fraction in [0, 1] "
                f"or null, got {value!r}"
            )
    return issues


# ── CLI ─────────────────────────────────────────────────────────────────────


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="write-path-runner",
        description="W2-b write-path benchmark runner (epic #2080).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="preflight + replay + grade + compare")
    p_run.add_argument("--root", type=Path, default=corpus.WRITE_PATH_DIR)
    p_run.add_argument("--session", action="append", default=None,
                       help="restrict to session ids (repeatable)")
    p_run.add_argument("--no-ep-pass", action="store_true",
                       help="skip the dream EP pass")
    p_run.add_argument("--out", type=Path, default=None,
                       help="write the run receipt JSON to this path")
    p_run.add_argument("--json", action="store_true",
                       help="emit the run report JSON on stdout")
    # #5085 additive banded semantic judge (opt-in; off in the CI lane).
    p_run.add_argument("--judge", choices=("mechanical", "semantic"),
                       default="mechanical",
                       help="mechanical (default, gated BPRE lane) or semantic "
                            "(additionally run the blind banded judge and "
                            "record its additive semantic_judge block)")
    p_run.add_argument("--judge-samples", type=int,
                       default=judge.DEFAULT_JUDGE_SAMPLES,
                       help="independent judgements per unit per order "
                            f"(default {judge.DEFAULT_JUDGE_SAMPLES}; the "
                            "agreement fraction is the probability)")
    p_run.add_argument("--judge-model", default=None,
                       help="MODELS registry key for the blind judge "
                            f"(default {judge.DEFAULT_JUDGE_MODEL}; keep it "
                            "different from the extractor to blunt "
                            "self-preference bias)")
    p_run.add_argument("--paraphrase-model", default=None,
                       help="MODELS registry key for the paraphrase stage "
                            "(default: the judge model)")
    p_run.add_argument("--judge-temperature", type=float,
                       default=judge.DEFAULT_JUDGE_TEMPERATURE,
                       help="sampling temperature for the judge's repeated "
                            "judgements (0.0 makes every sample identical)")
    # #5106 deterministic first-stage pre-screen (opt-in; OFF by default so
    # the semantic_judge numbers stay comparable to #5085).
    p_run.add_argument("--prescreen",
                       choices=prescreen_mod.PRESCREEN_NAMES,
                       default=prescreen_mod.PRESCREEN_OFF,
                       help="deterministic first stage for the banded judge "
                            "(#5106): off (default) | lexical (zero "
                            "dependencies) | nli (reuses the already-declared "
                            "embeddings extra; fails OPEN when absent) | jev "
                            "(closed-schema decision seam, nli-v3 rung; fails "
                            "OPEN when no credential resolves)")
    p_run.add_argument("--prescreen-model", default=None,
                       help="NLI checkpoint for --prescreen nli (default "
                            f"{prescreen_mod.DEFAULT_NLI_MODEL}) or the "
                            "decision-model id for --prescreen jev")

    p_bless = sub.add_parser("bless", help="bless a baseline from a run receipt")
    p_bless.add_argument("--receipt", type=Path, required=True)
    p_bless.add_argument("--justification", required=True)
    p_bless.add_argument("--corpus-bless", action="store_true",
                         help="accept an INTENTIONAL corpus regeneration "
                              "(fixtures_hash change) — the justification "
                              "must name the corpus change; records it in history")
    p_bless.add_argument("--protocol-bless", action="store_true",
                         help="accept an INTENTIONAL judge-protocol re-pin "
                              "(judge_pin change on an unchanged corpus) — the "
                              "justification must name the protocol change; "
                              "records it in history (round-3 G2: the sanctioned "
                              "re-pin path for a judge bump)")
    p_bless.add_argument("--write", action="store_true",
                         help="write the blessed baseline to its posture file "
                              "(main.json for llm receipts, m2.json for m2)")
    p_bless.add_argument("--root", type=Path, default=corpus.WRITE_PATH_DIR)

    p_val = sub.add_parser("validate-receipt", help="validate a receipt document")
    p_val.add_argument("receipt", type=Path)

    # #5085 calibration: build the ready-to-label band sample from a semantic
    # run receipt, and/or report κ/α once the labels are filled in.
    p_cal = sub.add_parser(
        "calibrate",
        help="build/verify the banded-judge calibration sample (κ/α pending "
             "until a human labels it)",
    )
    p_cal.add_argument("--receipt", type=Path, default=None,
                       help="a run receipt carrying a semantic_judge block")
    p_cal.add_argument("--sample", type=Path, default=None,
                       help="an existing calibration sample to report on")
    p_cal.add_argument("--out", type=Path, default=None,
                       help="write the built sample JSON here")
    p_cal.add_argument("--n", type=int, default=30,
                       help="sample size (owner floor: n >= 30)")

    # #5106 measurement: recompute the pre-screen over a committed judged
    # receipt.  The reference verdict is the LLM judge's own earned band, so
    # the report carries the screen's accuracy loss, not just its coverage.
    p_audit = sub.add_parser(
        "prescreen-audit",
        help="recompute the #5106 pre-screen over a judged receipt: units "
             "screened, judge calls removed, agreement with the judge",
    )
    p_audit.add_argument("--receipt", type=Path, required=True,
                         help="a run receipt carrying a semantic_judge block")
    p_audit.add_argument("--prescreen",
                         choices=(prescreen_mod.PRESCREEN_LEXICAL,
                                  prescreen_mod.PRESCREEN_NLI,
                                  prescreen_mod.PRESCREEN_JEV),
                         default=prescreen_mod.PRESCREEN_LEXICAL)
    p_audit.add_argument("--prescreen-model", default=None)
    p_audit.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "run":
        if args.prescreen != prescreen_mod.PRESCREEN_OFF and args.judge != "semantic":
            parser.error(
                f"--prescreen {args.prescreen} requires --judge semantic — the "
                "pre-screen feeds the banded judged arm; the mechanical arm "
                "has no judged calls to skip"
            )
        if args.judge == "semantic" and args.judge_samples < 3:
            parser.error(
                "--judge-samples must be >= 3 for --judge semantic "
                f"(got {args.judge_samples}) — the unit probability is an "
                "agreement fraction over independent judgements, and fewer "
                "than 3 votes cannot reach every band"
            )
        report = run_benchmark(
            root=args.root,
            session_ids=args.session,
            ep_pass=not args.no_ep_pass,
            judge_mode=args.judge,
            judge_samples=args.judge_samples,
            judge_model=args.judge_model,
            paraphrase_model=args.paraphrase_model,
            judge_temperature=args.judge_temperature,
            prescreen=args.prescreen,
            prescreen_model=args.prescreen_model,
        )
        print(f"run_status={report['run_status']} verdict={report['verdict']} "
              f"failure_origin={report['failure_origin']} run_id={report['run_id']}")
        if report.get("metrics"):
            for key, value in report["metrics"].items():
                print(f"  {key}: {value}")
        census = (report.get("graph_census") or {}).get("aggregate")
        if census:
            obj = census["objects"]
            share = obj["the_share"]
            edges = census["derivation_edges"]
            print(
                "  graph_census (report-only, NOT a gated metric): "
                f"objects={obj['total']} "
                f"the_prefixed={obj['the_prefixed']} "
                f"the_share={'n/a (no Objects)' if share is None else f'{share:.1%}'} "
                f"objects_with_derivation_link={obj['with_derivation_link']} "
                f"extractedFrom={edges['extractedFrom']['anchored']}/"
                f"{edges['extractedFrom']['total']} anchored "
                f"references={edges['references']['anchored']}/"
                f"{edges['references']['total']} anchored "
                f"(excluded: containment="
                f"{edges['references'].get('containment_excluded', 0)}, "
                f"identity={edges['references'].get('identity_excluded', 0)})"
            )
        semantic = report.get("semantic_judge")
        if semantic and semantic.get("status") == "completed":
            print("  semantic_judge (additive, NOT a gated metric):")
            print(f"    band_weighted_score: {semantic['band_weighted_score']}")
            print(f"    probability_mean:    {semantic['probability_mean']}")
            print(f"    survival>=0.50:      {semantic['semantic_survival_rate']}")
            print(f"    band_distribution:   {semantic['band_distribution']}")
            print(f"    pin:                 {semantic['pin']}")
        elif semantic:
            print(f"  semantic_judge: {semantic.get('status')} "
                  f"({semantic.get('error')})")
        if report.get("notes"):
            for note in report["notes"]:
                print(f"  note: {note}")
        # #4860: a failed run states WHY on stdout, not only inside the
        # receipt.  `--json` already dumps the whole report, but that is an
        # opt-in flag, so the default invocation printed the status line and
        # nothing else while the cause lived only in the `--out` file.
        for line in failed_run_diagnostics(report):
            print(f"  log: {line}")
        receipt = build_receipt(report)
        issues = validate_receipt(receipt)
        print(f"receipt valid: {not issues}" + (f" ({'; '.join(issues)})" if issues else ""))
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
            print(f"receipt written: {args.out}")
        if args.json:
            print(json.dumps(report, indent=2))
        # #2105 (indicator 3) — the SAME root `#10773` fixed in
        # `tools/longmem_eval/w7_publish.py`: a gate that PRINTS its verdict
        # instead of failing the process.  Measured at this head (f171c6bc1ef):
        # a completed `pass` run whose receipt shape was invalid printed
        # `receipt valid: False (<clause>)` and fell through to `EXIT_OK`, so
        # `run … && publish` read an unpublishable artifact as a pass.  R12's
        # failure shape — a number published on an identity that cannot back
        # it — arriving through the one channel nothing tested: no sibling
        # assertion in `tests/eval/write_path/test_write_path_runner.py` read
        # the exit code of a COMPLETED run whose receipt was invalid (the
        # exit-code reads that file does make are on the `bless` arm and on
        # failed runs), so the gate was fully exercised and still did not fail.
        #
        # Deliberately AFTER the `--out` write and the `--json` dump: the
        # `#10773` write-then-fail rule — the invalid artifact is the evidence
        # an auditor re-runs `validate_receipt` over, so it must survive the
        # refusal.  (`bless` and `validate-receipt` share the FAIL-THE-PROCESS
        # half of that rule and neither follows its write-then-fail ORDER:
        # `bless` refuses before it writes a baseline, and `validate-receipt`
        # writes nothing at all.  This arm is the only one that both writes the
        # artifact it refused and must therefore do it before refusing.)  `EXIT_RUNNER_ERROR` (1) — not 2 — because a
        # receipt that fails its own shape check is a RUNNER error, never the
        # benign "inconclusive" state `2` documents.
        if issues:
            return EXIT_RUNNER_ERROR
        if report["run_status"] != "completed":
            return EXIT_RUNNER_ERROR
        if report["verdict"] == schema.VERDICT_REGRESSION:
            return EXIT_REGRESSION
        if report["verdict"] == schema.VERDICT_INCONCLUSIVE:
            return EXIT_INCONCLUSIVE
        return EXIT_OK

    if args.command == "bless":
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
        r_issues = validate_receipt(receipt)
        if r_issues:
            print("receipt invalid: " + "; ".join(r_issues), file=sys.stderr)
            return EXIT_RUNNER_ERROR
        if receipt["run_status"] != "completed":
            print(f"cannot bless a {receipt['run_status']!r} run", file=sys.stderr)
            return EXIT_RUNNER_ERROR
        # REVIEW-FIX (findings 1+4): bless targets the posture's baseline
        # file (llm → baselines/main.json, m2 → baselines/m2.json) — the
        # receipt's resolved_config names the lane, and cross-posture bless
        # is a config mismatch caught below by bless_baseline.
        bless_posture = (receipt.get("resolved_config") or {}).get(
            "extractor_posture", "llm")
        previous = corpus.load_baseline(args.root, posture=bless_posture)
        previous_metrics = previous.get("metrics") or {}
        corpus_bless = args.corpus_bless
        protocol_bless = args.protocol_bless
        hash_changed = bool(previous.get("fixtures_hash")) and \
            receipt["corpus_hash"] != previous.get("fixtures_hash")
        pin_changed = bool(previous.get("judge_pin")) and \
            receipt.get("judge_pin") != previous.get("judge_pin")
        if receipt["verdict"] == schema.VERDICT_INCONCLUSIVE:
            # Inconclusive is blessable ONLY as the first publish against the
            # pending baseline (no committed targets yet — benchmark-first)
            # or as a --corpus-bless / --protocol-bless of an INTENTIONAL
            # change (new corpus or new judge protocol ⇒ no comparability ⇒
            # re-pin, recorded in history).
            if previous_metrics and not (corpus_bless or protocol_bless):
                print("cannot bless an inconclusive run against committed targets "
                      "(use --corpus-bless for a corpus regeneration or "
                      "--protocol-bless for a judge re-pin)",
                      file=sys.stderr)
                return EXIT_RUNNER_ERROR
            if not (corpus_bless or protocol_bless):
                if receipt["corpus_hash"] != previous.get("fixtures_hash"):
                    print("cannot bless first publish: corpus hash mismatch", file=sys.stderr)
                    return EXIT_RUNNER_ERROR
                if receipt["resolved_config"] != previous.get("config"):
                    print("cannot bless first publish: resolved-config mismatch", file=sys.stderr)
                    return EXIT_RUNNER_ERROR
            elif corpus_bless and not hash_changed:
                print("cannot bless: --corpus-bless given but the run is on the "
                      "SAME corpus (no fixtures_hash change)" +
                      (" and the --protocol-bless flag is redundant here"
                       if protocol_bless else "") +
                      " — use the ordinary bless", file=sys.stderr)
                return EXIT_RUNNER_ERROR
            elif protocol_bless and not pin_changed:
                print("cannot bless: --protocol-bless given but the run uses the "
                      "SAME judge pin" +
                      (" and the --corpus-bless flag is redundant here"
                       if corpus_bless else "") +
                      " — use the ordinary bless", file=sys.stderr)
                return EXIT_RUNNER_ERROR
            elif corpus_bless and protocol_bless and not (hash_changed and pin_changed):
                # A legitimate corpus regeneration PLUS a judge bump needs BOTH
                # flags (schema requires both changes blessed deliberately); a
                # run that changes only one with both flags falls through to the
                # schema-level rejection below with its precise message.
                pass
        run = {
            "date": receipt["date"],
            "fixtures_hash": receipt["corpus_hash"],
            "config": receipt["resolved_config"],
            "metrics": receipt["metrics"],
            "judge_pin": receipt["judge_pin"],
            "failure_classes": [
                d.get("failure")
                for r in receipt.get("session_results", [])
                for d in r.get("failed_units", [])
            ],
        }
        try:
            blessed = schema.bless_baseline(
                previous, run, justification=args.justification,
                corpus_bless=corpus_bless,
                protocol_bless=protocol_bless,
            )
        except ValueError as exc:
            print(f"cannot bless: {exc}", file=sys.stderr)
            return EXIT_RUNNER_ERROR
        b_issues = schema.validate_baseline(blessed)
        if b_issues:
            print("blessed baseline invalid: " + "; ".join(b_issues), file=sys.stderr)
            return EXIT_RUNNER_ERROR
        print("blessed baseline:")
        print(json.dumps(blessed, indent=2))
        if args.write:
            target = corpus.baseline_path(args.root, posture=bless_posture)
            target.write_text(json.dumps(blessed, indent=2) + "\n", encoding="utf-8")
            print(f"written: {target}")
        return EXIT_OK

    if args.command == "validate-receipt":
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
        issues = validate_receipt(receipt)
        if issues:
            print("invalid:" + "\n  ".join(["", *issues]))  # #2174-lint RUF005
            return EXIT_RUNNER_ERROR
        print("valid")
        return EXIT_OK

    if args.command == "calibrate":
        from tests.eval.write_path import calibration  # lazy: CLI-only

        if args.receipt is None and args.sample is None:
            parser.error("calibrate needs --receipt and/or --sample")
        if args.receipt is not None:
            receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
            semantic = receipt.get("semantic_judge")
            if not isinstance(semantic, dict) or semantic.get("status") != "completed":
                print(
                    "receipt carries no completed semantic_judge block — "
                    "run with --judge semantic first",
                    file=sys.stderr,
                )
                return EXIT_RUNNER_ERROR
            sample = calibration.build_calibration_sample(
                semantic, n=args.n, run_id=receipt.get("run_id")
            )
            if args.out is not None:
                calibration.write_sample(sample, args.out)
                print(f"calibration sample written: {args.out}")
            print(f"bands_present={sample['bands_present']} "
                  f"bands_missing={sample['bands_missing']} "
                  f"n_units={sample['n_units']} band_span={sample['band_span']}")
            report = calibration.calibration_report(sample)
        else:
            sample = calibration.load_sample(args.sample)
            report = calibration.calibration_report(sample)
        print("calibration report:")
        print(json.dumps(report, indent=2))
        print("labels_pending" if report["labels_pending"]
              else "labels complete — κ/α reported above")
        return EXIT_OK

    if args.command == "prescreen-audit":
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
        semantic = receipt.get("semantic_judge")
        if not isinstance(semantic, dict) or semantic.get("status") != "completed":
            print(
                "receipt carries no completed semantic_judge block — run with "
                "--judge semantic first",
                file=sys.stderr,
            )
            return EXIT_RUNNER_ERROR
        screen = prescreen_mod.build_prescreen(
            args.prescreen,
            **({"model": args.prescreen_model} if args.prescreen_model else {}),
        )
        report = prescreen_mod.audit_receipt(semantic, screen)
        print(f"prescreen={report['screen']} "
              f"units_screened={report['units_screened']}/{report['units_total']} "
              f"(same_fact={report['screened_same_fact']} "
              f"likely_not={report['screened_likely_not']})")
        print(f"judge_calls: {report['judge_calls_total_without_screen']} → "
              f"{report['judge_calls_total_without_screen'] - report['judge_calls_saved']} "
              f"(saved {report['judge_calls_saved']}; "
              f"sessions_fully_screened={report['sessions_fully_screened']}/{report['sessions_total']}, "
              f"{report['judge_calls_per_session']} calls/session)")
        stage_audit = report["screen_audit"]
        screen_errors = int(stage_audit.get("errors") or 0)
        print(f"probe_chars_removed={report['probe_chars_removed']} "
              f"agreement={report['agreement']} "
              f"({report['agreement_n']}/{report['agreement_denominator']} judged) "
              f"screen_errors={screen_errors}")
        if report["reference_note"]:
            print(f"⚠ {report['reference_note']}", file=sys.stderr)
        if report["agreement"] is not None and report["agreement"] < 1.0:
            print(f"disagreements (max 20): {report['disagreements']}")
        # Fail CLOSED on the measurement.  A stage that cannot load abstains
        # EVERY unit; a stage that loads but raises inside ``screen()`` (e.g. a
        # ``--prescreen-model`` that is not a 3-class NLI head) is swallowed by
        # the stage's own fail-open handler.  In BOTH cases the report reads
        # ``units_screened=0, agreement=None`` — indistinguishable, by exit
        # code, from a genuine "this stage screens nothing" measurement, which
        # is exactly the number this tool exists to get right.  A PARTIAL fault
        # does not refuse (the report is still informative); it is surfaced by
        # the ``screen_errors`` count on every line.
        vacuous = not stage_audit.get("available", True) or (
            screen_errors > 0 and report["units_screened"] == 0
        )
        if vacuous:
            reason = stage_audit.get("load_error") or (
                f"the stage produced no verdict and failed on all "
                f"{screen_errors} units it was asked about"
            )
            print("⚠ the stage produced NO verdicts, so this report is NOT a "
                  f"measurement — {reason}", file=sys.stderr)
            return EXIT_RUNNER_ERROR
        if args.json:
            print(json.dumps(report, indent=2))
        return EXIT_OK

    parser.error(f"unknown command {args.command!r}")
    return EXIT_RUNNER_ERROR


if __name__ == "__main__":
    raise SystemExit(_main())
