"""Dreaming — background EP stabilization for the Tortoise graph (#85).

Two-tier architecture (fast path + slow path):
  Fast path:  per-query impact-subgraph EP via compute_confidence(anchors=...)
  Slow path:  dreaming — whole-graph/incremental EP stabilization

The Dreamer reuses the landed fast-path selector (_bfs_select_operators) and
the batch-I/O EP engine (TortoiseEP). It is the Tortoise analogue of memory
consolidation / sleep consolidation: not answering a query, keeping the graph
honest after batch writes.

Design (Hybrid C, #85):
- ``dream(anchors, hops)`` — incremental: BFS from anchor points, run EP on
  the affected subgraph, write back confidences.
- ``dream_all()`` — full-graph stabilization from all non-operator points.
- ``dream_window(budget)`` (epic 903-C3, #1241) — stale-first scheduler:
  each pass refreshes the stalest window (staleness-ranked top-N ∪
  retained-dirty-roots), per-pass operator budget bounded by the existing
  200-op selector cap, operator-set dedup across windows (fixes the
  dream_all double-BFS), atomic UNWIND freshness write-back (#1240).
- Async decoupling: fast-path queries never block on dreaming (dreaming is
  triggered post-batch, lazy-on-read, or on-demand via SDK/MCP).

Concurrency contract (#85):
- Embedded mode: dreaming runs synchronously in-band after write batches
  (no daemon thread — avoids SQLite/redislite single-writer hazards, #6761,
  and the #176 process leak). Latency budget: ≤500ms on the dirty subgraph.
- Hosted mode: per-tenant async queue in hosted_api.py; cooperative asyncio
  tasks (server-mode FalkorDB handles concurrency natively).

Calibration posture (#1157): dreaming WRITES n.confidence, so it is an EP
write surface — the SDK-level ``dream()`` gate (require_calibration) refuses
uncalibrated runs before any EP work (CalibrationError), same posture as
compute_confidence. This class is internal; the gate lives on the public
``TortoiseSDK.dream`` surface so dream_all → dream chunks inherit it.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable, Mapping

from .live import (
    _live_only,  # #11935 L4: the ONE live predicate (draft + terminal)
    epistemic_label_queries,  # #7853: id-anchored label sweep
)

_log = logging.getLogger(__name__)


def _pg_row_cols(row, columns: tuple[str, ...]) -> tuple:
    """Read *columns* positionally from a tuple row or by name from a mapping row."""
    if isinstance(row, Mapping):
        return tuple(row.get(col) for col in columns)
    if not isinstance(row, (list, tuple)):
        return tuple(None for _ in columns)
    return tuple(row[i] if i < len(row) else None for i in range(len(columns)))


def _decode_record_embedding(raw) -> list[float] | None:
    """Decode a Postgres ``public.concept.embedding`` value into a float vector."""
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
            return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, (list, tuple)) and raw:
        try:
            return [float(x) for x in raw]
        except (TypeError, ValueError):
            return None
    return None


def _load_topic_cache_from_record(cur, *, org_id: str, graph_id: str):
    """Hydrate a :class:`ConceptCache` from the Postgres truth store.

    Delegates to ``ConceptCache.load_from_record`` when the parallel SKOS
    loader (#16500) is present; otherwise reads ``public.concept_scheme``,
    ``public.concept`` and SKOS ``public.relation`` rows directly with the
    same column mapping. Kept local to ``dream.py`` so the two lanes do not
    conflict in ``concept_cache.py``.
    """
    from .concept_cache import ConceptCache

    loader = getattr(ConceptCache, "load_from_record", None)
    if callable(loader):
        return loader(cur, org_id=org_id, graph_id=graph_id)

    cache = ConceptCache()
    cur.execute(
        "SELECT id, slug, role, governance_mode, title, description "
        "FROM public.concept_scheme "
        "WHERE org_id = %s AND graph_id = %s ORDER BY id",
        (org_id, graph_id),
    )
    scheme_roles: dict[str, str] = {}
    scheme_slugs: dict[str, str] = {}
    for row in cur.fetchall() or []:
        sid, slug, role, gov, title, desc = _pg_row_cols(
            row, ("id", "slug", "role", "governance_mode", "title", "description")
        )
        if not sid or not slug:
            continue
        resolved_role = str(role or "topic")
        cache.upsert_scheme(
            scheme_id=str(sid),
            slug=str(slug),
            role=resolved_role,
            governance_mode=str(gov or "open"),
            title=str(title or slug),
            description=desc,
        )
        scheme_roles[str(sid)] = resolved_role
        scheme_slugs[str(sid)] = str(slug)

    cur.execute(
        "SELECT id, scheme_id, slug, pref_label, alt_labels, definition, "
        "status, origin, pack_id, behavior, superseded_by, props "
        "FROM public.concept "
        "WHERE org_id = %s AND graph_id = %s ORDER BY id",
        (org_id, graph_id),
    )
    for row in cur.fetchall() or []:
        (
            cid, sid, slug, pref, alts, defn, status, origin,
            pack_id, beh, sup_by, props,
        ) = _pg_row_cols(
            row,
            (
                "id", "scheme_id", "slug", "pref_label", "alt_labels",
                "definition", "status", "origin", "pack_id", "behavior",
                "superseded_by", "props",
            ),
        )
        if not cid or not sid or not slug or not pref:
            continue
        if isinstance(alts, str):
            try:
                alts = json.loads(alts)
            except (TypeError, ValueError):
                alts = []
        if isinstance(beh, str):
            try:
                beh = json.loads(beh)
            except (TypeError, ValueError):
                beh = None
        if isinstance(props, str):
            try:
                props = json.loads(props)
            except (TypeError, ValueError):
                props = {}
        scope_note = props.get("scope_note") if isinstance(props, Mapping) else None
        cache.upsert_concept(
            concept_id=str(cid),
            scheme_id=str(sid),
            scheme_role=scheme_roles.get(str(sid), "topic"),
            scheme_slug=scheme_slugs.get(str(sid), ""),
            slug=str(slug),
            pref_label=str(pref),
            alt_labels=alts if isinstance(alts, (list, tuple)) else (),
            definition=defn,
            scope_note=scope_note if isinstance(scope_note, str) else None,
            status=str(status or "live"),
            origin=str(origin or "runtime"),
            pack_id=pack_id,
            behavior=beh if isinstance(beh, Mapping) else None,
            superseded_by=sup_by,
        )

    cur.execute(
        "SELECT src_key, rel_type, tgt_key FROM public.relation "
        "WHERE org_id = %s AND graph_id = %s "
        "AND rel_type IN ('BROADER', 'RELATED', 'EXACT_MATCH') "
        "AND src_label = 'Concept' AND tgt_label = 'Concept'",
        (org_id, graph_id),
    )
    for row in cur.fetchall() or []:
        src_id, rel_type, tgt_id = _pg_row_cols(
            row, ("src_key", "rel_type", "tgt_key")
        )
        if not src_id or not rel_type or not tgt_id:
            continue
        cache.link_concepts(
            str(src_id), str(rel_type), str(tgt_id), strict_endpoints=False,
        )
    return cache

# Default EP subgraph expansion for incremental dreaming. _mark_dirty seeds
# 1-hop; the dream expands to max_hops for full propagation. DO NOT reduce
# below 2 without expanding _mark_dirty (contract, #85).
DEFAULT_MAX_HOPS = 2

# Default per-pass window budget for the stale-first scheduler (epic 903-C3,
# #1241; now CONFIGURABLE per #1338 — see resolve_window_budget).
#
# WHY IT STAYS 200. #1338 asked for a production-sane default (e.g. 10_000) on
# the grounds that 200 operators/pass needs 25-2,500 passes to cover the
# recorded production range (5k-500k operators, ``06-diagnostics.md``). The
# coverage arithmetic is right, but the MEASUREMENT does not support paying for
# it with a bigger window: ``dream_window`` passes the budget BOTH as the
# operator cap AND as the claim-window size, and the claim window is what
# ``_bfs_select_operators`` walks hop by hop. On a 5,001-claim synthetic graph
# (``graph-scripts/dream-scale-bench.py``) a 5,000-claim window reliably raised
# FalkorDB's ``Query timed out`` while windows <= 2,000 completed — so a 50x
# default is a per-pass RELIABILITY regression, not a free win. Raising the
# default is therefore left to the operator, who can read their own deployment's
# numbers, instead of being imposed on every deployment by this file.
#
# The coverage cycle is tunable WITHOUT a code change:
# ``TORTOISE_DREAM_WINDOW_BUDGET``. Passes per cycle =
# ceil(operators / budget): 25/2,500 at the default for 5k/500k operators,
# 5/500 at 1,000, 1/50 at 10,000. Raise it only with a measured window cost —
# the per-pass bound IS the only bound on a window pass (window passes do NOT
# consume the #329 hourly full-pass bucket; plan W7, re-evaluated at #1338),
# which is why the shipped value is the conservative one.
#
# budget=None resolves to the configured default (every pass bounded by
# construction); an explicit budget overrides it; budget=0 → no-op;
# budget >= graph → single pass (window = whole graph, degenerates to full).
DEFAULT_WINDOW_BUDGET = 200

#: Env override for the stale-first per-pass operator budget (#1338). Read on
#: EVERY resolution (never cached at import) so an operator can retune a
#: running deployment without a restart, and so tests stay order-independent.
DREAM_WINDOW_BUDGET_ENV = "TORTOISE_DREAM_WINDOW_BUDGET"


def resolve_window_budget(budget: int | None = None) -> int:
    """Effective per-pass window budget for the stale-first scheduler (#1338).

    Precedence: an explicit ``budget`` always wins (including ``0`` → the I1
    no-op contract) → ``TORTOISE_DREAM_WINDOW_BUDGET`` when set to a
    non-negative integer → :data:`DEFAULT_WINDOW_BUDGET`.

    A malformed or negative value is a WARNING and falls back to the default,
    never a silent behaviour change: ``-1`` would otherwise read as "unbounded"
    at every ``budget_used <= budget`` comparison and ``0`` as "no-op for every
    scheduled pass" — both are the opposite of what an operator typing a typo
    intended, and both fail silently. ``0`` is therefore only reachable by
    passing it EXPLICITLY.
    """
    if budget is not None:
        return budget
    raw = os.environ.get(DREAM_WINDOW_BUDGET_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_WINDOW_BUDGET
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        _log.warning(
            "#1338: %s=%r is not an integer — using the default window "
            "budget %d", DREAM_WINDOW_BUDGET_ENV, raw, DEFAULT_WINDOW_BUDGET,
        )
        return DEFAULT_WINDOW_BUDGET
    if value < 0:
        _log.warning(
            "#1338: %s=%d is negative — using the default window budget %d",
            DREAM_WINDOW_BUDGET_ENV, value, DEFAULT_WINDOW_BUDGET,
        )
        return DEFAULT_WINDOW_BUDGET
    return value


# Claim-anchor chunk size for windowed passes over large windows (mirrors
# dream_all's batch_size default) — bounds EP cache memory when the window
# degenerates to the whole graph (all-null / budget >= graph).
WINDOW_CLAIM_BATCH = 2000

# Embedded in-band latency budget (seconds). If a dream exceeds this, the
# caller falls back to lazy-read + the scheduled dream_all (#85).
EMBEDDED_LATENCY_BUDGET_S = 0.5

# The operator-less, live, non-operator `:Point` predicate — the population EP
# can never compute, which `_trivial_stamp` therefore stamps directly.
#
# #11823 (#12116 review A-P3): ONE spelling INSIDE this module. It was inline
# in `_trivial_stamp` twice already, and any future reader of that population
# must not hand-copy the literal a third time (the #7505 neutral-link class, or
# a status-vocabulary widening, would silently desynchronise them).
#
# ⚠️ The HEALTH BLOCK does not import this constant: its `operator_less_claims`
# is derived as `graph_live - points_edged` (a positive traversal) because the
# negated pattern below measured 76.6 ms per 1 000 claims — 57% of that census
# — on a POLLED endpoint (#12116 review P2). The two therefore agree by VALUE,
# not by text, and `tests/test_11823_propagation_cap_signal.py`
# (`test_untested_operator_less_population_matches_trivial_stamp`) is what keeps
# them equal. ⛔ That test builds ITS query FROM this constant (#12138 §6), so a
# drift that REMOVES or RE-SPELLS the excluded status, NARROWS the `IMPL|NAND`
# alternation, or un-negates/removes the edge term reddens it — measured on this
# fixture, whose true count is 2: dropping the status clause 2→3, substituting
# the excluded status (`<> 'draft'` → `<> 'archived'`) 2→3, narrowing the
# alternation to `IMPL` 2→4, and un-negating the edge term 2→6 (removing that
# term entirely 2→8). ⛔ A WIDENING is INVISIBLE only for a value this fixture
# does not CARRY: widening the alternation to `IMPL|NAND|INPUT` leaves the count
# at 2 and the test GREEN (the two counted nodes are edge-free, so no widening of
# the EDGE pattern can touch them), as does excluding a status no node here
# carries (`'archived'`). Excluding one it DOES carry reddens — measured: also
# excluding `'live'` gives 2→0. Before #12138 the test compared against a third
# hand-copied literal and could not see this constant move at all.
# Two of this constant's clauses are NOT observable on that fixture, measured:
# every Point there carries an explicit status (so the `status IS NULL` arm is
# invisible — and it is load-bearing, since it is what keeps a status-absent
# Point in BOTH populations; the fix is a status-ABSENT node here, NOT a node of
# some other status, which cannot tell the two spellings apart), and every
# operator Point is edged (so the `is_operator` conjunct is indistinguishable
# from `NOT (n)-[:IMPL|NAND]-()`). An EDGE-LESS operator
# (`create_point(..., is_operator=True)` builds one where `create_operator`
# always wires an edge) has **NO pin** today: nothing that OBSERVES the
# trivial-stamp population carries one, so WIDENING the conjunct stays green on
# this fixture — measured: dropping the conjunct leaves the count at 2. ⛔ That is
# a FIXTURE gap, not an unfixable residual: adding ONE edge-less operator node
# keeps the count at 2 as written and moves it 2→3 under the widened conjunct
# (measured), so a single node pins it. (What IS pinned is the OPPOSITE edge of the
# same conjunct: NARROWING `= false` to `IS NULL` drops every
# `is_operator: false` claim, and the passes that must trivially stamp an
# isolated claim redden — `tests/test_epic903_freshness.py`. That mutation says
# nothing about an edge-less operator, which is why it is not a pin for this
# drift.)
# ⛔ And the additive-widening class is pinned only for a status this fixture
# CARRIES — measured: widening the clause to exclude `'live'` as well reddens it
# (2→0), while excluding `'archived'`, which no node here carries, leaves it
# GREEN. Whoever widens the vocabulary to exclude a status that appears in real
# graphs must add a node of that status to this fixture; until then that
# widening is silent (measured: `'archived'` → count stays 2).
# The block keeps deriving its own number because the negated pattern is a
# production cost and that test's handful of nodes is the only place it is
# affordable.
#
# #11935 L4: the status conjunct is NO LONGER spelled here — it is
# `live._live_only('n.status')`, the ONE live predicate, so this population
# excludes the terminal vocabulary (`TERMINAL_EXCLUDED_STATUSES`) as well as
# drafts. Before it, a RETRACTED claim whose operator edge stayed attached (the
# #11926 target-revision shape) was trivially stamped as if EP could reach it,
# while the census's own denominator counted it too — both halves now agree with
# EP's liveness rule instead of a private draft-only spelling.
TRIVIAL_STAMP_PREDICATE = (
    "(n.is_operator IS NULL OR n.is_operator = false) "
    f"AND {_live_only('n.status')} "
    "AND NOT (n)-[:IMPL|NAND]-()"
)


class Dreamer:
    """Incremental + whole-graph EP stabilization.

    Thread-safe: a lock serializes dream runs so concurrent triggers
    (post-batch, lazy-read, explicit) never overlap on the same SDK.
    """

    def __init__(self, sdk):
        self._sdk = sdk
        self._lock = threading.Lock()
        # #1163 (multi-process EP): per-pass observability for the SDK
        # adapters — _last_flush_skipped = the EP stale-run guard fired (a
        # concurrent write advanced the epoch mid-run → the pass's flush and
        # the dirty-root sweep must stand down); _last_run_ep_version = the
        # epoch snapshot the pass started from (the sweep only clears graph
        # flags stamped at or before it — never a newer process's marking).
        self._last_flush_skipped: bool = False
        # #16801: affected claims refused at a partial-residency truncation
        # boundary in the last pass — a deliberate zero-write, not a silent
        # no-op (read by sdk._guard_dream_progress).
        self._last_boundary_refusal_count: int = 0
        self._last_run_ep_version: int = 0
        # #3139: belief-state writes performed by the last pass — the single
        # choke point is ``_ep_run_batch`` (the UNWIND confidence write-back).
        # The SDK adapters read this to refuse a success-shaped pass that
        # wrote zero belief state (the silent no-op).
        self._last_belief_write_count: int = 0
        # #6211: what the operator SELECTION of the last local pass actually
        # did — ``{truncated, operators_seen, operators_used, op_cap}`` from
        # ``_bfs_select_operators``' opt-in stats. ``_last_operator_count`` is
        # the POST-cap size, so a capped pass and a complete one were
        # indistinguishable to every caller; the SDK adapter reads this to
        # report the cap on the no-arg compute_confidence result, whose priors
        # come from this pass.
        self._last_selection_stats: dict = {}
        # #3139: the full pass's reachable-affected set. ``dream_all`` returns
        # a COUNT (``total_affected``) to keep the pinned I1 key-set, so the
        # set is stashed here for the caller's dirty-root sweep — without it
        # ``_dream_full`` swept an empty set and the backlog never cleared.
        self._last_affected_claims: set[str] = set()
        self._last_topic_consolidation: dict = {}

    def _snapshot_ep_epoch(self) -> None:
        """Capture the graph's current EP epoch as this pass's world-view."""
        self._last_flush_skipped = False
        self._last_belief_write_count = 0
        self._last_boundary_refusal_count = 0
        try:
            self._last_run_ep_version = self._sdk._ep_epoch()
        except Exception:  # noqa: BLE001, RUF100
            self._last_run_ep_version = 0

    # ── Incremental ────────────────────────────────────────────────

    def dream(self, anchors: list[str], max_hops: int = DEFAULT_MAX_HOPS,
              direction: str = "both",
              stamp_dreamed_at: bool = True,
              trivial_stamp: bool = True,
              op_cap: int = 200,
              warm_start: bool = True,
              before_run: Callable[[list[str]], None] | None = None) -> dict:
        """Run EP over the subgraph reachable from ``anchors``.

        Reuses the fast-path selector (analyze._bfs_select_operators, capped
        at 200 operators) and TortoiseEP.run with batch I/O. Returns
        {iterations, converged, affected_claims}.

        ``before_run`` (#7739): called with the run's SEED IDS — the operators
        the selector chose plus the direct-edge factor endpoints — AFTER the
        selection and BEFORE ``ep.run``/any write (it fires even when the
        selection is EMPTY, so the caller can still gate the anchors it was
        asked to dream). The SDK uses it to evaluate the calibration gate
        against exactly what the pass is about to consume: ``ep.run``
        re-expands ``max_hops`` from those seeds, so a gate derived from the
        ANCHORS' own closure is narrower than the run
        (measured: one extra hop at ``max_hops=3`` on a chain) and would let an
        uncalibrated point inside the consumed set run ungated. Passing the
        seeds through this hook keeps one selection and one derivation, which
        is why the gate cannot drift from the pass.

        Epic 903-C2 (#1240) — freshness write-back:
        - The per-claim confidence write-back loop is replaced by a SINGLE
          UNWIND batch that SETs confidence + lastDreamedAt + updatedAt for
          all affected claims together (mirrors ``_flush_cache``'s shape) —
          atomic: both-or-neither, no N+1 writes, no partial writes (confidence reads are still per-claim — unchanged from pre-fix).
        - ``lastDreamedAt`` is stamped ONLY when the run converged (a failed
          run keeps old stamps — retention semantics, W4) AND
          ``stamp_dreamed_at`` is set. The fast path (compute_confidence)
          never passes this flag and never stamps.
        - Operator-less anchors (live claims with no IMPL/NAND edges — EP can
          never cover them) get a trivial stamp in the local pass when
          ``trivial_stamp=True`` (dream_all disables it and runs its own
          graph-wide scan instead, reporting ``scanned_count``).

        #780: draft Points/operators are EXCLUDED by default (EP only runs
        over live claims); there is no include_draft escape hatch on this
        surface — call TortoiseEP.run(include_draft=True) directly for
        legacy behavior.

        #1157 calibration: this is an EP WRITE surface (persists
        n.confidence). Callers must ensure the graph is gated before an EP
        write happens: the SDK passes ``before_run`` (gate evaluated on the
        seeds this pass will run, still fail-closed before any write), and
        the whole-graph modes are gated by the SDK before the call. Do not
        invoke Dreamer directly with uncalibrated graphs and no ``before_run``.

        ``op_cap`` (epic 903-C6, #1244): the BFS operator-selection cap for
        this pass. ``budget=None`` on the SDK surface resolves to the
        existing 200-op selector default (I1); an explicit budget overrides
        it. ``_last_operator_count`` is set to the selected operator-set
        size (after cap truncation) and ``_last_selection_stats`` to the
        selector's own report (``truncated`` / ``operators_seen`` /
        ``operators_used``, #6211) — read by ``compute_confidence``'s no-arg
        fold and by nothing else. It is NOT part of the pinned I1 result
        key-set: ``budget_used`` is the separate ``_last_operator_count``,
        and the local result carries no ``truncated`` of its own.
        """
        if not anchors:
            self._last_operator_count = 0
            self._last_belief_write_count = 0
            self._last_boundary_refusal_count = 0
            self._last_selection_stats = {}
            return {"iterations": 0, "converged": True, "affected_claims": []}
        with self._lock:
            self._snapshot_ep_epoch()
            proj = self._sdk._get_proj()
            from .analyze import _bfs_select_operators
            stats: dict = {}
            operator_ids, factor_anchors = _bfs_select_operators(
                proj, anchors, max_hops=max_hops, rel_filter="IMPL|NAND",
                direction=direction, op_cap=op_cap,
                stats=stats,
            )
            # A9 (epic #902 §5.6): the selection set ALSO carries direct-edge
            # factor anchors — a direct-edge-only subgraph yields ZERO
            # operator ids but a non-empty direct-factor selection. ep.run
            # accepts plain-point seeds (Batch 3 runs the operator-less
            # direct edges they participate in), so the run seeds = operators
            # + the anchor endpoints; both-empty is the ONLY vacuous case.
            seed_ids = list(operator_ids)
            for (src, tgt, _t) in factor_anchors:
                seed_ids.append(src)
                seed_ids.append(tgt)
            seed_ids = list(dict.fromkeys(seed_ids))  # dedup (order is not
            # deterministic — operator_ids is a set, hash-randomized across
            # processes; harmless: EP factors are order-independent and
            # affected_claims is a set)
            # #7739: the caller's gate (the SDK calibration gate) runs here —
            # on the seeds ``ep.run`` is about to receive, after the ONE
            # selection this pass performs, and BEFORE any EP work or write.
            # Fail-closed: raising here leaves the graph untouched. It fires
            # even for an EMPTY selection: a dream asked to recompute an
            # uncalibrated anchor must still refuse (the pre-#7739 posture),
            # even though the empty-seed branch below only trivially stamps.
            if before_run is not None:
                before_run(seed_ids)
            # Only a pass that got PAST the gate publishes its selection
            # report (#7739 review, #6211's hazard in reverse): a refused pass
            # runs no EP and writes no metrics, so leaving a count/stats here
            # would describe a pass that never ran.
            self._last_operator_count = len(operator_ids)
            self._last_selection_stats = stats
            if not seed_ids:
                # Epic 903-C2 (#1240): operator-less anchors (isolated claims
                # with no operators AND no direct edges). There is no EP to
                # run — but the local pass still trivially stamps them so a
                # freshly written isolated claim gets lastDreamedAt instead of
                # staying null forever (the pre-fix seed-empty early return
                # never stamped). Draft anchors are excluded by the scan's
                # liveness filter, so draft-only dirty roots stay unstamped
                # (the zero-affected retention path, #780).
                if stamp_dreamed_at and trivial_stamp:
                    stamped = self._trivial_stamp(proj, anchors)
                    # #9275: `key=str` — `_trivial_stamp` returns `n.id` from the
                    # engine, and a hand-written numeric id is orderable only
                    # against its own type. This early return precedes
                    # `ep.run()` entirely, so no claim has been admitted by EP
                    # here. What keeps `None` out of THIS set is the stamp's
                    # `claim_ids` form — `WHERE n.id IN $ids` cannot match a
                    # never-named id. The graph-wide form (`claim_ids=None`, used
                    # only by `dream_all`) is NOT covered: it matches an id-less
                    # isolated Point and stamps it (`scanned_count` counts it),
                    # which is the recorded residual on #9275, not something this
                    # early return can produce.
                    return {"iterations": 0, "converged": True,
                            "affected_claims": sorted(stamped, key=str)}
                return {"iterations": 0, "converged": True, "affected_claims": []}
            ep = self._sdk._get_ep()  # noqa: F841
            # #330: dream must honour the SDK's persistent evidence (baselines)
            # — hydrate graph-persisted baselines and pass a copy to ep.run.
            # run() is call-scoped, so the copy cannot leak into later runs.
            iterations, converged, affected = self._ep_run_batch(
                proj, seed_ids, max_hops, stamp_dreamed_at,
                warm_start=warm_start)
            stamp = stamp_dreamed_at and converged
            # Epic 903-C2 (#1240): operator-less anchors among the dirty roots
            # are trivially stamped in the same local pass (the EP write-back
            # above can never cover them — they have no factors). Gated on the
            # same convergence rule: a failed run stamps nothing.
            if stamp and trivial_stamp:
                affected |= self._trivial_stamp(proj, anchors)
            return {
                "iterations": iterations,
                "converged": converged,
                # #9275: `key=str`. Every member of `affected` is an id the
                # engine returned, and `_affected_claims` refuses an id-less one
                # (an unaddressable claim — see `UnaddressableClaimError`). A
                # PRESENT id that is not a string (a numeric id in a hand-written
                # graph) is addressable and runs fine; only this ordering could
                # not take it — measured: `TypeError: '<' not supported between
                # instances of 'str' and 'int'`, after the pass had stamped. The
                # same `key=str` the calibration gate uses for its own sorted
                # message (sdk.py `_uncalibrated_ep_participants`).
                "affected_claims": sorted(affected, key=str),
            }

    def _ep_run_batch(self, proj, seed_ids: list[str], max_hops: int,
                      stamp: bool, warm_start: bool = True
                      ) -> tuple[int, bool, set[str]]:
        """Run EP over ``seed_ids`` + the atomic UNWIND write-back (#1240).

        Shared by ``dream()`` and the stale-first scheduler
        (``dream_window``) so window passes reuse the EXACT
        confidence+lastDreamedAt+updatedAt single-UNWIND write-back
        (both-or-neither, no N+1 writes). ``lastDreamedAt`` is written ONLY
        when the run converged AND ``stamp`` is set — failed runs keep old
        stamps and re-enter the staleness ranking (W4 retention). Returns
        ``(iterations, converged, affected)``.
        """
        ep = self._sdk._get_ep()
        # #330: dream must honour the SDK's persistent evidence (baselines)
        # — hydrate graph-persisted baselines and pass a copy to ep.run.
        # run() is call-scoped, so the copy cannot leak into later runs.
        self._sdk._hydrate_evidence()
        # Epic 903-C4 (#1242): dream passes WARM-START — the graph-persisted
        # edge messages are the seed and the gamma-skip censors redundant
        # factor updates (bounded-error reuse). The fast path
        # (compute_confidence) never passes warm_start (default False).
        iterations, converged = ep.run(
            seed_ids, max_hops=max_hops,
            evidence=dict(self._sdk._evidence),
            warm_start=warm_start,
        )
        # #1163 (multi-process EP): the EP stale-run guard fired (a
        # concurrent write advanced the epoch mid-run) — this run's computed
        # values are stale. Stand the confidence write-back + stamping down
        # (a stale pass must not write confidence or move freshness) and
        # surface the flag for the SDK adapters (they must NOT sweep the
        # dirty roots either — the newer write's markings stay).
        self._last_flush_skipped = bool(getattr(ep, "_flush_skipped", False))
        if self._last_flush_skipped:
            self._last_belief_write_count = 0
            self._last_boundary_refusal_count = 0
            return iterations, converged, set(ep._last_affected)
        # Epic 903-C4 (#1242): DE2E-6b cost metric — the censored-update
        # counter is recorded per run (surfaced by the SDK adapters for the
        # 903-C7 health surface; never gated on wall-clock).
        self._last_warm_skipped = getattr(ep, "_warm_skipped_updates", 0)
        # #395: the write-back set == the run set by construction — consume
        # ep._last_affected (stashed by run, assigned before its early
        # returns) instead of re-running the BFS (the dream.py:88 footgun).
        # Epic 903-C2 (#1240): the batch UNWIND write-back SETs confidence +
        # lastDreamedAt + updatedAt in ONE statement (both-or-neither, no
        # N+1 writes). lastDreamedAt is written only when the run converged
        # AND stamp is set (failed runs keep old stamps — retention, W4).
        affected = set(ep._last_affected)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        stamp_now = stamp and converged
        # #16801: a claim refused at a partial-residency truncation boundary
        # carries ``mean`` None — skip it rather than writing confidence=NULL.
        # The declaration is read ONCE per pass (flag-gated, so an unarmed
        # deployment issues no query at all) and the per-claim inspection is
        # handed to ``compute_confidence`` so it is not walked twice.
        from .ep import inspect_ep_truncation_boundary
        from .residency import read_declaration, residency_enabled
        declaration = (read_declaration(proj.g) if residency_enabled()
                       else None)
        partial = declaration is not None and declaration.partial
        params_list = []
        refused = 0
        for cid in affected:
            inspection = (
                inspect_ep_truncation_boundary(
                    proj.g, cid, declaration=declaration)
                if partial else None)
            _mean = ep.compute_confidence(
                cid, _boundary_inspection=inspection).get("mean")
            if _mean is None:
                refused += 1
                continue
            params_list.append({"id": cid, "c": _mean})
        # #3139/#16801: record the belief-state write count for this pass (0 when
        # EP found no factors) — the silent-no-op guard's primary signal — plus,
        # separately, how many claims were REFUSED at the boundary, so a pass
        # that refused every claim is not read as a silent no-op.
        self._last_belief_write_count = len(params_list)
        self._last_boundary_refusal_count = refused
        if params_list:
            # #7853: the run set spans all four epistemic labels, so sweep ONE
            # query per label to keep the id index-anchored (a label predicate
            # over the UNWIND drops the per-(label, property) anchor —
            # ``tortoise/live.py``). The two SET shapes stay both-or-neither
            # (#1240); ``_journal_belief_writeback`` de-duplicates the rows a
            # multi-labelled node (``:Point:Object``) returns from >1 sweep.
            if stamp_now:
                _set = ("SET n.confidence = p.c, n.lastDreamedAt = $now, "
                        "    n.updatedAt = $now ")
            else:
                _set = "SET n.confidence = p.c, n.updatedAt = $now "
            written: list = []
            for _q in epistemic_label_queries(
                    "UNWIND $params AS p "
                    "MATCH (n:{label} {id: p.id}) " + _set +
                    "RETURN n.id"):
                written.extend(proj.g.query(
                    _q, params={"params": params_list, "now": now}).result_set)
            # #2884 D3: journal the write-back — one ConfidenceChanged per
            # committed row, with ``lastDreamedAt`` ONLY when the run
            # converged AND stamping is on (``stamp_now`` — the exact
            # condition the live SET above uses; a record claiming a stamp
            # that did not happen is a worse bug than the pre-fix loss).
            self._journal_belief_writeback(written, params_list, now, stamp_now)
        return iterations, converged, affected

    def _journal_belief_writeback(self, written, params_list: list[dict],
                                  now: str, stamp_now: bool) -> None:
        """#2884 D3: journal a committed dream confidence write-back.

        ``written`` is the ``RETURN n.id`` result of the write statement, so
        the journal set == the committed set by construction. ``lastDreamedAt``
        rides ONLY when ``stamp_now`` (converged + stamping on). Best-effort:
        the emitter is the SDK's ``_emit_event``, which no-ops without an
        event log and swallows log-write failures.
        """
        emit = getattr(self._sdk, "_emit_event", None)
        if emit is None:
            return
        by_id = {p["id"]: p["c"] for p in params_list}
        seen: set = set()
        for row in written:
            cid = row[0]
            # #7853: the per-label sweep returns a multi-labelled node once per
            # matching label — journal each committed id exactly once.
            if cid not in by_id or cid in seen:
                continue
            seen.add(cid)
            if stamp_now:
                emit("ConfidenceChanged", id=cid, confidence=by_id[cid],
                     lastDreamedAt=now)
            else:
                emit("ConfidenceChanged", id=cid, confidence=by_id[cid])

    # ── Stale-first window scheduler (epic 903-C3, #1241) ────────────

    def dream_window(self, budget: int | None = None,
                     max_hops: int = DEFAULT_MAX_HOPS,
                     warm_start: bool = True) -> dict:
        """Stale-first windowed pass (epic 903-C3, #1241).

        Refreshes the stalest chunk of the graph each pass:

            window = retained-dirty-roots ∪ staleness-ranked-top-N

        where the staleness ranking (analyze._stale_first_claims) orders
        live non-operator claims by ``lastDreamedAt ASC`` — NULL ranks
        STALEST (never dreamed → first; legacy / first-deploy / crash-mid-
        pass claims drain across passes), deterministic id tie-break — and
        the dirty-roots union guarantees non-converged regions (W4, 903-C5
        retention) reselect even when they rank outside the top-N.

        Per-pass cost is bounded by ``budget`` — distinct operators
        processed after operator-set dedup never exceeds it:
        - ``budget=None`` → ``resolve_window_budget(None)`` =
          ``TORTOISE_DREAM_WINDOW_BUDGET`` (when set) else
          :data:`DEFAULT_WINDOW_BUDGET` — every pass is bounded by
          construction.
        - ``budget=0`` → no-op result (no EP, no stamps).
        - ``budget >= graph`` → single pass (window = whole graph,
          degenerates to a full pass).
        - All-null graph (nothing ever dreamed — first deploy / legacy /
          crash recovery) → window = whole graph regardless of budget (W2).

        Operator-set dedup (scope item 4 — fixes the ``dream_all``
        double-BFS: the cap-check BFS and the inner ``dream()`` BFS
        recomputed the same subgraph): each batch's operator set is selected
        by exactly ONE ``_bfs_select_operators`` call (op_cap = budget) and
        reused for the EP run — no second BFS; sets are unioned across the
        pass's batches so overlapping windows never recompute the same
        operators.

        Write-back (#1240): every batch runs through the shared atomic
        UNWIND confidence+lastDreamedAt+updatedAt write-back with stamping
        on (scheduler passes are write-triggered); stamps land ONLY when the
        batch converged (W4 — failed runs keep old stamps and re-enter the
        ranking). Operator-less window claims are trivially stamped by a
        window-scoped scan, gated on the pass converging. Dirty roots are
        NOT cleared here — the SDK adapter (I6) maps ``operators_deduped``
        → ``budget_used`` and drives the dirty-root logic from ``converged``.

        Returns ``{mode: "stale-first", batches, converged, converged_all,
        operators_deduped, budget_used, affected_claims}`` (I6 — the SDK
        adapter adds ``coverage`` for the I1 shape).

        Side channel: ``self._last_window`` is set to the pre-pass window
        (the staleness-ranked claims + retained-dirty union) on every return
        path ([] for the no-op paths) — the SDK adapter (I6→I1 mapping)
        reads it to compute stale-first coverage WITHOUT recomputing the
        window post-pass (stamps written by the pass reorder the ranking,
        so a post-pass recomputation would be wrong — the
        all-null→whole-graph case would blow up entirely).
        """
        self._failed_window_roots = set()
        self._window_operators = set()
        eff_budget = resolve_window_budget(budget)
        if eff_budget <= 0:
            self._last_window = []
            return {"mode": "stale-first", "batches": 0, "converged": True,
                    "converged_all": True, "operators_deduped": 0,
                    "budget_used": 0, "affected_claims": []}
        with self._lock:
            self._snapshot_ep_epoch()
            proj = self._sdk._get_proj()
            from .analyze import (_bfs_select_operators,  # noqa: I001
                                  _stale_first_claims,
                                  _stale_first_count_stamped)
            # All-null graph (nothing ever dreamed): window = whole graph —
            # no point windowing a never-dreamed graph; one full pass drains
            # it (W2 all-null degenerates to full).
            if _stale_first_count_stamped(proj) == 0:
                ranked = _stale_first_claims(proj, limit=None)
            else:
                ranked = _stale_first_claims(proj, limit=eff_budget)
            # Window = staleness-ranked-top-N ∪ retained-dirty-roots (the
            # union guarantees non-converged regions reselect even outside
            # the top-N, W2/W4). Dirty roots sorted for deterministic
            # chunking (BFS collection is order-independent — sets — but the
            # window slice is not).
            ranked_set = set(ranked)
            # #9275: `key=str` — `_dirty_roots` is a set of ids the engine or
            # the caller's graph handed us, and `_mark_dirty` mirrors whatever
            # id the write path was given (`set_point_baseline(42, …)` is a
            # supported, measured shape), so the set can hold more than one id
            # TYPE. A bare `sorted()` over it is exactly the ordering crash
            # #9275 removed from the affected-claim path — `TypeError: '<' not
            # supported between instances of 'int' and 'str'` — and it fires
            # HERE, on the stale-first path, before any EP work. Ordering is
            # only for deterministic chunking; the ids' own order is irrelevant.
            window = list(ranked) + [
                d for d in sorted(self._sdk._dirty_roots, key=str)
                if d not in ranked_set
            ]
            # Epic 903-C6 (#1244): record the pre-pass window for the SDK
            # adapter (stale-first coverage = affected / window closure —
            # I1 "remaining-stale-before-pass" = the stale claims this pass
            # could reach; the closure is computed from THIS pre-pass list
            # because stamps written by the pass reorder the ranking).
            # Recovery only drains persisted work. A stale ranking must not
            # reintroduce retired or backed-off regions from another pass.
            eligible = getattr(self._sdk, "_recovery_roots", None)
            if eligible is not None:
                window = [root for root in window if root in eligible]
            self._last_window = window
            if not window:
                return {"mode": "stale-first", "batches": 0,
                        "converged": True, "converged_all": True,
                        "operators_deduped": 0, "budget_used": 0,
                        "affected_claims": []}
            seen_ops = self._window_operators
            affected: set[str] = set()
            batches = 0
            converged_all = True
            # #3139-review: aggregate the per-batch signals across the window
            # (mirrors dream_all) — a later batch with no fresh factors must
            # not erase an earlier batch's writes from the guard's view.
            total_belief_writes = 0
            any_flush_skipped = False
            for start in range(0, len(window), WINDOW_CLAIM_BATCH):
                chunk = window[start:start + WINDOW_CLAIM_BATCH]
                batches += 1
                # ONE selection per batch — the cap-check and the run share
                # it (dream_all double-BFS fix); op_cap = budget enforces the
                # per-batch operator cap deterministically (sorted-by-id
                # truncation).
                ops, factor_anchors = _bfs_select_operators(
                    proj, chunk, max_hops=max_hops, rel_filter="IMPL|NAND",
                    direction="both", op_cap=eff_budget,
                )
                # Operator-set dedup: union across the pass's batches — an
                # operator already selected by an earlier window is never
                # re-run (overlapping windows share operator sets). The
                # pass-level remaining guard keeps budget_used ≤ B even when
                # the window spans multiple batches; truncated operators stay
                # stale and re-enter the ranking next pass.
                new_ops = ops - seen_ops
                remaining = eff_budget - len(seen_ops)
                if remaining <= 0:
                    # Pass budget exhausted — defer the rest of the window to
                    # the next pass (claims stay stale, re-enter ranking).
                    break
                if len(new_ops) > remaining:
                    # #9275: `key=str` — operator ids come from the engine too,
                    # so a hand-written numeric id makes the truncation order
                    # (nothing more) undefined under a bare sort. DEFENSIVE, and
                    # UNPINNED BY DESIGN: with `op_cap=eff_budget` in the same
                    # selection and `WINDOW_CLAIM_BATCH = 2000`, reaching this
                    # arm needs > 2000 window claims AND a batch-2 selection
                    # larger than the remaining budget, which no test builds
                    # cheaply. It is kept because a bare sort here is the same
                    # crash class for one keyword, and it is recorded as
                    # unpinned rather than claimed as tested.
                    new_ops = set(sorted(new_ops, key=str)[:remaining])
                seed_ids = list(new_ops)
                for (src, tgt, _t) in factor_anchors:
                    seed_ids.append(src)
                    seed_ids.append(tgt)
                seed_ids = list(dict.fromkeys(seed_ids))
                if not seed_ids:
                    # Chunk fully covered by an earlier window's operator set
                    # (or draft-only): nothing new to run.
                    continue
                seen_ops |= new_ops
                _iterations, converged, aff = self._ep_run_batch(
                    proj, seed_ids, max_hops, stamp=True,
                    warm_start=warm_start)
                if not converged:
                    self._failed_window_roots.update(new_ops | set(aff))
                affected |= aff
                total_belief_writes += getattr(
                    self, "_last_belief_write_count", 0) or 0
                any_flush_skipped = (
                    any_flush_skipped or self._last_flush_skipped)
                converged_all = converged_all and converged
            # #3139-review: surface the pass-total signals for the SDK
            # adapter's guard (the per-batch values are overwritten above).
            self._last_belief_write_count = total_belief_writes
            self._last_flush_skipped = any_flush_skipped
            # Operator-less window claims: trivial-stamp (window-scoped scan,
            # independent of the EP flush), gated on the pass converging — a
            # failed pass stamps nothing (W4 retention).
            if converged_all:
                affected |= self._trivial_stamp(proj, window)
            return {
                "mode": "stale-first",
                "batches": batches,
                "converged": converged_all,
                "converged_all": converged_all,
                "operators_deduped": len(seen_ops),
                "budget_used": len(seen_ops),
                "affected_claims": sorted(affected, key=str),  # #9275: see dream()
            }

    def _trivial_stamp(self, proj, claim_ids: list[str] | None = None) -> set[str]:
        """Trivial-stamp ``lastDreamedAt`` for operator-less claims (epic 903-C2).

        Operator-less = live non-operator Points with NO IMPL|NAND edges — EP
        can never cover them (``run()`` early-returns when it has no factors),
        so this dedicated scan stamps them directly, independent of the EP
        flush. ``claim_ids=None`` scans the whole graph (full passes); a list
        restricts the scan to the given anchors (local passes). Returns the
        stamped claim ids — the caller UNIONS them into the pass's affected
        set, which is what clears an operator-less backlog after a SUCCESSFUL
        pass (``_sweep_dirty_roots``).

        #3139 (review P1): deliberately does NOT clear ``ep_dirty`` itself.
        This runs BEFORE ``_guard_dream_progress``, so on a starved pass it
        would erase the durable graph backlog and then raise — the failed pass
        erasing its own backlog is precisely what the guard's docstring
        promises cannot happen, and a fresh SDK (/v1/dream/health constructs
        one per request) would then report ``alarm_verdict: False, 'ok'`` on a
        silent no-op: the #3139 symptom, reintroduced. It would also bypass the
        sweep's #1163 epoch guard and leave ``ep_dirty_at`` stale.
        """
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        if claim_ids is None:
            rows = proj.g.query(
                "MATCH (n:Point) "
                f"WHERE {TRIVIAL_STAMP_PREDICATE} "
                "SET n.lastDreamedAt = $now, n.updatedAt = $now "
                "RETURN n.id",
                params={"now": now},
            ).result_set
        else:
            rows = proj.g.query(
                "MATCH (n:Point) WHERE n.id IN $ids "
                f"AND {TRIVIAL_STAMP_PREDICATE} "
                "SET n.lastDreamedAt = $now, n.updatedAt = $now "
                "RETURN n.id",
                params={"ids": list(claim_ids), "now": now},
            ).result_set
        stamped = {r[0] for r in rows}
        # #2884 D3: journal the stamp for exactly the rows the statement
        # updated (the RETURN already names them) — a trivial stamp is a
        # committed lastDreamedAt write. The caller gates this method on the
        # pass converging, so the journal mirrors the live write condition.
        emit = getattr(self._sdk, "_emit_event", None)
        if emit is not None:
            for cid in stamped:
                emit("ConfidenceChanged", id=cid, lastDreamedAt=now)
        return stamped

    # ── Whole-graph ────────────────────────────────────────────────

    def dream_all(self, max_hops: int = 2,
                  batch_size: int = 2000,
                  max_total_operators: int = 200_000,
                  stamp_dreamed_at: bool = True,
                  budget: int | None = None,
                  warm_start: bool = True) -> dict:
        """Full-graph EP stabilization from all non-operator Points.

        Memory + DoS guard (#85, security P1): batches the anchor set so the
        EP cache never loads the entire graph at once, AND caps the total
        operators processed across batches so a single request cannot trigger
        an unbounded whole-graph EP on the hosted deployment.

        Epic 903-C2 (#1240): the full pass stamps every reachable claim via
        the atomic UNWIND write-back AND trivially stamps operator-less
        claims via a dedicated graph-wide scan (the per-chunk dream() calls
        disable their own trivial-stamp so operator-less claims are reported
        separately, per DE2E-1: ``total_affected`` = reachable only;
        ``scanned_count`` = operator-less stamped). The scan is gated on
        ``stamp_dreamed_at`` AND ``converged_all`` — a full pass that failed
        to converge anywhere is a failed run and stamps nothing (W4
        retention: failed runs do not rank fresh).

        Returns {batches, total_affected, converged_all, scanned_count,
        budget_used, truncated}.

        ``budget`` (epic 903-C6, #1244): an explicit operator cap for the
        pass. ``budget=None`` (default) keeps the existing ``
        max_total_operators`` DoS guard (warn + truncate, never raise). An
        explicit budget makes the pass fail loudly instead of truncating —
        a full pass is contractually complete-in-one-pass (J3), so when the
        graph requires more operators than the budget, ``
        BudgetExceededError`` is raised at the first chunk that would
        exceed it (earlier chunks' writes stay committed — the raise site
        surfaces the budget exhaustion; hosted wiring in 903-C8 maps it to
        the 429 quota response). ``budget_used`` = operators selected
        across the pass's chunks (accumulated pre-truncation).

        ``truncated`` (#1338) — DEFINED behaviour at the top of the
        production range. ``max_total_operators`` (200_000) is below the
        recorded top of the production range (500k operators,
        ``06-diagnostics.md``), so a default-budget ``dream_all`` on such a
        graph CANNOT complete. The pass then:

        - stops at the first chunk that would push ``total_operators`` past
          the cap (earlier chunks' EP writes stay committed),
        - returns ``truncated=True``,
        - reports ``converged_all=False`` — a truncated pass is NOT a
          completed one, and reporting success here is the silent-partial
          bug this flag exists to remove: the caller's dirty-root sweep is
          gated on ``converged_all``, so a partial pass must not clear the
          backlog it did not cover,
        - SKIPS the graph-wide operator-less trivial-stamp scan (that scan
          is gated on a complete converged pass; running it on a partial
          pass would stamp freshness onto regions the pass never looked at,
          poisoning the staleness ranking the production scheduler reads),
        - logs at WARNING with the required count and the remedy.

        Full mode is therefore documented as NON-VIABLE above
        ``max_total_operators``: use ``mode="stale-first"`` (the recorded
        production strategy — bounded per pass, ``TORTOISE_DREAM_WINDOW_BUDGET``
        operators each) or raise ``max_total_operators`` explicitly for an
        intentional one-shot full pass. The cap is deliberately NOT raised by
        default: for a direct SDK / self-host call it is the ONLY bound on a
        whole-graph EP, and weakening it silently would trade a data-integrity
        bug for a DoS one.
        """
        from .exceptions import BudgetExceededError
        self._snapshot_ep_epoch()
        # #3139-review: this is the PASS-START epoch. Each chunk's dream()
        # re-snapshots (dream.py), so the caller's dirty-root sweep must use
        # THIS value, not the last chunk's — a concurrent write landing
        # mid-pass (E1 in (E0, E_last)) must survive the sweep (#1163).
        pass_ep_version = self._last_run_ep_version
        any_flush_skipped = False
        proj = self._sdk._get_proj()
        rows = proj.g.query(
            # #3139/#3154: index-independent non-operator predicate. A bare
            # `n.is_operator = false` is served by the boolean range index,
            # and GRAPH.COPY drops the `false` entries from that index — so
            # on a restored/imported graph the selector returns ZERO anchors
            # while 1000+ claims are dirty, and this pass reported
            # `converged_all: True` over an empty scan (the silent no-op).
            "MATCH (n:Point) "
            "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
            "RETURN n.id"
        ).result_set
        anchors = [r[0] for r in rows]
        if not anchors:
            self._last_belief_write_count = 0
            self._last_boundary_refusal_count = 0
            self._last_affected_claims = set()
            self._run_topic_consolidation_safely()
            return {"batches": 0, "total_affected": 0, "converged_all": True,
                    "scanned_count": 0, "budget_used": 0,
                    "truncated": False}

        total_affected: set[str] = set()
        total_belief_writes = 0
        converged_all = True
        batches = 0
        total_operators = 0
        # #1338: the truncation flag — see the docstring. A partial pass must
        # never be reported as a completed one.
        truncated = False
        cap = budget if budget is not None else max_total_operators
        for start in range(0, len(anchors), batch_size):
            chunk = anchors[start:start + batch_size]
            with self._lock:
                from .analyze import _bfs_select_operators
                # Epic 903-C6 (#1244): when an explicit budget is set, LIFT
                # the selector's default 200-op cap (op_cap=None) so the
                # true per-chunk need is collected and the budget check
                # below can fire — the default cap would otherwise truncate
                # each chunk at 200 before total_operators > budget ever
                # triggers (silent partial full pass, P1 review #1244). The
                # BFS is still bounded by max_hops=2. budget=None keeps the
                # selector cap as the safety bound.
                chunk_ops, _chunk_anchors = _bfs_select_operators(
                    proj, chunk, max_hops=max_hops, rel_filter="IMPL|NAND",
                    direction="both",
                    op_cap=None if budget is not None else 200,
                )
            total_operators += len(chunk_ops)
            if total_operators > cap:
                if budget is not None:
                    raise BudgetExceededError(
                        f"full-mode dream budget {budget} exceeded — "
                        f"pass requires {total_operators} operators; "
                        f"raise the budget or use mode=\"stale-first\" "
                        f"for bounded windowed passes",
                        budget=budget, required=total_operators,
                    )
                _log.warning(
                    "dream_all truncated at %d operators (cap %d) — "
                    "graph larger than budget; the pass is INCOMPLETE "
                    "(converged_all=False, no freshness stamped). Use "
                    "mode='stale-first' (bounded per pass, "
                    "TORTOISE_DREAM_WINDOW_BUDGET) or raise "
                    "max_total_operators for an intentional full pass "
                    "(#1338).",
                    total_operators, max_total_operators,
                )
                truncated = True
                break
            result = self.dream(chunk, max_hops=max_hops,
                                stamp_dreamed_at=stamp_dreamed_at,
                                trivial_stamp=False,  # dedicated scan below
                                warm_start=warm_start)
            batches += 1
            total_affected.update(result.get("affected_claims", []))
            total_belief_writes += getattr(
                self, "_last_belief_write_count", 0) or 0
            any_flush_skipped = (
                any_flush_skipped or self._last_flush_skipped)
            converged_all = converged_all and result.get("converged", False)
        # #3139: surface the pass-total belief-state writes (the per-chunk
        # value is overwritten by each chunk's dream() call) and the
        # reachable-affected set for the caller's dirty-root sweep.
        self._last_belief_write_count = total_belief_writes
        self._last_affected_claims = set(total_affected)
        # #1338: a truncated pass is not a completed pass. Downstream, the
        # SDK's dirty-root sweep is gated on converged_all, so flipping it
        # here is what stops a partial pass from clearing a backlog it never
        # covered (W4 retention semantics).
        if truncated:
            converged_all = False
        # Restore the pass-start epoch + the ANY-chunk stale-run flag so the
        # caller's sweep is guarded against the whole pass, not just the last
        # chunk (#3139 review; #1163).
        self._last_run_ep_version = pass_ep_version
        self._last_flush_skipped = any_flush_skipped
        # Epic 903-C2 (#1240): dedicated graph-wide trivial-scan for
        # operator-less claims (independent of the EP flush; kept out of
        # total_affected per DE2E-1). Gated on BOTH stamp_dreamed_at AND
        # converged_all — a full pass where any chunk failed to converge is a
        # failed run and must not rank anything fresh (W4/DE2E-7 retention
        # semantics). The scan runs under the Dreamer lock like every other
        # dream-cycle write.
        scanned_count = 0
        if stamp_dreamed_at and converged_all:
            with self._lock:
                # #3139 (review P2): KEEP the stamped ids, not just their
                # count. They were scanned independently of `total_affected`
                # (per DE2E-1), so without this union the caller's sweep never
                # saw them and an operator-less claim stayed in the in-memory
                # dirty set forever — `stale_backlog` never reached zero after
                # a fully successful pass, even though `ep_dirty` was cleared
                # in the graph.
                _trivially_stamped = self._trivial_stamp(proj)
                scanned_count = len(_trivially_stamped)
                self._last_affected_claims = (
                    set(getattr(self, "_last_affected_claims", set()) or set())
                    | _trivially_stamped
                )
        if converged_all and not truncated:
            self._run_topic_consolidation_safely()
        return {
            "batches": batches,
            "total_affected": len(total_affected),
            "converged_all": converged_all,
            "scanned_count": scanned_count,
            "budget_used": total_operators,
            "truncated": truncated,
        }

    # ── Non-EP Topic Concept Consolidation (#15782) ────────────────

    def _run_topic_consolidation_safely(self) -> dict | None:
        """Best-effort topic consolidation run from ``dream_all`` without altering EP return shape."""
        try:
            res = self.consolidate_topics()
        except Exception as exc:
            # Non-EP topic pass must never fail EP stabilization.
            _log.warning("dream_all consolidate_topics failed; continuing", exc_info=True)
            self._last_topic_consolidation = {"error": str(exc), "candidates": 0, "merged": 0}
            return None
        self._last_topic_consolidation = res
        return res

    def consolidate_topics(
        self,
        *,
        scheme_slug: str = "core:topics",
        vectors: dict[str, list[float]] | None = None,
        allow_llm: bool = False,
        auto_merge_threshold: float = 0.94,
        near_dup_threshold: float = 0.89,
        broader_floor: float = 0.72,
        overlap_threshold: float = 0.5,
    ) -> dict:
        """Non-EP background consolidation pass for runtime Topic Concepts (#15782).

        - Strictly confidence-neutral (never touches EP confidences or messages).
        - High-confidence runtime duplicate pairs (``sim >= 0.94``, or ``sim >= 0.89``
          with tagged-entity overlap ``>= 0.5`` or fail-open LLM arbiter ``ALIAS``)
          auto-merge in ``open`` mode via ``ConceptSuperseded(merged_into=...)``
          and are emitted as proposals in ``governed`` mode.
        - ``core`` / ``pack`` Concepts are never auto-merged or mutated.
        - Suggests ``BROADER`` parents for unparented runtime Concepts in
          ``0.72 <= sim < 0.89`` with DAG cycle checks.
        """
        from .concept_cache import (
            DEFAULT_TOPIC_SCHEME_ID,
            PACK_OR_ADMIN_ORIGINS,
            ConceptCache,
            _ro_query,
        )
        from .concept_resolver import ConceptResolver, _cosine_similarity
        from .projection import _live_write_scope
        from .sdk import (
            _published_cache_fold_denial,
            _raise_cache_fold_quota_exceeded,
        )

        pg_scope = getattr(self._sdk, "_pg_record_scope", lambda: None)()
        proj = None
        persisted_vecs: dict[str, list[float]] = {}
        usage_count: dict[str, int] = {}
        entity_sets: dict[str, set[str]] = {}
        if pg_scope is not None:
            org_id, graph_id = pg_scope
            # Read the truth store (Postgres) on a tenant-scoped cursor BEFORE
            # acquiring self._lock; never consult FalkorDB for consolidation inputs.
            with self._sdk._scoped_pg_record(org_id) as (_conn, cur):
                cache = _load_topic_cache_from_record(
                    cur, org_id=org_id, graph_id=graph_id,
                ).for_resolution()
                scheme = cache.get_scheme_by_slug(scheme_slug) or cache.get_scheme(
                    DEFAULT_TOPIC_SCHEME_ID
                )
                if scheme is None:
                    return {
                        "scheme_id": None,
                        "governance_mode": None,
                        "scanned": 0,
                        "merged": [],
                        "merge_proposals": [],
                        "broader_suggestions": [],
                    }
                live_concepts = [
                    rec for rec in cache._concepts.values()
                    if rec.scheme_id == scheme.id and rec.status == "live"
                ]
                if not live_concepts or scheme.governance_mode == "locked":
                    return {
                        "scheme_id": scheme.id,
                        "governance_mode": scheme.governance_mode,
                        "scanned": len(live_concepts),
                        "merged": [],
                        "merge_proposals": [],
                        "broader_suggestions": [],
                    }
                # Usage counts and entity-overlap sets from public.relation('TAGGED').
                cur.execute(
                    "SELECT c.id, r.src_label, r.src_key "
                    "FROM public.concept c "
                    "LEFT JOIN public.relation r "
                    "  ON r.org_id = c.org_id AND r.graph_id = c.graph_id "
                    " AND r.rel_type = 'TAGGED' AND r.tgt_label = 'Concept' "
                    " AND r.tgt_key = c.node_key "
                    "WHERE c.org_id = %s AND c.graph_id = %s "
                    "  AND c.scheme_id = %s AND c.status = 'live'",
                    (org_id, graph_id, scheme.id),
                )
                for row in cur.fetchall() or []:
                    cid, src_label, src_key = _pg_row_cols(
                        row, ("id", "src_label", "src_key")
                    )
                    if not isinstance(cid, str) or not cid:
                        continue
                    bucket = entity_sets.setdefault(cid, set())
                    if src_label is not None and src_key is not None:
                        bucket.add(f"{src_label}:{src_key}")
                for cid, bucket in entity_sets.items():
                    usage_count[cid] = len(bucket)
                # Persisted vectors live only in Postgres (FalkorDB stores zero Concept embeddings).
                cur.execute(
                    "SELECT id, embedding FROM public.concept "
                    "WHERE org_id = %s AND graph_id = %s "
                    "  AND scheme_id = %s AND status = 'live' "
                    "  AND embedding IS NOT NULL",
                    (org_id, graph_id, scheme.id),
                )
                for row in cur.fetchall() or []:
                    cid, raw_embedding = _pg_row_cols(row, ("id", "embedding"))
                    if not isinstance(cid, str) or not cid:
                        continue
                    decoded = _decode_record_embedding(raw_embedding)
                    if decoded:
                        persisted_vecs[cid] = decoded
        else:
            proj = self._sdk._get_proj()
            # Stage merges on a private copy so an in-place `merge_concept` cannot
            # poison `proj._topic_snapshot` if the subsequent graph fold fails.
            cache = ConceptCache.snapshot_for_projection(proj).for_resolution()
            scheme = cache.get_scheme_by_slug(scheme_slug) or cache.get_scheme(
                DEFAULT_TOPIC_SCHEME_ID
            )
            if scheme is None:
                return {
                    "scheme_id": None,
                    "governance_mode": None,
                    "scanned": 0,
                    "merged": [],
                    "merge_proposals": [],
                    "broader_suggestions": [],
                }

            live_concepts = [
                rec for rec in cache._concepts.values()
                if rec.scheme_id == scheme.id and rec.status == "live"
            ]
            if not live_concepts or scheme.governance_mode == "locked":
                return {
                    "scheme_id": scheme.id,
                    "governance_mode": scheme.governance_mode,
                    "scanned": len(live_concepts),
                    "merged": [],
                    "merge_proposals": [],
                    "broader_suggestions": [],
                }

            # Read tagged entity usage counts and entity ID sets for overlap scoring.
            rows = _ro_query(proj.g)(
                "MATCH (c:Concept {schemeId:$sid}) "
                "WHERE coalesce(c.status, 'live') = 'live' "
                "OPTIONAL MATCH (e)-[:TAGGED]->(c) "
                "RETURN c.id, count(e), collect(coalesce(e.id, e.eventId, e.url))",
                params={"sid": scheme.id},
            ).result_set
            for cid, cnt, eids in rows:
                usage_count[cid] = int(cnt or 0)
                entity_sets[cid] = {str(x) for x in (eids or ()) if x}

        sdk_vecs = getattr(self._sdk, "_concept_vectors", None)
        if sdk_vecs is None and hasattr(self._sdk, "__dict__"):
            sdk_vecs = {}
            self._sdk._concept_vectors = sdk_vecs
        if pg_scope is not None:
            # Persisted public.concept.embedding is the base; explicit vectors
            # override it; in-memory/embedder cache only fills still-missing live Concepts.
            vec_map: dict[str, list[float]] = dict(persisted_vecs)
            if vectors:
                for cid, vec in vectors.items():
                    if vec:
                        vec_map[cid] = [float(x) for x in vec]
            for rec in live_concepts:
                if rec.id not in vec_map and isinstance(sdk_vecs, dict):
                    cached_vec = sdk_vecs.get(rec.id)
                    if cached_vec:
                        vec_map[rec.id] = [float(x) for x in cached_vec]
        else:
            vec_map = dict(sdk_vecs or {})
            if vectors:
                for cid, vec in vectors.items():
                    if vec:
                        vec_map[cid] = [float(x) for x in vec]

        # Fill missing vectors fail-open via local embedder if available,
        # persisting them on sdk._concept_vectors so subsequent writes reuse them.
        resolver = ConceptResolver(cache, in_memory_vectors=vec_map)
        for rec in live_concepts:
            if rec.id not in vec_map:
                vec = resolver._embed(rec.pref_label)
                if vec is not None:
                    vec_map[rec.id] = vec
                    if isinstance(sdk_vecs, dict):
                        sdk_vecs[rec.id] = vec

        ordered = sorted(
            live_concepts,
            key=lambda r: (-usage_count.get(r.id, 0), r.id),
        )
        superseded_in_pass: set[str] = set()
        merged: list[dict] = []
        merge_proposals: list[dict] = []
        broader_suggestions: list[dict] = []

        emit = getattr(self._sdk, "_emit_event", None)
        pass_denial = None

        with self._lock:
            for i, c_a in enumerate(ordered):
                if c_a.id in superseded_in_pass:
                    continue
                vec_a = vec_map.get(c_a.id)
                if vec_a is None:
                    continue
                for c_b in ordered[i + 1:]:
                    if c_a.id in superseded_in_pass or c_b.id in superseded_in_pass:
                        continue
                    vec_b = vec_map.get(c_b.id)
                    if vec_b is None:
                        continue
                    sim = _cosine_similarity(vec_a, vec_b)
                    if sim < near_dup_threshold:
                        continue

                    set_a = entity_sets.get(c_a.id, set())
                    set_b = entity_sets.get(c_b.id, set())
                    union = set_a | set_b
                    overlap = (len(set_a & set_b) / len(union)) if union else 0.0

                    is_dup = sim >= auto_merge_threshold
                    if not is_dup and sim >= near_dup_threshold:
                        if overlap >= overlap_threshold:
                            is_dup = True
                        elif allow_llm:
                            verdict, target_id = resolver._arbiter_decide(
                                proposed_label=c_b.pref_label,
                                context=None,
                                candidates=[(c_a.id, sim)],
                            )
                            is_dup = verdict == "ALIAS" and target_id == c_a.id
                    if not is_dup:
                        continue

                    # Never auto-merge or mutate core/pack Concepts.
                    if (
                        c_a.origin in PACK_OR_ADMIN_ORIGINS
                        or c_b.origin in PACK_OR_ADMIN_ORIGINS
                    ):
                        if c_a.origin in PACK_OR_ADMIN_ORIGINS and c_b.origin in PACK_OR_ADMIN_ORIGINS:
                            continue
                        survivor, victim = (
                            (c_a, c_b)
                            if c_a.origin in PACK_OR_ADMIN_ORIGINS
                            else (c_b, c_a)
                        )
                        merge_proposals.append({
                            "source_id": victim.id,
                            "target_id": survivor.id,
                            "similarity": sim,
                            "overlap": overlap,
                            "reason": "core_or_pack_immutable",
                        })
                        continue

                    # Both runtime: higher-usage Concept survives (tie-break by order/id).
                    if usage_count.get(c_b.id, 0) > usage_count.get(c_a.id, 0):
                        survivor, victim = c_b, c_a
                    else:
                        survivor, victim = c_a, c_b

                    if scheme.governance_mode == "governed":
                        merge_proposals.append({
                            "source_id": victim.id,
                            "target_id": survivor.id,
                            "similarity": sim,
                            "overlap": overlap,
                            "reason": "governed_mode",
                        })
                        continue

                    absorbed_alts = list(
                        cache.preview_merge_alt_labels(victim.id, survivor.id)
                    )
                    emitted: bool | None = None
                    if emit is not None:
                        emitted = emit(
                            "ConceptSuperseded",
                            id=victim.id,
                            superseded_by=survivor.id,
                            merged_into=survivor.id,
                            absorbed_alt_labels=absorbed_alts,
                        )
                    # Read the cache-fold denial only when a merge is actually attempted
                    # (a zero-merge pass must not swallow a caller's one-shot verdict),
                    # then keep it sticky for the rest of this multi-merge pass.
                    denial = pass_denial or _published_cache_fold_denial()
                    if denial is not None:
                        pass_denial = denial
                    if denial is not None and emitted is not True:
                        # #13829/#16385 fail-closed: without a committed truth
                        # record the cache is the only durable home; skipping it
                        # would drop the merge while reporting success.
                        _raise_cache_fold_quota_exceeded(denial)
                    if emitted is False:
                        _log.warning(
                            "consolidate_topics: ConceptSuperseded append failed for %s -> %s; "
                            "skipping cache merge and graph fold",
                            victim.id,
                            survivor.id,
                        )
                        continue

                    cache.merge_concept(victim.id, survivor.id)
                    superseded_in_pass.add(victim.id)
                    if isinstance(sdk_vecs, dict):
                        sdk_vecs.pop(victim.id, None)
                    entity_sets[survivor.id] = (
                        entity_sets.get(survivor.id, set()) | entity_sets.get(victim.id, set())
                    )
                    usage_count[survivor.id] = len(entity_sets[survivor.id])

                    ev = {
                        "type": "ConceptSuperseded",
                        "id": victim.id,
                        "superseded_by": survivor.id,
                        "merged_into": survivor.id,
                        "absorbed_alt_labels": absorbed_alts,
                    }
                    if denial is not None:
                        # #13829: the truth store holds the merge; the derived
                        # cache declined the fold. Mark the journal so replay
                        # heals it, and mutate zero FalkorDB state.
                        mark_skipped = getattr(
                            self._sdk, "_mark_cache_skipped_write", None
                        )
                        if callable(mark_skipped):
                            mark_skipped()
                        _log.warning(
                            "consolidate_topics: the DERIVED cache DECLINED %s (#13829) — %s. "
                            "ConceptSuperseded %s -> %s is held by the record; "
                            "skipping FalkorDB graph fold",
                            victim.id,
                            getattr(denial, "detail", denial),
                            victim.id,
                            survivor.id,
                        )
                    else:
                        if proj is None:
                            proj = self._sdk._get_proj()
                        with _live_write_scope("dream_consolidate_topics"):
                            proj._fold_concept_superseded(ev, repoint_edges=True)
                    merged.append({
                        "source_id": victim.id,
                        "target_id": survivor.id,
                        "similarity": sim,
                        "overlap": overlap,
                    })

            # Suggest BROADER parents for unparented runtime Concepts in 0.72..0.89.
            surviving = [r for r in ordered if r.id not in superseded_in_pass]
            for child in surviving:
                if child.origin != "runtime" or cache.broader_parents(child.id):
                    continue
                vec_c = vec_map.get(child.id)
                if vec_c is None:
                    continue
                best_parent = None
                best_sim = -1.0
                for cand in surviving:
                    if cand.id == child.id:
                        continue
                    vec_p = vec_map.get(cand.id)
                    if vec_p is None:
                        continue
                    sim = _cosine_similarity(vec_c, vec_p)
                    if not (broader_floor <= sim < near_dup_threshold):
                        continue
                    # Prefer higher-usage or core/pack parents; enforce DAG acyclicity.
                    cand_is_anchor = cand.origin in PACK_OR_ADMIN_ORIGINS
                    if not cand_is_anchor and usage_count.get(cand.id, 0) < usage_count.get(child.id, 0):
                        continue
                    if cache.would_create_broader_cycle(child.id, cand.id):
                        continue
                    if sim > best_sim:
                        best_sim = sim
                        best_parent = cand
                if best_parent is not None:
                    broader_suggestions.append({
                        "child_id": child.id,
                        "parent_id": best_parent.id,
                        "similarity": best_sim,
                    })

        return {
            "scheme_id": scheme.id,
            "governance_mode": scheme.governance_mode,
            "scanned": len(live_concepts),
            "merged": merged,
            "merge_proposals": merge_proposals,
            "broader_suggestions": broader_suggestions,
        }
