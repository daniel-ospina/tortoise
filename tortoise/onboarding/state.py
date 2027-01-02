"""Canonical onboarding FLOW-state module (#2001, W5).

ONE shared source of truth for the onboarding state machine: the canonical
step list, the card subset, the per-key-type semantics table, the fork-aware
completion gate, and the graph read/write primitives (OnboardingState node +
per-step OnboardingStep nodes + COMPLETED_STEP edges, all keyed by org_id).

Pins (scope doc §4, plan T1): per-step FWW edges; fork `changeable-while-open`
(#14907 stage 6 **OVERRIDES** the original set-once rule), compact set-once;
last_decide_attempt LWW; status/version server-owned + monotonic;
member_progress JSON-string map-merge (FalkorDB maps-not-storable, #498);
FLOW keys never enter jsonb (the router strips them — see hosted_api).

The module is graph-agnostic: every writer/reader takes a ``graph`` handle
with a ``.query(cypher, **params)`` surface (FalkorProjection) returning a
result with ``.result_set`` and ``.stats``. Importable without hosted_api
(no circular import).

§17.1 (#9121/#9157): every imperative write THIS MODULE ISSUES goes through
`_run`, which declares the statement with `_onboarding_write_scope` before
dispatch — and that now INCLUDES the eager-init statement (`run_eager_init`,
#9157). `eager_init_query` only BUILDS text; its five callers used to issue the
result on `proj.db.select_graph(<g>)` (escape (3)) and so escaped both, which is
fixed: they now hand it to `run_eager_init` on a
`projection.guarded_write_handle` bound to the ORG graph. Escape (3) itself is
not closed — this class simply no longer rides it (last bullet of the block
below). The declaration is the module's ONLY dependency on
`tortoise.projection`, and it is imported LAZILY (see the block above
`ONBOARDING_WRITE_LANE`) so this module stays a light leaf and the dependency
direction stays one-way — projection already imports this module, at function
level.
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import re
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

_logger = logging.getLogger(__name__)

# ── canonical vocabulary ─────────────────────────────────────

# Display order = definition order (the Setup-guide card renders in this
# order; the completion gate is order-independent). "connection-written" is
# canonical but NOT a card row (CARD_STEPS is the counted, completion-
# relevant subset — like capture-disclosed).
STEP_IDS: tuple[str, ...] = (
    "team-named",            # satisfied at org-create (name REQUIRED)
    # #3451: the MCP-config WRITE — the one step no server can verify. A
    # self-installing harness writes the config onto the user's disk and then
    # hands off to a restart (§3); the server cannot observe that file. This
    # id records the CLIENT's act (an agent-credential checkpoint), never a
    # server observation, and is in NO completion gate — completion is
    # unchanged (#3913). It exists so "config written, restart pending" is
    # distinguishable from "the write never happened": see
    # ``restart_pending`` (the condition is DERIVED from this edge, never a
    # second stored field).
    "connection-written",
    "harness-connected",     # W2: agent harness connected
    "anchors-seeded",        # Identity setup only, never evidence of use
    "first-use-observed",    # Server only, never an agent checkpoint
    "first-points-filed",    # Historically also set by the identity seed
    "decide-completed",      # W3 decide (real decide protocol)
    "capture-disclosed",     # W6: memory-capture disclosure
    "catalog-presented",     # W8: catalog card presented
)
ONBOARDING_STEPS: frozenset[str] = frozenset(STEP_IDS)

# Setup displays one automatic milestone. Older steps remain readable for
# repair, attribution and compatibility with existing agents.
CARD_STEPS: tuple[str, ...] = ("first-use-observed",)

STATUS_ACTIVE = "active"
STATUS_COMPLETE = "complete"
STATUS_VALUES = {STATUS_ACTIVE, STATUS_COMPLETE}

FORK_SELF = "self"
FORK_BUILD = "build"
FORK_VALUES = {FORK_SELF, FORK_BUILD}

# per-key semantics enum
FWW = "first-write-wins"      # step edges: idempotent keyed MERGE {org_id, step_id}
SET_ONCE = "set-once"         # compact: first write wins, changed → 409
#: ``fork`` — #14907 stage 6. The first write still wins as the DEFAULT, but a
#: DIFFERENT value is accepted while the Organization's onboarding is still open
#: (``status = active``) **and it did not INHERIT its fork** (a ``compact`` org
#: is never asked the card — #2005 ind.4 — so its inherited answer stays
#: set-once), and refused (409 ``fork_already_set``) once it is complete.
#: ⛔ STATE BOTH CONDITIONS. "Open ⇒ changeable" is FALSE: a compact org with
#: ``status = active`` is refused, exactly as ``write_fork_unsure_at`` refuses a
#: deferral for it. `write_fork`'s CASE and its ``SET`` arm spell the same two
#: predicates, so the outcome and the write cannot disagree.
#: It is a distinct value, not ``SET_ONCE``, deliberately: this module
#: is the single place the key semantics are declared, so a reader must be able
#: to see that the fork is NOT permanent.
#: ⛔ **OVERRIDES:** the fork's server-side set-once rule
#: (``PER_KEY_SEMANTICS['fork']``
#: = SET_ONCE, first write wins, changed → 409) — a permanent answer is too
#: costly for a question that changes one checklist item (``_LEGACY_GATE_SELF`` vs
#: ``_GATE_BUILD`` differ by the single ``decide-completed`` step). Owner
#: decision 2026-11-30, recorded on #14907.
CHANGEABLE_WHILE_OPEN = "changeable-while-open"
LWW = "last-write-wins"       # last_decide_attempt; fork_unsure_at (re-stamp on re-ask)
SERVER_OWNED = "server-owned" # status / version: never client-writable, monotonic
MAP_MERGE = "map-merge"       # member_progress: user-scoped JSON-string merge

# FLOW keys — the graph-owned set. jsonb NEVER holds these (router strips
# them before the allowlist filter; the registration-split negatives pin it).
# fork_unsure_at (#2407, Data Model 1): the "not sure yet — decide later"
# fork-card record. Server-stamped ISO timestamp; the fork VALUE is
# NOT consumed (fork stays NULL so the card keeps rendering as answerable).
FLOW_KEYS: frozenset[str] = frozenset({
    "fork", "status", "version", "completed_steps",
    "member_progress", "last_decide_attempt", "compact",
    "fork_unsure_at",
})

PER_KEY_SEMANTICS: dict[str, str] = {step: FWW for step in STEP_IDS}
PER_KEY_SEMANTICS.update({
    "fork": CHANGEABLE_WHILE_OPEN,
    "compact": SET_ONCE,
    "last_decide_attempt": LWW,
    "fork_unsure_at": LWW,
    "status": SERVER_OWNED,
    "version": SERVER_OWNED,
    "member_progress": MAP_MERGE,
})

# gate definitions (epic plan §2 WF-4, scope pin 12) — compact-first
# #3913 (owner ruling 2026-09-20): the build fork completes on the two acts
# the server OBSERVES — a harness reached the server (harness-connected) and
# a first point was filed (first-points-filed). `catalog-presented` is no
# longer required (the id stays accepted on the checkpoint allowlist so
# existing orgs' completed_steps remain valid — no data migration).
_LEGACY_GATE_SELF: frozenset[str] = frozenset({
    "team-named", "harness-connected", "first-points-filed", "decide-completed",
})
_GATE_BUILD: frozenset[str] = frozenset({
    "harness-connected", "first-points-filed",
})
_GATE_COMPACT: frozenset[str] = frozenset({
    "harness-connected", "first-points-filed",
})
_GATES: dict[str, frozenset[str]] = {
    FORK_SELF: _LEGACY_GATE_SELF,
    FORK_BUILD: _GATE_BUILD,
}

# Steps that are NOT evidence of agent onboarding work, and therefore do NOT
# terminate the grandfathered-window guard (``resolve_wire_completion``,
# ``recompute_completion``, ``_legacy_grandfathered``):
#
# - ``team-named`` is auto-satisfied at org-create (name REQUIRED) — never an
#   agent act.
# - ``connection-written`` (#3451) records a CLIENT-side config WRITE that the
#   server cannot observe. #3913 rests completion on the acts the server
#   OBSERVES, so a trace of a local file write must not close a completion the
#   wire still grants — it says nothing about whether a harness ever connected.
#   Without this exclusion, the §3 checkpoint alone would flip a legitimately
#   grandfathered org to incomplete before the restart was even attempted.
#
# The window closes on the first SERVER-OBSERVED agent step.
_NON_AGENT_STEPS: frozenset[str] = frozenset(
    {"team-named", "connection-written", "anchors-seeded"})

# edge labels / node labels
ONBOARDING_NODE_LABEL = "OnboardingState"
ONBOARDING_STEP_LABEL = "OnboardingStep"
COMPLETED_STEP_EDGE = "COMPLETED_STEP"
ONBOARDS_EDGE = "onboards"  # OnboardingState → Organization Subject (W3 seed writes)

#: The #3912 write-ahead repair stamp `remove_decide_completed_edge` sets on the
#: OnboardingState node — declared ONCE so the writer and every reader name the
#: same property. ``count_stamped_repairs`` is the DR reader (#8660).
DECIDE_COMPLETED_REMOVED_AT = "decide_completed_removed_at"

# default node shape (byte-identical across eager init + create-on-write)
_NODE_DEFAULTS: dict[str, Any] = {
    "status": STATUS_ACTIVE,
    "version": 1,
    "member_progress": "{}",          # JSON string — FalkorDB maps-not-storable
    "last_decide_attempt": None,      # absent until first attempt
    "compact": False,
}

# ── pure helpers ─────────────────────────────────────────────

def validate_step_id(step_id: str) -> bool:
    """True iff step_id is a canonical onboarding step."""
    return isinstance(step_id, str) and step_id in ONBOARDING_STEPS


def restart_pending(completed_steps: Iterable[str]) -> bool:
    """#3451: the config was WRITTEN and the harness is not yet verified.

    DERIVED from the recorded step set — deliberately NOT a second stored
    field (no ``restart_pending`` FLOW key, no jsonb key): the projection the
    resuming agent already reads carries the condition. Both directions are
    load-bearing:

    - ``["team-named"]`` — the write never happened → False. An abandoned
      install is NEVER reported as waiting for a restart.
    - ``["team-named", "connection-written"]`` → True. The config is in
      place; only the restart verification is outstanding, so §1 hands the
      user a relaunch instead of re-walking §2–§3.
    - ``"harness-connected"`` present → False. Verified; nothing is pending.

    The parameter is a KNOWN step collection. A caller that does not know the
    set (a graph-down read serves the literal ``'unavailable'``) must not call
    this and report its ``False`` as fact — the projection serves
    ``'unavailable'`` there instead.
    """
    if not isinstance(completed_steps, (list, tuple, set, frozenset)):
        # A graph-down 'unavailable' marker is not a step set — fail to
        # "not pending" only for a real collection, never by string scan.
        return False
    done = set(completed_steps)
    return "connection-written" in done and "harness-connected" not in done


def completion_gate_satisfied(completed_steps: Iterable[str],
                              fork: str | None,
                              compact: bool,
                              *, fork_unsure_at: bool = False) -> bool:
    """Fork-aware completion gate (epic §2 WF-4, scope pin 12).

    For historical evidence without a verified use, a compact org needs only the reduced checklist regardless
    of fork. fork=None/unknown → 'self' (read-time default — the J6 rule:
    fork is only persisted on explicit opt-in) UNLESS the org recorded the
    #2407 unsure fork-card answer (fork_unsure_at): then the gate is NOT
    evaluable on the read-time self default — onboarding must not auto-close
    an org as 'self' while the fork question is still open (it can be
    answered later; until then the org stays active).
    """
    done = set(completed_steps)
    # #17705: a verified use stands on its own, even before a preference
    # is chosen. Never infer it from legacy first-points-filed (also set by
    # the identity seed) or a disclosure. Keep the historical gates below
    # for recompute and the stamped false-decision repair.
    if "first-use-observed" in done:
        return True
    # A modern identity seed is distinguishable from the old combined
    # checkpoint. Replaying the old checklist cannot activate that workspace.
    if "anchors-seeded" in done:
        return False
    if compact:
        required = _GATE_COMPACT
    elif fork in FORK_VALUES:
        required = _GATES[fork]
    elif fork_unsure_at:
        return False
    else:
        required = _LEGACY_GATE_SELF  # J6 read-time default
    return required <= done


def flow_defaults() -> dict[str, Any]:
    """FLOW read defaults for node-absent orgs (grandfathered pre-backfill)
    — served read-only, NEVER written by the read path (pin 4)."""
    return {
        "fork": None,
        "status": STATUS_ACTIVE,
        "version": 1,
        "completed_steps": [],
        "member_progress": {},
        "last_decide_attempt": None,
        "compact": False,
        "fork_unsure_at": None,
    }


def flow_unavailable() -> dict[str, Any]:
    """FLOW markers for graph-down reads (200, never fabricated defaults)."""
    return {k: "unavailable" for k in flow_defaults()}


def parse_member_progress(raw: Any) -> dict[str, list[str]]:
    """Decode the member_progress JSON-string property (FalkorDB
    maps-not-storable, #498)."""
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def resolve_wire_completion(node_status: str | None,
                            raw_complete: bool,
                            completed_steps: Iterable[str]) -> bool:
    """NODE-AWARE wire completion (scope pins 4/13 + cycle-2 P1-1 fix):

    1. node.status == 'complete' → True (server-owned, gate-written).
    2. Grandfathered-window guard: node present but NOT complete, ZERO
       AGENT step edges (``_NON_AGENT_STEPS`` — the org-named edge is
       auto-satisfied at init and ``connection-written`` is a client-only
       trace. Identity anchors also do not count), and jsonb onboarding_complete=true → True —
       kills the poisoned-false window for orgs completing via the legacy
       wizard during the T2→T7 carve-out. One-directional and self-terminating:
       the FIRST server-observed agent step edge flips control to the node.
    3. Otherwise → False (a node-present org without gate-complete status
       is never re-onboarded via the flag; accept-and-drop makes the jsonb
       writer inert post-W1)."""
    if node_status == STATUS_COMPLETE:
        return True
    agent_steps = [s for s in completed_steps if s not in _NON_AGENT_STEPS]
    return bool(raw_complete and not agent_steps)


# ── graph Cypher fragments ───────────────────────────────────

def onboarding_node_init_fragment(*, fork: str | None = None,
                                  compact: bool = False,
                                  org_named_edge: bool = True) -> str:
    """Eager-init Cypher suffix — byte-identical for every TeamMeta lane
    (register_user ×2, create_org, sdk._org_create, provision_tenant),
    the write-time create-on-write seam, and the backfill.

    The same string is APPENDED to the lane's existing TeamMeta statement
    (multi-statement query) so node + TeamMeta land in ONE Cypher round trip
    (graph-side atomicity, scope pin 10).
    """
    sets = [
        "n.status = $os_status",
        "n.version = 1",
        "n.member_progress = $os_member_progress",
        "n.compact = $os_compact",
    ]
    if fork is not None:
        sets.append("n.fork = $os_fork")
    lines = [
        "MERGE (n:OnboardingState {org_id: $org_id}) "
        "ON CREATE SET " + ", ".join(sets),
    ]
    if org_named_edge:
        lines.append(
            "MERGE (s_tn:OnboardingStep {org_id: $org_id, step_id: 'team-named'})"
        )
        lines.append("MERGE (n)-[:COMPLETED_STEP]->(s_tn)")
    return "\n".join(lines)


def resolve_init_fork_compact(prior_active: bool,
                              earliest_prior_fork: str | None) -> tuple[str | None, bool]:
    """Eager-init discriminator (scope pin 11): compact = the creator has
    prior memberships; fork = the earliest prior org's fork, 'self' fallback
    (never re-asks the fork card); None when the creator has NO prior orgs
    (first org → the fork card is asked once, and the answer is changeable
    while setup is open — `CHANGEABLE_WHILE_OPEN`, #14907 stage 6)."""
    if not prior_active:
        return None, False
    return (earliest_prior_fork if earliest_prior_fork in FORK_VALUES else FORK_SELF), True


def read_prior_org_fork(graph: Any, prior_org_id: str) -> str | None:
    """Read a prior org's OnboardingState.fork for inheritance. None on
    absence or graph failure — callers fall back to 'self' (never re-asks)."""
    try:
        node = read_onboarding_node(graph, prior_org_id)
    except Exception:
        return None
    if not node:
        return None
    fork = node.get("fork")
    return fork if fork in FORK_VALUES else None


def eager_init_query(org_meta_cypher: str, org_meta_params: dict[str, Any], *,
                     org_id: str, fork: str | None = None,
                     compact: bool = False) -> tuple[str, dict[str, Any]]:
    """Append the OnboardingState init to a TeamMeta CREATE so both land in
    ONE Cypher query (graph-side atomicity, scope pin 10). Returns the
    combined query + merged params for the lane's ``graph.query`` call."""
    fragment = onboarding_node_init_fragment(fork=fork, compact=compact)
    params: dict[str, Any] = dict(org_meta_params)
    params["org_id"] = org_id
    params.update(_node_init_params(fork=fork, compact=compact))
    return f"{org_meta_cypher}\n{fragment}", params


def _node_init_params(*, fork: str | None = None, compact: bool = False,
                      status: str = STATUS_ACTIVE) -> dict[str, Any]:
    params: dict[str, Any] = {
        "os_status": status,
        "os_member_progress": _NODE_DEFAULTS["member_progress"],
        "os_compact": bool(compact),
    }
    if fork is not None:
        params["os_fork"] = fork
    return params


# ── per-org write serialization (embedded MERGE re-fire caveat,
#    sdk.py:830-872: concurrent same-key MERGEs re-fire ON CREATE and both
#    report created:1 — the per-org lock keeps the W11 created-signal honest
#    in the embedded lane; the docker lane's bolt:// stats are honest
#    natively) ────────────────────────────────────────────────

_locks_guard = threading.Lock()
_org_locks: dict[str, threading.Lock] = {}


def _org_lock(org_id: str) -> threading.Lock:
    with _locks_guard:
        lock = _org_locks.get(org_id)
        if lock is None:
            lock = _org_locks[org_id] = threading.Lock()
        return lock


# ── §17.1 write-lane declaration (#9121) ────────────────────
#
# §17.1 (`docs/architecture/STORAGE-ARCHITECTURE.md`, from the §2.0 owner
# ruling of 2026-10-08 — the record is the truth store, FalkorDB is the
# derived cache) requires every writer of the cache to be a PROJECTION of a
# journal record, or to DECLARE why it is not one. This module's writers are
# org-level FLOW METADATA, not a projection of a document/point event, so they
# declare that here instead of reaching around the guard. Shape (b) — journal
# them — was the alternative; the argument for (a) DECLARED, in order of
# weight, and each leg checkable against the code:
#
#  1. RECOVERY IS ALREADY CAPTURE-RESTORE, NOT REPLAY. The replay engines that
#     can rebuild this graph snapshot `:OnboardingState` / `:OnboardingStep` /
#     the `COMPLETED_STEP` edges BEFORE the wipe and re-create them after it
#     (`rebuild` at `_capture_onboarding_snapshot` and `recover_from_log`),
#     exactly because these writers are raw Cypher with "no journal record ...
#     a replay cannot re-create any of it" (the #4641 block in
#     `tortoise/projection/__init__.py`). So a declaration does not move this
#     class's recovery onto a path that was carrying it — the journal was never
#     the mechanism for it. ⚠️ The matrix is NOT uniform, and the gap is stated
#     rather than implied: `tortoise/backup.py::restore`'s JSONL fallback is a
#     fourth replay engine with no onboarding capture, so a snapshot-less
#     restore drops this class. That is this class's pre-existing recovery
#     hole, not something the declaration creates or hides.
#  2. THE WRITERS' CONTRACTS MAKE A SILENT LOSS EXPENSIVE. `fork` is
#     changeable while setup is open (an org that did not inherit its fork) and
#     final once it is complete (#14907
#     stage 6), so it CAN move and a lost change is a wrong checklist, not a
#     cosmetic one; `status` is server-owned and gate-written. Journalling
#     them would be better if it were cheap — and (b) is the right destination —
#     but (b) is a migration of the FLOW state machine into the record, not a
#     line in this funnel, and it is not what unblocks `#9079`.
#  3. CONTEXT ONLY, NOT A REASON: `:OnboardingState` / `:OnboardingStep` are the
#     class of `:TeamMeta`, which `rebuild` documents and capture-restores the
#     same way (the #5353 block: its writers "use a bare `CREATE` that rides no
#     journal record"). On the eager-init lanes the two are literally one
#     statement (`eager_init_query` appends the init fragment — scope pin 10).
#     ℹ️ That combined statement USED to be issued on `proj.db.select_graph(<g>)`,
#     i.e. §17.1's escape (3) — outside this declaration. It now rides
#     `run_eager_init` on a guarded handle and is inside the lane (#9157, last
#     bullet below). `:TeamMeta` holds no §17.1 declaration itself; "documented
#     and capture-restored" is what the precedent is, not a vetted write-path
#     rule — which is why the statement is declared by THIS lane rather than
#     shipped on the strength of that precedent.
#
# ⛔ This is a declaration, not a bypass. Its width is stated rather than
# flattered:
#   * It is opened for a statement THIS MODULE issues that the shared
#     classifier (`_statement_writes`, the one the RAW-QUERY door
#     `FalkorProjection.query` uses) calls mutating. ⚠️ `FalkorProjection.apply`
#     does not consult the classifier at all — it refuses unconditionally — so
#     the classifier only ever WIDENS this lane. That bias is deliberately
#     conservative (it treats anything not provably read-only as a write), so a
#     statement it cannot read takes the declaration, INCLUDING an unreadable
#     read. What keeps the lane honest is not the classifier but the class
#     check, pinned in `tests/test_9079_onboarding_declared_lane.py`: every
#     declared statement's written labels are enumerated against
#     `:OnboardingState` / `:OnboardingStep` / `:Subject` / the two edges.
#   * It is per-call: no attribute, constructor argument or env var can set it,
#     so a writer that does not enter it is refused, not grandfathered.
#   * ⚠️ The `:Subject` ANCHOR MINT IS NOT THIS LANE'S CLAIM. `write_onboards_edge`
#     MERGEs the anchor `:Subject` as well as the metadata edge, and `:Subject`
#     is a JOURNALLED ontology class — so on this lane an unjournalled `:Subject`
#     can be minted (the #2194/#2295 class, already pinned as unrebuildable by
#     `tests/test_rebuild_config_preservation.py`). This declaration does not
#     bless that; it is named here so it is not discovered, and the fix (the
#     seed's journalled door should be the only minter, or the anchor needs its
#     own declaration) is tracked on `#9079`'s family.
#     ⚠️ #10180's promote carry (`carry_onboards_edge`) is the SECOND, and it is
#     a DELIBERATE WIDENING of what this lane may write to `:Subject`: the
#     id-only link cannot serve it, because the target graph is the org's new
#     DEFAULT graph and has never held the anchor, so an id-only MERGE there
#     mints a name-less `:Subject` that `find_subject_by_name` cannot see (the
#     next seed files a SECOND Organization anchor beside it) and that
#     `_count_resource("points")` counts as a tenant point. So it carries the
#     anchor WITH its identity properties (name/subjectKind/org_id), keyed by
#     the id the onboarding node already holds. It is still an unjournalled
#     `:Subject` write — the same #9079 debt, one statement wider — and
#     `tests/test_9079_onboarding_declared_lane.py::
#     test_the_subject_anchor_mint_is_not_widened` pins BOTH statements exactly
#     so a third widening cannot slip in beside them.
#   * It DOES now cover the eager-init statement on the org-graph lanes
#     (`#9157`). `eager_init_query()` had only ever BUILT text: its five call
#     sites issued the result on `proj.db.select_graph(<g>)` — §17.1's escape
#     (3), one hop below every door — so the `:OnboardingState` CREATION writes
#     were unjournalled AND undeclared while this block read as if the class
#     were covered. They now go through `run_eager_init()` below, which is
#     `_run` plus a class check, on a `projection.guarded_write_handle` bound to
#     the ORG graph (the projection itself is bound to another one, which is why
#     the door was skipped in the first place). The five sites are
#     `tortoise/sdk.py::_org_create` (privatised by #12901's FINAL batch; the
#     escape-(3) site is the same function), `tortoise/hosted_api.py::provision_tenant`,
#     `tortoise/hosted_api.py::register_user` (TWO sites: the self-service arm
#     and the Supabase-mode arm) and
#     `tortoise/hosted_api.py::_eager_provision_org_graph`.
#     ⚠️ BOTH halves are load-bearing and each is useless alone: a guarded handle
#     without the declaration is refused once `_HANDLE_GUARD_ENFORCES` arms, and
#     the declaration without the guarded handle is a ContextVar nothing reads.
#     `tests/test_9157_eager_init_declared.py` asserts the ROUTE at runtime (an
#     armed guard, and a spy on the handle that requires this lane's reason to be
#     in flight AT the write); `tests/test_9121_onboarding_residual_pins.py`
#     asserts the route in the AST for all five sites and fails if one of them
#     goes back to issuing on the escape handle.
#     ⚠️ Escape (3) itself is NOT closed — it is a structural hole for any writer
#     that reaches the driver directly. What changed is that this class no longer
#     rides it, so a door inventory done against this lane can now say the
#     onboarding class is declared. Journalling the class instead is the larger,
#     §2.0-correct increment and is filed separately (`#9129`).
#
# SEAM: `#9123` landed that named wrapper — `_graph_metadata_write_scope(reason)`
# in `tortoise/projection/__init__.py`, for the `:EpMeta` epoch write. This lane
# declares through the same primitive (`_cache_write_authorized`) and does NOT
# delegate to it: that wrapper's docstring carries the epoch's two obligations,
# and the first of them is FALSE of this lane — the `:Subject` anchor mint above
# is a journalled ontology class, disclosed here rather than claimed away.
# Delegating would make this lane inherit a claim it contradicts. It becomes the
# right shape when a wrapper states the CLASS alone ("no record, and a rebuild
# may reset it"); until then these are two spellings of one primitive with
# different obligations, which is what a second spelling is for.
ONBOARDING_WRITE_LANE = "onboarding.metadata"


def _onboarding_write_scope(cypher: str):
    """The §17.1 declaration for `cypher` — or a no-op scope for a read.

    Lazy import on purpose: this module is documented as a light, graph-agnostic
    leaf (`"Importable without hosted_api (no circular import)"`), and
    `tortoise.projection` is neither small nor a dependency of every caller of
    the state machine. The import also keeps the dependency DIRECTION one-way
    (projection already imports this module, function-locally at
    `_capture_onboarding_snapshot`), so a future module-level import on that side
    cannot make this one circular.

    The reason string is what `tests/test_9079_onboarding_declared_lane.py`
    reads back at the write handle, so the two cannot drift about which lane
    authorized a write. ⚠️ It is NOT rendered into a `DirectCacheWriteRefused`
    message: a refusal fires precisely when the ContextVar is ``None``, so there
    is no reason in flight to print (``projection._cache_write_authorized``).
    """
    from tortoise.projection import _cache_write_authorized, _statement_writes

    if _statement_writes(cypher):
        return _cache_write_authorized(ONBOARDING_WRITE_LANE)
    return contextlib.nullcontext()


@functools.lru_cache(maxsize=1)
def _eager_init_fragment_shapes() -> frozenset[str]:
    """The MASKED text of every `onboarding_node_init_fragment()` variant.

    Derived from the builder rather than spelled here, so a reformat of the
    fragment (a renamed variable, a spacing change) cannot silently turn every
    org mint into a `ValueError` — the check moves with its producer.
    """
    from tortoise.cypher_guard import _mask_literals

    shapes = {
        _mask_literals(onboarding_node_init_fragment(
            fork=fork, compact=compact, org_named_edge=org_named_edge))
        for fork in (None, *FORK_VALUES)
        for compact in (False, True)
        for org_named_edge in (False, True)
    }
    return frozenset(shapes)


#: The ONLY shape a legal `eager_init_query()` PREFIX may have: zero or more
#: write clauses, each of them a `:TeamMeta` node pattern with an optional
#: property map — i.e. exactly the argument `eager_init_query` documents
#: ("append the OnboardingState init to a TeamMeta statement") and exactly
#: what all five call sites pass.
#:
#: ⛔ A *regex over the pattern*, not a keyword blocklist, on purpose: the lane's
#: width claim is "this statement writes `:TeamMeta` + the onboarding fragment",
#: and a blocklist would have to enumerate every other way to write (`SET`,
#: `FOREACH`, a second `CREATE`, a procedure `CALL`, …) — the enumerate-and-miss
#: failure that a positive shape does not have. A caller that genuinely needs a
#: wider prefix must widen THIS lane deliberately, which is the entire point of
#: a class check.
_EAGER_INIT_PREFIX_SHAPE = re.compile(
    r"\A\s*(?:(?:CREATE|MERGE)\s*\(\s*(?:[A-Za-z_][\w]*\s*)?"
    r":\s*TeamMeta\s*(?:\{[^{}]*\})?\s*\)\s*)*\Z",
    re.IGNORECASE,
)


def is_eager_init_statement(cypher: str) -> bool:
    """Is `cypher` an `eager_init_query()` statement — fragment AND prefix?

    ⛔ BOTH HALVES ARE CHECKED, and each closed a real laundering route (#9157
    review P2):

    * the FRAGMENT must be the statement's SUFFIX, so a write appended after it
      cannot ride along — and the shapes are taken from
      `onboarding_node_init_fragment()` itself (every fork/compact/edge variant),
      so a reformat of the builder moves the check with it instead of turning
      every org mint into a `ValueError`;
    * the PREFIX must be the `TeamMeta` node write and nothing else
      (`_EAGER_INIT_PREFIX_SHAPE`). `eager_init_query()` PREPENDS a
      caller-supplied statement, so a fragment-contains test would have
      authorized `eager_init_query("CREATE (:Point {id:$id})", …)` — an
      unrelated write under the onboarding lane's authorization, which is the
      one-call way to borrow a lane this module's declaration argument forbids.

    ⛔ Both sides are MASKED (`cypher_guard._mask_literals`) for the same
    reason: a comment or a string literal that merely QUOTES the fragment —
    `CREATE (p:Point {n:'MERGE (n:OnboardingState {'})` — is data or prose, and
    must not be mistaken for a clause either way. Masking preserves length but
    not text, so the shape matching is done on the masked copy alone.
    """
    if not isinstance(cypher, str) or not cypher:
        return False
    from tortoise.cypher_guard import _mask_literals

    masked = _mask_literals(cypher).rstrip().rstrip(";").rstrip()
    for shape in _eager_init_fragment_shapes():
        fragment = shape.strip()
        if not masked.endswith(fragment):
            continue
        prefix = masked[: len(masked) - len(fragment)]
        return bool(_EAGER_INIT_PREFIX_SHAPE.match(prefix))
    return False


def run_eager_init(graph: Any, cypher: str,
                   params: dict[str, Any] | None = None):
    """Run an `eager_init_query()` statement through THIS module's declared lane.

    `eager_init_query()` only BUILDS text, so before #9157 its five call sites
    each issued the result on `proj.db.select_graph(<graph>)` — §17.1's escape
    (3), one hop below the guarded handle — and the `:OnboardingState`
    CREATION writes were therefore unjournalled AND undeclared, while this
    module's own declaration read as if it covered the class. This function is
    the declared route: it delegates to `_run`, which opens
    `_onboarding_write_scope`, and the caller hands it a `_GuardedGraph`
    (`projection.guarded_write_handle`) so the write arrives at the door that
    reads the declaration.

    ⛔ BOTH HALVES ARE REQUIRED, and each is useless alone: the guarded handle
    without the declaration is refused once `_HANDLE_GUARD_ENFORCES` arms (the
    §17.1 violation), and the declaration without the guarded handle is a
    ContextVar nothing reads (the escape is BELOW the door that reads it).

    ⛔ THE CLASS CHECK IS THE LANE'S WIDTH, not decoration. Every leg of this
    module's declaration argument is about onboarding FLOW metadata, so a
    statement outside that class gets no authorization here: otherwise the next
    writer that wants an undeclared cache write has a one-call way to obtain
    one, spelled as the fix for this issue. The check is `is_eager_init_statement`
    — the MASKED fragment text taken from `onboarding_node_init_fragment` itself
    (so a reformat of the builder cannot break every mint, and a comment or a
    string literal that quotes the fragment cannot launder a write), applied to
    the statement's SUFFIX, with the PREFIX restricted to the `:TeamMeta`
    CREATE/MERGE that `eager_init_query()` exists to extend. Raising (rather
    than silently skipping) is deliberate — a caller that got the arguments
    wrong must not learn it from a graph that is missing its onboarding row.
    """
    if not is_eager_init_statement(cypher):
        raise ValueError(
            "run_eager_init only issues an `eager_init_query()` statement: the "
            "masked text must END with `onboarding_node_init_fragment()`'s "
            "`:OnboardingState` MERGE, and everything before it must be the "
            "`TeamMeta` node write (#9157); for anything else open the lane "
            "your write belongs to. Refusing:\n"
            f"{cypher[:400]}"
        )
    return _run(graph, cypher, params)


def _run(graph: Any, cypher: str, params: dict[str, Any] | None = None):
    """Run a query on the injected graph handle — tolerant of both the
    FalkorProjection surface (``.query(cypher, **params)``) and the raw
    graph surface (``.query(cypher, params=...)``). A cypher/DB error
    raises a ResponseError (never a TypeError), so the fallback only fires
    on a signature mismatch.

    §17.1 (#9121): this is the module's ONE write funnel, and a MUTATING
    statement run through it is DECLARED — `_onboarding_write_scope` — so
    `#9079` closing the projection's write handle (`proj.g`, the third door)
    refuses the second writer without refusing the product. A statement the
    classifier can PROVE read-only is not declared; because that classifier is
    conservative, one it cannot read IS (see the width bullet in the block
    above). Read that block for the argument and for what the lane does NOT
    claim.

    The reason string that used to live here — "we reach the raw handle because
    the raw handle is the still-open residual" — expired with `#9079`: a writer
    that goes around a guard because the guard is open has nothing left to
    stand on once the guard closes. Going around it was never the design; it
    was the absence of a decision. Read the block above `ONBOARDING_WRITE_LANE`
    for the declaration that replaces it.

    ⛔ Do NOT make this tolerant of `DirectCacheWriteRefused`. Every caller of
    this module is FAIL-OPEN — `hosted_api._maybe_apply_completion` →
    `except Exception: return False`, `mcp_server
    ._maybe_onboarding_auto_complete` → `return`,
    `selfhost.ensure_selfhost_onboarding_once` best-effort — so a swallowed
    refusal is indistinguishable from success at every call site and orgs would
    silently never reach ``complete``. That regression already happened once
    (`#7951`); the declaration is what keeps it from happening again."""
    params = params or {}
    raw = getattr(graph, "g", None)  # FalkorProjection -> its raw handle
    with _onboarding_write_scope(cypher):
        if raw is not None and hasattr(raw, "query"):
            result = raw.query(cypher, params=params)
        else:
            try:
                result = graph.query(cypher, **params)
            except TypeError:
                result = graph.query(cypher, params=params)
    # #12943: this funnel writes the cache without folding a record, so it is one
    # of the lanes the write-target registry would otherwise miss. Two gates,
    # both borrowed rather than re-decided: the statement must be one §17.1's own
    # classifier calls a WRITE (a read through this funnel is not a cache write,
    # and the registry's name would be a lie about it), and the handle must be a
    # projection at all (a raw handle has no store identity to name).
    if raw is not None:
        from tortoise.projection import _statement_writes, note_live_write_target

        if _statement_writes(cypher):
            note_live_write_target(graph)
    return result


def _relations_created(result) -> int:
    """Edge creations reported by the query — the FalkorDB client exposes
    flat ``relationships_created`` on the QueryResult (docker + embedded)."""
    val = getattr(result, "relationships_created", None)
    if val is None:
        stats = getattr(result, "stats", None)
        if stats is not None:
            val = getattr(stats, "relations_created", None)
    return int(val or 0)


# ── graph writers / readers ──────────────────────────────────

def ensure_onboarding_state_node(graph: Any, org_id: str, *,
                                 fork: str | None = None,
                                 compact: bool = False,
                                 status_from_mirror: bool | None = None,
                                 org_named_edge: bool = True) -> None:
    """Idempotent keyed-MERGE init (write-time create-on-write seam).

    Mirrors jsonb ``onboarding_complete`` → status ONE-DIRECTIONALLY at
    creation (never clobbers an existing node's status; never jsonb-false →
    complete).
    """
    status = STATUS_COMPLETE if status_from_mirror is True else STATUS_ACTIVE
    cypher = onboarding_node_init_fragment(
        fork=fork, compact=compact, org_named_edge=org_named_edge)
    params = {"org_id": org_id}
    params.update(_node_init_params(fork=fork, compact=compact, status=status))
    with _org_lock(org_id):
        _run(graph, cypher, params)


def read_onboarding_node(graph: Any, org_id: str) -> dict[str, Any] | None:
    """Raw OnboardingState node properties; None when absent. Raises on graph
    failure — callers decide 'unavailable' vs defaults (projection T3)."""
    res = _run(graph,
               f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) RETURN n",
               {"org_id": org_id})
    rows = res.result_set
    if not rows:
        return None
    node = rows[0][0]
    return dict(node) if isinstance(node, dict) else _node_props(node)


def _node_props(node: Any) -> dict[str, Any]:
    """FalkorDB Node objects expose ``.properties`` (dict); a plain dict is
    the safe universal fallback."""
    props = getattr(node, "properties", None)
    if isinstance(props, dict):
        return dict(props)
    if isinstance(node, dict):
        return dict(node)
    return {}


def completed_steps(graph: Any, org_id: str) -> list[str]:
    """Canonical completed-step ids from the edge set (never a second store)."""
    res = _run(graph,
               f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}})"
               f"-[:{COMPLETED_STEP_EDGE}]->(s:{ONBOARDING_STEP_LABEL}) "
               "RETURN s.step_id",
               {"org_id": org_id})
    return [row[0] for row in res.result_set]


def _read_subject_anchor(graph: Any, subject_id: str) -> dict[str, Any] | None:
    """The Organization Subject's IDENTITY properties, or None when absent.

    Keyed by ``id`` (the ref the onboarding node carries), never by name: the
    caller already knows which node it means."""
    res = _run(graph,
               "MATCH (s:Subject {id: $sid}) "
               "RETURN s.name, s.subjectKind, s.org_id",
               {"sid": subject_id})
    rows = res.result_set
    if not rows:
        return None
    row = rows[0]
    return {"id": subject_id,
            "name": row[0] if len(row) > 0 else None,
            "subjectKind": row[1] if len(row) > 1 else None,
            "org_id": row[2] if len(row) > 2 else None}


def _subject_anchor_name_taken(graph: Any, name: str) -> bool:
    """Does this graph already hold a Subject under ``name``? (Any id, ANY status.)

    ⛔ #12120 finding 3 (P2): this probe enumerated the raw ``name`` while
    ``create_subject`` — the write the carry's identity guard fronts — resolves
    the folded union. A fold-colliding anchor name was therefore classified
    "safe to create", the write resolved onto the OTHER org's anchor, and the
    ``refs`` rode the ON MATCH lane: ``org_id`` was rewritten in place (measured
    ``org-1`` → ``org-2`` on a single node). A reader must enumerate the key
    space its writer merges on, so the arms come from the ONE definition of
    that space — ``onboarding.seed._name_key_space`` (itself over
    ``entity_identity._name_key_predicate``), not a second copy of it.
    """
    from .seed import _name_key_space

    where, params = _name_key_space(name)
    if not where:
        # A blank name holds nothing — and `WHERE ()` would raise, not answer.
        return False
    res = _run(graph, f"MATCH (s:Subject) WHERE {where} RETURN count(s)",
               params)
    rows = res.result_set
    return bool(rows and rows[0] and rows[0][0])


def carry_onboards_edge(src_graph: Any, dst_graph: Any, org_id: str,
                        subject_id: str) -> str:
    """Link the carried node to the ORG ANCHOR in the target graph (#10180).

    WHY THIS IS NOT ``write_onboards_edge``. That writer MERGEs
    ``(s:Subject {id: $sid})`` and, in every caller it was written for, the
    anchor ALREADY EXISTS — the seed core files the Subject first, so the MERGE
    is a LINK. #10180's promote carry is the one caller where the target graph
    holds no copied data by design ("no data is copied, moved or replayed"),
    and there that MERGE MINTS instead: a ``:Subject`` carrying an ``id`` and
    NOTHING ELSE — no ``name``, no ``subjectKind``, no ``org_id``. Three
    measured consequences of such a stub standing in for the org's identity in
    a graph that has just become the org's DEFAULT:

    - ``find_subject_by_name`` cannot see it (it resolves BY NAME), so
      ``_classify_anchor`` cannot recognise it as ours — the next seed
      (``_run_onboarding_seed``, ``import_org``, a re-seed after a restart)
      files a SECOND Organization Subject in the default graph, one of them
      anonymous;
    - ``_count_resource("points")`` counts ``n:Subject`` unconditionally, so
      the tenant's usage includes a phantom point;
    - a restore/snapshot round trip carries an ``org_subject_id`` that names a
      node whose properties live only in the DEMOTED graph.

    So: LINK what the target already holds; else CARRY the source anchor WITH
    its identity properties (the same rows a seed would have written, keyed by
    the same id, so identity survives the move); else DECLINE to write at all
    and say so — ``not_in_target`` leaves the node's ``org_subject_id`` unset,
    which is the honest answer and lets the next seed mint a real anchor
    instead of a stub. It never writes a name-less Subject.

    Returns ``"linked" | "carried" | "not_in_target"``.
    """
    dst = _read_subject_anchor(dst_graph, subject_id)
    if dst is not None and dst.get("name"):
        write_onboards_edge(dst_graph, org_id, subject_id)
        return "linked"
    src = _read_subject_anchor(src_graph, subject_id)
    name = (src or {}).get("name") or (dst or {}).get("name")
    if not name:
        # Nothing to carry identity FROM. Writing the id-only stub here is the
        # defect this function exists to prevent, so decline and report.
        return "not_in_target"
    if _subject_anchor_name_taken(dst_graph, name):
        # The target already holds a Subject by that name under another id:
        # naming this node too would leave two same-name carriers, which
        # `find_subject_by_name` reports as ambiguous and `_classify_anchor`
        # refuses. Leave identity resolution to the seed rather than guessing.
        return "not_in_target"
    props: dict[str, Any] = {"name": name}
    if (src or {}).get("subjectKind"):
        props["subjectKind"] = src["subjectKind"]
    if (src or {}).get("org_id") or org_id:
        props["org_id"] = (src or {}).get("org_id") or org_id
    assign = ", ".join(f"s.{k} = ${k}" for k in props)
    _run(dst_graph,
         f"MERGE (s:Subject {{id: $sid}}) SET {assign}",
         {"sid": subject_id, **props})
    # Now the anchor exists in the target, so the module's own writer links to
    # it and sets the node's `org_subject_id` on the same path every other
    # caller uses.
    write_onboards_edge(dst_graph, org_id, subject_id)
    return "carried"


def write_onboards_edge(graph: Any, org_id: str, subject_id: str) -> dict[str, Any]:
    """DM-1 node↔anchor link (W3 seed writes, #1999): set the node's
    org_subject_id property + MERGE the onboards edge → the Organization
    Subject (the seed core creates the Subject first; this writer links).

    Idempotent: replay with the same subject_id re-SETs the same property
    and does not duplicate the edge. Returns the W11 created-signal shape:
    {"created": bool (edge NEW), "subject_id": subject_id}.

    The compact/legacy gates depend on this link (the node tracks its org
    anchor); B1: the anchor is a Subject node, never Object/Statement.

    ⛔ #10180's PROMOTE CARRY is NOT one of those callers: its target graph
    holds no copied data by design, so this MERGE would mint an id-only stub
    rather than link. It goes through ``carry_onboards_edge``. Any new caller
    that cannot guarantee the anchor already exists must do the same.
    """
    ensure_onboarding_state_node(graph, org_id)
    with _org_lock(org_id):
        res = _run(graph,
                   f"MERGE (s:Subject {{id: $sid}}) "
                   f"WITH s "
                   f"MERGE (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   "SET n.org_subject_id = $sid "
                   "WITH n, s "
                   f"MERGE (n)-[:{ONBOARDS_EDGE}]->(s)",
                   {"org_id": org_id, "sid": subject_id})
    return {"created": _relations_created(res) == 1,
            "subject_id": subject_id}


def write_completed_step(graph: Any, org_id: str, step_id: str, *,
                         status_from_mirror: bool | None = None) -> dict[str, Any]:
    """Idempotent keyed-MERGE step write (FWW). Returns the W11 created-signal:
    ``{"created": bool, "step_id": step_id}`` — True iff the edge was NEW
    (docker lane: bolt:// MERGE stats; embedded lane: honest under the
    per-org lock).

    decide-completed ALSO clears the node's ``last_decide_attempt`` (epic
    I-1/DM-1: success clears to null — a completed decide can never keep a
    stale 'failed'/'dismissed' marker; retry must stay recordable)."""
    if not validate_step_id(step_id):
        raise ValueError(f"unknown onboarding step: {step_id!r}")
    # write-time create-on-write seam first (byte-identical eager init).
    ensure_onboarding_state_node(graph, org_id,
                                 status_from_mirror=status_from_mirror)
    clear_attempt = (
        "WITH n, s "
        "REMOVE n.last_decide_attempt "
        if step_id == "decide-completed" else "WITH n, s ")
    with _org_lock(org_id):
        res = _run(graph,
                   f"MERGE (s:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: $step_id}) "
                   f"WITH s "
                   f"MERGE (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   + clear_attempt
                   + f"MERGE (n)-[:{COMPLETED_STEP_EDGE}]->(s)",
                   {"org_id": org_id, "step_id": step_id})
    return {"created": _relations_created(res) == 1, "step_id": step_id}


def write_fork(graph: Any, org_id: str, fork: str, *,
               compact: bool = False,
               status_from_mirror: bool | None = None) -> str:
    """Write the fork answer. Returns 'set' (first write), 'same' (replay of
    the same value → 200), 'changed' (a DIFFERENT value while onboarding is
    still open → 200, the new value persisted), or 'conflict' (a different
    value on a COMPLETE Organization → 409).

    ⛔ #14907 stage 6 — **OVERRIDES:** the fork's server-side set-once rule
    (``PER_KEY_SEMANTICS['fork']`` = SET_ONCE: first write wins, changed → 409).
    Owner
    decision 2026-11-30: a permanent answer is too costly for a question that
    changes ONE checklist item — ``_LEGACY_GATE_SELF`` and ``_GATE_BUILD`` differ by
    the single ``decide-completed`` step — so the answer stays changeable while
    setup is unfinished **and it did not INHERIT its fork** (see the ``compact``
    paragraph at the end of this docstring: a compact org is never asked the
    card, so its inherited answer stays set-once), and becomes permanent when
    setup completes.

    WHY ``status`` IS THE GATE, not a second stored flag: ``status`` is the
    server-owned verdict that says the Organization finished onboarding
    (``recompute_completion`` / ``resolve_wire_completion``). Once it reads
    ``complete`` there is nothing left for the question to steer, so the answer
    is final.

    ⛔ WHAT AN OPEN ORGANIZATION'S CHANGE CAN DO — stated exactly, because the
    first cut of this docstring overstated it: ``_GATE_BUILD`` ⊆ ``_LEGACY_GATE_SELF``
    (they differ by ``decide-completed``), so an ``active`` org CAN already hold
    every step the OTHER fork requires, and the checkpoint's post-write gate eval
    (``_maybe_apply_completion``, which runs for a fork write) then flips it to
    ``complete`` in the SAME request. That is correct, not a hazard: the org
    really has satisfied the fork it just chose, and the answer becomes final
    because setup is now finished. What CANNOT happen is a change on an org
    already ``complete``.

    ``compact`` IS consulted, and deliberately: a compact Organization INHERITED
    its fork at creation (it is never asked the card — #2005 ind.4), so its
    value must not be overwritten by a stray write while its status is still
    ``active``. Its answer stays set-once, exactly as ``write_fork_unsure_at``
    refuses a deferral for it.

    Atomic single statement; creates the node on write if absent (the
    create-on-write seam applies to every FLOW write)."""
    if fork not in FORK_VALUES:
        raise ValueError(f"invalid fork: {fork!r}")
    status = STATUS_COMPLETE if status_from_mirror is True else STATUS_ACTIVE
    params = {"org_id": org_id, "fork": fork, "os_status": status}
    params.update(_node_init_params(compact=compact))
    with _org_lock(org_id):
        res = _run(graph,
                   f"MERGE (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   "ON CREATE SET n.status = $os_status, n.version = 1, "
                   "n.member_progress = $os_member_progress "
                   f"WITH n, CASE WHEN n.fork IS NULL THEN 'set' "
                   "WHEN n.fork = $fork THEN 'same' "
                   # changeable iff setup is open AND the fork was not
                   # INHERITED by a compact org — the same two conditions in
                   # BOTH CASEs, so the outcome and the write cannot disagree.
                   "WHEN coalesce(n.status, 'active') <> 'complete' "
                   "AND NOT coalesce(n.compact, false) "
                   "THEN 'changed' ELSE 'conflict' END AS outcome "
                   # 'changed' PERSISTS the new value; 'conflict' (a complete
                   # or compact Organization) keeps the old one. Both non-null
                   # arms are spelled out, so the write can never depend on the
                   # order in which the CASE arms are evaluated.
                   "SET n.fork = CASE WHEN n.fork IS NULL THEN $fork "
                   "WHEN n.fork = $fork THEN n.fork "
                   "WHEN coalesce(n.status, 'active') <> 'complete' "
                   "AND NOT coalesce(n.compact, false) "
                   "THEN $fork ELSE n.fork END "
                   f"MERGE (s_tn:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: 'team-named'}) "
                   f"MERGE (n)-[:{COMPLETED_STEP_EDGE}]->(s_tn) "
                   "RETURN outcome",
                   params)
    return res.result_set[0][0]


def write_fork_unsure_at(graph: Any, org_id: str, at: str, *,
                         compact: bool = False,
                         status_from_mirror: bool | None = None) -> str:
    """#2407 "not sure yet — decide later" record (Data Model 1 encoding).

    Records the moment the fork question was deferred: ``fork`` is NULL and
    ``fork_unsure_at`` is stamped, so the fork card keeps rendering as
    answerable ('ask'). The timestamp is server-stamped ISO (the endpoint
    computes it); a repeat answer LWW re-stamps (never a 409).

    ⛔ #14907 stage 6 (spec page 2, owner's words): "'Not sure yet — decide
    later' stays clickable (it is designed to be re-answerable; today it
    locks)". So a deferral is accepted while the Organization's setup is OPEN
    **even when a real answer already exists**, and it CLEARS that answer in the
    same statement — the deferral and a fork value are mutually exclusive by
    #2407's own invariant ("the marker is meaningful only while fork IS NULL"),
    and "I'm not sure after all" is a legitimate change of a CHANGEABLE answer
    (`CHANGEABLE_WHILE_OPEN`, which **OVERRIDES** the set-once fork rule). A
    complete or compact Organization still cannot defer: its answer is final.

    Returns:
      'recorded' — the org is not complete and not compact → ``fork`` is
        cleared and node.fork_unsure_at = $at. (A compact org inherited its fork
        at creation and is never asked the card, so recording a deferral there
        is a contradictory client signal.)
      'conflict' — the org is complete or compact → nothing recorded.
    """
    if not isinstance(at, str) or not at:
        raise ValueError("fork_unsure_at must be a non-empty timestamp")
    status = STATUS_COMPLETE if status_from_mirror is True else STATUS_ACTIVE
    params = {"org_id": org_id, "at": at, "os_status": status}
    params.update(_node_init_params(compact=compact))
    with _org_lock(org_id):
        res = _run(graph,
                   f"MERGE (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   "ON CREATE SET n.status = $os_status, n.version = 1, "
                   "n.member_progress = $os_member_progress "
                   # Deferrable iff setup is open and the fork was not
                   # INHERITED (compact) — the SAME two conditions `write_fork`
                   # uses for a change, so the two verbs cannot disagree about
                   # when the question is still open.
                   "WITH n, CASE WHEN coalesce(n.status, 'active') <> 'complete' "
                   "AND NOT coalesce(n.compact, false) THEN 'recorded' "
                   "ELSE 'conflict' END AS outcome "
                   "SET n.fork_unsure_at = CASE "
                   "WHEN coalesce(n.status, 'active') <> 'complete' "
                   "AND NOT coalesce(n.compact, false) THEN $at "
                   "ELSE n.fork_unsure_at END "
                   # …and the ANSWER is cleared, because the marker is only
                   # meaningful while `fork` IS NULL (#2407). Setting the
                   # property to NULL removes it in Cypher.
                   "SET n.fork = CASE "
                   "WHEN coalesce(n.status, 'active') <> 'complete' "
                   "AND NOT coalesce(n.compact, false) THEN NULL "
                   "ELSE n.fork END "
                   f"MERGE (s_tn:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: 'team-named'}) "
                   f"MERGE (n)-[:{COMPLETED_STEP_EDGE}]->(s_tn) "
                   "RETURN outcome",
                   params)
    return res.result_set[0][0]


def clear_fork_unsure_at(graph: Any, org_id: str) -> None:
    """Remove the node's fork_unsure_at marker (#2407 invariant: the marker
    is meaningful only while fork IS NULL — the checkpoint clears it the
    moment a later self/build answer consumes the fork question)."""
    with _org_lock(org_id):
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             "REMOVE n.fork_unsure_at",
             {"org_id": org_id})


def write_compact(graph: Any, org_id: str, compact: bool, *,
                  status_from_mirror: bool | None = None) -> str:
    """Set-once compact write (same contract as write_fork)."""
    status = STATUS_COMPLETE if status_from_mirror is True else STATUS_ACTIVE
    params = {"org_id": org_id, "compact": bool(compact),
              "os_status": status}
    params.update(_node_init_params(compact=bool(compact)))
    with _org_lock(org_id):
        res = _run(graph,
                   f"MERGE (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   "ON CREATE SET n.status = $os_status, n.version = 1, "
                   "n.member_progress = $os_member_progress "
                   f"WITH n, CASE WHEN n.compact IS NULL THEN 'set' "
                   "WHEN n.compact = $compact THEN 'same' ELSE 'conflict' END "
                   "AS outcome "
                   "SET n.compact = CASE WHEN n.compact IS NULL THEN $compact "
                   "ELSE n.compact END "
                   f"MERGE (s_tn:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: 'team-named'}) "
                   f"MERGE (n)-[:{COMPLETED_STEP_EDGE}]->(s_tn) "
                   "RETURN outcome",
                   params)
    return res.result_set[0][0]


def decide_completed_edge_exists(graph: Any, org_id: str) -> bool:
    """True iff the decide-completed edge exists (LWW conditional)."""
    res = _run(graph,
               f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}})"
               f"-[:{COMPLETED_STEP_EDGE}]->"
               f"(:{ONBOARDING_STEP_LABEL} {{step_id: 'decide-completed'}}) "
               "RETURN count(*) > 0",
               {"org_id": org_id})
    return bool(res.result_set[0][0])


def write_last_decide_attempt(graph: Any, org_id: str,
                              value: str | None, *,
                              status_from_mirror: bool | None = None) -> None:
    """LWW write with the conditional guard: ANY attempt value ('failed'
    OR 'dismissed') is SKIPPED when the decide-completed edge exists (epic
    DM-1: success clears to null — a completed decide can never re-gain an
    attempt marker; retry reachability lives BEFORE completion, and
    dismissal alone never completes / failed never un-completes).
    Create-on-write seam first (absent-node orgs — grandfathered
    pre-backfill — must not silently no-op)."""
    if value not in (None, "failed", "dismissed"):
        raise ValueError(f"invalid last_decide_attempt: {value!r}")
    ensure_onboarding_state_node(graph, org_id,
                                 status_from_mirror=status_from_mirror)
    with _org_lock(org_id):
        if (value in ("failed", "dismissed")
                and decide_completed_edge_exists(graph, org_id)):
            return
        if value is None:
            _run(graph,
                 f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                 "REMOVE n.last_decide_attempt",
                 {"org_id": org_id})
            return
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             "SET n.last_decide_attempt = $value",
             {"org_id": org_id, "value": value})


def member_progress_map(graph: Any, org_id: str) -> dict[str, list[str]]:
    """Current member_progress as a dict (decoded JSON-string property)."""
    node = read_onboarding_node(graph, org_id)
    return parse_member_progress((node or {}).get("member_progress"))


def write_member_progress(graph: Any, org_id: str, user_id: str,
                          steps: list[str], *,
                          status_from_mirror: bool | None = None) -> dict[str, list[str]]:
    """User-scoped map-merge: sets {user_id: steps}, returns the merged map.
    Auth (session-only user vs key-auth) is enforced by the caller — the
    checkpoint endpoint rejects key-auth non-UUID users (403). Create-on-write
    seam first (absent-node orgs must not silently no-op)."""
    ensure_onboarding_state_node(graph, org_id,
                                 status_from_mirror=status_from_mirror)
    with _org_lock(org_id):
        merged = member_progress_map(graph, org_id)
        merged[user_id] = list(steps)
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             "SET n.member_progress = $value",
             {"org_id": org_id, "value": json.dumps(merged)})
        return merged


#: Node property holding a deployment's OPERATIONAL onboarding keys
#: (``session_recording``, ``capture_extract``, ...).
#:
#: The HOSTED control plane keeps these in a jsonb blob on the team record.
#: A self-hosted install has no control plane (#8686, decided 2026-10-15), so
#: they live on the SAME ``:OnboardingState`` node as the FLOW keys — one store
#: per deployment, which is what every comparable does (GitLab, PostHog,
#: Cognee, Letta: self-hosted settings are operator-managed in the
#: deployment's own store; no product requires a vendor control plane).
OPERATIONAL_PROP = "operational_state"


def read_operational_state(graph: Any, org_id: str) -> dict[str, Any]:
    """OPERATIONAL onboarding keys, or ``{}`` when the node or property is
    absent. Raises on graph failure — the caller decides 'unavailable' vs
    defaults, the same contract ``read_onboarding_node`` keeps."""
    return operational_from_node(read_onboarding_node(graph, org_id))


def operational_from_node(node: dict[str, Any] | None) -> dict[str, Any]:
    """The OPERATIONAL keys carried by an ALREADY-READ node.

    Use this when you hold the node: ``read_operational_state`` re-reads the
    same row, which on the state read paths costs a third Cypher round trip and
    — worse — sits OUTSIDE the caller's graph-down guard, so a failure between
    the two reads escapes a function whose whole contract is to turn a graph
    failure into a VALUE (#8741 review)."""
    return _decode_operational((node or {}).get(OPERATIONAL_PROP))


def _decode_operational(raw: Any) -> dict[str, Any]:
    """FalkorDB node properties must be primitives, so the blob is a JSON
    string (#498). A dict is accepted too. Anything unparseable is REPORTED and
    read as empty rather than raising into a capture hot path — an unreadable
    setting must never take the whole read down."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        _logger.warning("operational_state is %s, not JSON — reading as empty",
                        type(raw).__name__)
        return {}
    try:
        data = json.loads(raw)
    except RecursionError:
        # Adversarially deep nesting (~20k levels) raises RecursionError, which
        # is neither TypeError nor ValueError. It must not reach the capture
        # read path.
        _logger.warning("operational_state nesting is too deep to parse — "
                        "reading as empty")
        return {}
    except (TypeError, ValueError):
        _logger.warning("operational_state is not valid JSON — reading as empty")
        return {}
    if not isinstance(data, dict):
        # Parseable but the wrong shape ("[1,2]", "3", "null"): REPORTED, not
        # silently dropped — the docstring promises unparseable input is loud.
        _logger.warning("operational_state parsed to %s, not an object — "
                        "reading as empty", type(data).__name__)
        return {}
    return data


def write_operational_state(graph: Any, org_id: str,
                            fields: dict[str, Any]) -> None:
    """Persist OPERATIONAL keys, CREATE-ON-WRITE (#8686).

    The create-on-write is the fix, not a detail. The hosted write leg is a
    bare ``MATCH (t:Team {id: $id}) SET ...``; an install with no control-plane
    record matched NOTHING **without error**, so the caller's echo re-added the
    value it was asked to set and the tool reported success over a write that
    never happened — a false ACK on the only capture control a user has.

    ``ensure_onboarding_state_node`` is the seam this module already uses for
    exactly this reason (see ``write_status``: "absent-node orgs must not
    silently no-op"), so the operational write goes through it too."""
    if not isinstance(fields, dict) or not fields:
        return
    ensure_onboarding_state_node(graph, org_id)
    with _org_lock(org_id):
        # The READ must be inside the lock too (review P2): read-merge-write
        # with the read outside interleaves as read/read/write/write and one
        # caller's keys are silently lost. `write_member_progress` reads inside
        # this same lock; this now matches it.
        merged = read_operational_state(graph, org_id)
        merged.update(fields)
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             f"SET n.{OPERATIONAL_PROP} = $blob",
             {"org_id": org_id, "blob": json.dumps(merged)})


def write_status(graph: Any, org_id: str, status: str, *,
                 status_from_mirror: bool | None = None) -> None:
    """Server-owned, MONOTONIC status write: 'complete' can never regress to
    'active' (a grandfathered/first-FLOW-write org is never re-onboarded).
    Create-on-write seam first (absent-node orgs must not silently no-op)."""
    if status not in STATUS_VALUES:
        raise ValueError(f"invalid status: {status!r}")
    ensure_onboarding_state_node(graph, org_id,
                                 status_from_mirror=status_from_mirror)
    with _org_lock(org_id):
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             "SET n.status = CASE WHEN n.status = $complete THEN $complete "
             "ELSE $status END",
             {"org_id": org_id, "status": status, "complete": STATUS_COMPLETE})


def backfill_org(graph: Any, org_id: str, legacy_complete: bool, *,
                 dry_run: bool = True) -> dict[str, Any]:
    """Grandfathered backfill for ONE org (scope pin 14) — migration LAST.

    - absent-node-only: a node-present org is NEVER touched (its status is
      authoritative; backfill never clobbers).
    - jsonb onboarding_complete=true → status 'complete' (one-directional;
      never jsonb-false → complete; never status → jsonb).
    - fork stays null — the read-time default; persisted only on explicit
      opt-in (J6).
    - re-run no-op (the node exists on the second pass → skipped).

    Returns {org_id, action} for the wrapper's report."""
    node = read_onboarding_node(graph, org_id)
    if node is not None:
        return {"org_id": org_id, "action": "skipped-node-present"}
    if not legacy_complete:
        return {"org_id": org_id, "action": "skipped-not-complete"}
    if dry_run:
        return {"org_id": org_id, "action": "would-create-complete"}
    ensure_onboarding_state_node(graph, org_id, status_from_mirror=True)
    return {"org_id": org_id, "action": "created-complete"}


def copy_org_state(src_graph: Any, dst_graph: Any, org_id: str) -> dict[str, Any]:
    """Carry this org's ``:OnboardingState`` into another graph (#10180).

    WHY THIS EXISTS. ``:OnboardingState`` and its ``COMPLETED_STEP`` edges are
    ORG-LEVEL state that happens to be STORED IN THE DEFAULT GRAPH — the one
    org-level store that lives in a tenant graph. #10180's promote verb MOVES
    the default graph, and the other #10180 lanes (the projection, the
    completion gate, ``patch_onboarding_state``, the harness-connected filing)
    now open the promoted one. Without a carry the record stays in the graph the
    promotion DEMOTED while every reader has been converted onto the promoted
    one: the node reads ABSENT, ``flow_defaults()`` is served, the wire answer
    falls back to the legacy jsonb flag — so a promotion silently RE-OPENS
    onboarding (the onboarding tool group is re-exposed to agents and the
    dashboard wizard re-opens), loses the org's ``fork``/``compact`` choice, and
    does it to an org whose status this module documents as MONOTONIC.

    ORDER IS LOAD-BEARING: the node (carrying its status) is created FIRST,
    then the step edges, then the FLOW keys. A copy that dies half-way must
    never leave a graph where onboarding reads as INCOMPLETE — that failure is
    the exact thing this function exists to prevent. Every write goes through
    this module's own idempotent keyed-MERGE writers, so a replay CONVERGES
    (steps are a set; ``write_status`` is monotonic; nothing is duplicated).

    It is deliberately a UNION-style merge, not a wipe: a target that already
    holds a node keeps the more-advanced state (``write_status`` never regresses
    ``complete``, and the step edges only ever gain), because the alternative —
    leaving a stale node while the real history stays behind — is the wrong-graph
    write this whole change exists to remove.

    Deliberately NOT copied, and why:

    - ``operational_state`` — a SELF-HOST-only property (see
      ``OPERATIONAL_PROP``); hosted keeps those keys in the team's jsonb, and
      the verb that calls this is hosted-only (it moves a ``public.graphs``
      row), so copying it would mint a second, driftable store.
    - ``DECIDE_COMPLETED_REMOVED_AT`` — the #3912 repair stamp. A copy would
      claim a repair happened to a node it never repaired.

    Returns the report the caller puts in its response: ``migrated`` (a source
    node existed), ``reason``, the copied ``steps`` and the node's flow summary.
    """
    node = read_onboarding_node(src_graph, org_id)
    if node is None:
        return {"migrated": False, "reason": "absent", "steps": [],
                "status": None, "fork": None, "compact": False}
    status = node.get("status")
    if status not in STATUS_VALUES:
        status = STATUS_ACTIVE
    complete = status == STATUS_COMPLETE
    fork = node.get("fork") if node.get("fork") in FORK_VALUES else None
    compact = bool(node.get("compact"))
    steps = sorted({s for s in completed_steps(src_graph, org_id)
                    if validate_step_id(s)})
    # 1. the NODE (and its monotonic status) first — a partial copy must not
    #    re-open an org that had completed.
    ensure_onboarding_state_node(dst_graph, org_id, fork=fork, compact=compact,
                                 status_from_mirror=complete)
    write_status(dst_graph, org_id, status, status_from_mirror=complete)
    # 2. the step edges — the canonical store of "what is done".
    for step_id in steps:
        write_completed_step(dst_graph, org_id, step_id,
                             status_from_mirror=complete)
    # 3. the remaining FLOW keys the projection serves.
    if fork is None and node.get("fork_unsure_at"):
        write_fork_unsure_at(dst_graph, org_id, str(node["fork_unsure_at"]),
                             compact=compact, status_from_mirror=complete)
    attempt = node.get("last_decide_attempt")
    if attempt in ("failed", "dismissed"):
        write_last_decide_attempt(dst_graph, org_id, attempt,
                                  status_from_mirror=complete)
    for user_id, member_steps in parse_member_progress(
            node.get("member_progress")).items():
        write_member_progress(dst_graph, org_id, user_id, member_steps,
                              status_from_mirror=complete)
    subject_id = node.get("org_subject_id")
    anchor = "absent"
    if subject_id:
        # The DM-1 anchor (W3): the node tracks its Organization Subject.
        # ⛔ NOT `write_onboards_edge` directly: that writer MERGEs
        # `(:Subject {id})` because in ITS callers the anchor already exists
        # (the seed core creates it first), and it says so — "this writer
        # links". HERE the target holds no copied data by design, so the same
        # MERGE would MINT an id-only stub (see `carry_onboards_edge`).
        anchor = carry_onboards_edge(src_graph, dst_graph, org_id,
                                     str(subject_id))
    return {"migrated": True, "reason": "copied", "steps": steps,
            "status": status, "fork": fork, "compact": compact,
            "subject_anchor": anchor}


def recompute_completion(graph: Any, org_id: str,
                         legacy_complete: bool | None) -> str:
    """T7 recompute sweep per org (plan T7, cycle-2 P3-1 fix):

    GRANDFATHERED branch runs BEFORE gate eval: zero AGENT step edges + a
    legacy jsonb onboarding_complete=true → status stays/writes 'complete'
    (never active — a legacy-wizard completer is never re-onboarded). Then
    the fork-aware gate eval for edge-bearing orgs. Monotonic: complete
    never regresses. Returns the outcome label for the sweep report."""
    node = read_onboarding_node(graph, org_id)
    if node is None:
        return "unchanged-no-node"
    if node.get("status") == STATUS_COMPLETE:
        return "unchanged-already-complete"
    steps = completed_steps(graph, org_id)
    agent_steps = [s for s in steps if s not in _NON_AGENT_STEPS]
    if legacy_complete and not agent_steps:
        write_status(graph, org_id, STATUS_COMPLETE)
        return "complete-grandfathered"
    if completion_gate_satisfied(steps, node.get("fork"),
                                 bool(node.get("compact")),
                                 fork_unsure_at=bool(node.get("fork_unsure_at"))):
        write_status(graph, org_id, STATUS_COMPLETE)
        return "complete-gate"
    return "unchanged"


# ── #3912: false-completion remediation (the audited exceptions) ─────
#
# #3784 made the WRITER fail-closed: a `decide-completed` edge is filed only
# when the server OBSERVED a decision-shaped write. That fix is FORWARD-ONLY.
# An org that received the edge before it — the old
# `mcp_server._maybe_onboarding_auto_complete` filed one on ANY successful
# point write and wrote `status = complete` directly — keeps both facts
# forever: `COMPLETED_STEP` edges are first-write-wins (never removed) and
# `status` is monotonic (complete never regresses). This section is the
# remediation path, and the ONLY place in the state machine where a
# completion fact may be REMOVED or the server-owned status may move
# BACKWARDS.
#
# It is EVIDENCE-GATED and FAIL-CLOSED: a repair requires positive proof that
# the org never evidenced a decision. Everything that could evidence one is
# treated as "a decision may have happened", so a true completion is never
# touched — and an unreadable graph is reported as unconfirmable, never
# declared decision-free.
#
# ⚠️ WHAT THE EVIDENCE TEST CAN AND CANNOT PROVE. It proves *no decision
# evidence SURVIVES in this graph*. It cannot prove a decision was never made:
# `tortoise_delete_point` can have removed the only decision Point, and
# `COMPLETED_STEP` edges carry no timestamp, so the two are indistinguishable
# after the fact. A false positive is therefore possible in exactly that case,
# and it is why the gate is deliberately generous (any option/criterion/
# evidence/humanApproval Point, any `*:decision` Event). Operators running
# `--apply` on a store where decision Points are deleted should treat that as
# the known residual.

# pointKinds that evidence a decision having been made. The decide protocols
# ship TWO shapes (#3916): `tortoise_file_decision` / `onboarding/SKILL.md`
# §5 write `decision` (+ option/evidence); `skills/tortoise-decide` runs an EP
# option → criterion → evidence set with NO `decision` point. This set is
# deliberately GENEROUS over both — every member means "do not repair".
# `pack_registry.DECISION_POINT_KINDS` is NOT reused: it is a storage-ROUTING
# set (#3916) and would drag in plan/vision/strategy/goal.
DECISION_EVIDENCE_POINT_KINDS: frozenset[str] = frozenset({
    "decision", "humanApproval",   # explicit decision points
    "option", "criterion",         # the EP decide protocols (#3916)
    "evidence",                    # both protocols' supporting findings
})

# Event kinds that evidence a decision having been made — the audit stream
# carries decision events independently of the Point set (`team_7a3b…` holds
# 155 of them with one decision Point). Matched on the LOCAL name: the
# extractor vocabulary is namespaced (`core:decision`, extractor_v2.py) and
# the prefix is only stripped on some writers, so an exact `== "decision"`
# test would miss namespaced decision events (fail-closed, but narrower than
# the safety net it claims to be).
DECISION_EVIDENCE_EVENT_KINDS: frozenset[str] = frozenset({"decision"})


def _event_kind_is_decision(kind: str) -> bool:
    if not isinstance(kind, str) or not kind.strip():
        return False
    return kind.strip().lower().rsplit(":", 1)[-1] in DECISION_EVIDENCE_EVENT_KINDS


REPAIR_REASON_FALSE_DECIDE = "false-decide-completed (#3912)"


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp to an aware UTC datetime, or ``None``.

    Tolerates the ``Z`` suffix as well as ``+00:00`` (the stamp/``updated_at``
    writers emit the latter; tests and hand-written fixtures use the former)
    and reads a naive value as UTC. ``None`` on anything unparseable so a
    caller that is comparing bounds fails closed instead of comparing halves of
    one.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def decision_evidence(graph: Any, org_id: str) -> dict[str, Any]:
    """Positive evidence that this graph observed a decision (read-only).

    Deliberately over-inclusive (see DECISION_EVIDENCE_POINT_KINDS) so the
    falseness gate can never repair a completion a decision may have earned.
    Raises on a graph error — callers must treat that as UNCONFIRMABLE, not
    as decision-free (fail-closed)."""
    point_kinds: dict[str, int] = {}
    res = _run(graph, "MATCH (p:Point) RETURN p.pointKind, count(*)")
    for kind, count in res.result_set:
        if kind is not None:
            point_kinds[kind] = count
    event_kinds: dict[str, int] = {}
    res = _run(graph, "MATCH (e:Event) RETURN e.eventKind, count(*)")
    for kind, count in res.result_set:
        if kind is not None:
            event_kinds[kind] = count
    decision_points = sum(
        c for k, c in point_kinds.items() if k in DECISION_EVIDENCE_POINT_KINDS)
    decision_events = sum(
        c for k, c in event_kinds.items() if _event_kind_is_decision(k))
    return {
        "point_kinds": point_kinds,
        "event_kinds": event_kinds,
        "decision_points": decision_points,
        "decision_events": decision_events,
        "decision_evidenced": bool(decision_points or decision_events),
    }


def find_false_decide_completion(graph: Any, org_id: str,
                                 *, legacy_complete: bool | None = None,
                                 ) -> dict[str, Any]:
    """The #3912 falseness test for ONE graph (read-only, never writes).

    A `decide-completed` edge is FALSE when the graph holds it and holds no
    decision evidence at all. Verdicts:

    - ``absent``    — no OnboardingState node (nothing to repair)
    - ``no-edge``   — the node has no decide edge (nothing to repair)
    - ``true``      — the edge is backed by decision evidence: NEVER touch
    - ``false``     — the completion is not earned: the edge stands alone
                      with no decision behind it, OR a previous repair removed
                      the edge (its stamp is set) and neither the fork-aware
                      gate nor the grandfathered branch grants the status
                      (``half_repaired``)
    - ``unconfirmable`` — no edge, but a `status: complete` that the gate and
                      the grandfathered branch both deny and NO repair stamp
                      to attribute it to. Never silently repaired, and never
                      silently GREEN (the guard exits red) — a lost edge the
                      repair did not cause is a human decision

    The half-repaired branch is what makes the repair RETRY-SAFE: without it a
    crash between the edge removal and the status regression would leave the
    org served complete (status-driven) with no edge left to point at, and the
    guard would report GREEN over it. The removal stamp is written BEFORE the
    delete (write-ahead), so our own interrupted repair is always stamp-bearing.

    ``legacy_complete`` is the jsonb mirror when the caller can read it
    (``None`` = unknown = fail-closed); it takes part in the falseness test so
    the guard and the repair CONVERGE — a node the repair deliberately left
    complete because the grandfathered branch covers it is not re-reported as a
    repair target forever.
    """
    node = read_onboarding_node(graph, org_id)
    if node is None:
        return {"org_id": org_id, "node_present": False, "verdict": "absent",
                "false": False, "has_decide_edge": False, "half_repaired": False,
                "status": None, "completed_steps": [], "evidence": None}
    steps = completed_steps(graph, org_id)
    has_edge = "decide-completed" in steps
    half_repaired = False
    if has_edge:
        evidence = decision_evidence(graph, org_id)
        verdict = "true" if evidence["decision_evidenced"] else "false"
    else:
        # Decision evidence is consulted FIRST here too: an org that really
        # decided but lost the edge is NOT a repair target and must not sit
        # RED forever (its own evidence proves the completion). NOTE: the
        # evidence set is deliberately GENEROUS (see
        # DECISION_EVIDENCE_POINT_KINDS), so an incidental `evidence`/`option`
        # Point that is not itself a decision also clears the guard here. That
        # is the fail-closed direction for a READ-only signal (we would rather
        # not accuse than accuse wrongly); the price is that such an org is
        # silently GREEN rather than RED, and it is the deliberate trade.
        evidence = decision_evidence(graph, org_id)
        # A `status: complete` that neither the fork-aware gate nor the
        # grandfathered branch grants is not a completion. The stamp is what
        # ATTRIBUTES it: write-ahead ordering means our own interrupted repair
        # always has one, so a stamped node is ours to finish — an unstamped
        # one is not (a lost edge we did not cause is a human decision).
        false_completion = bool(
            not evidence["decision_evidenced"]
            and node.get("status") == STATUS_COMPLETE
            and not _compact_unknown(node, steps)
            and not _gate_satisfied(node, steps)
            and not _legacy_grandfathered(legacy_complete, steps))
        half_repaired = bool(false_completion
                             and node.get(DECIDE_COMPLETED_REMOVED_AT))
        if half_repaired:
            verdict = "false"
        elif false_completion:
            verdict = "unconfirmable"
        else:
            verdict = "no-edge"
    return {
        "org_id": org_id,
        "node_present": True,
        "verdict": verdict,
        "false": verdict == "false",
        "has_decide_edge": has_edge,
        "half_repaired": half_repaired,
        "status": node.get("status"),
        "fork": node.get("fork"),
        "completed_steps": sorted(steps),
        "evidence": evidence,
    }


def _gate_satisfied(node: dict[str, Any], steps: list[str]) -> bool:
    """The fork-aware completion gate for an already-read node."""
    return completion_gate_satisfied(
        steps, node.get("fork"), bool(node.get("compact")),
        fork_unsure_at=bool(node.get("fork_unsure_at")))


def _compact_unknown(node: dict[str, Any], steps: list[str]) -> bool:
    """True when a MISSING `compact` property could explain the completion.

    The wire gate reads a missing `compact` as False (non-compact), which is
    the safe READ default — but the repair must not turn that read default into
    a REGRESSION: two create-on-write seams (`write_fork`,
    `write_fork_unsure_at`) create the node without it, so a genuinely compact
    org reached through one of them would be read as non-compact and have its
    legitimate completion regressed.

    The suppression is valid ONLY when the COMPACT gate is actually satisfied —
    that is the completion a missing flag could be hiding. When the compact
    gate is unsatisfied too, an absent flag explains nothing, so the node must
    not be excused (it falls through to `unconfirmable` / RED rather than
    silently GREEN).
    """
    if "compact" in node and node.get("compact") is not None:
        return False
    return completion_gate_satisfied(
        steps, node.get("fork"), True,
        fork_unsure_at=bool(node.get("fork_unsure_at")))


def _prune_orphan_decide_step(graph: Any, org_id: str) -> None:
    """Drop the `decide-completed` OnboardingStep node when nothing refers to
    it. Idempotent, and called on the repair RETRY as well as the removal — a
    crash between the edge DELETE and the prune would otherwise leave the node
    behind forever."""
    _run(graph,
         f"MATCH (s:{ONBOARDING_STEP_LABEL} "
         "{org_id: $org_id, step_id: 'decide-completed'}) "
         f"OPTIONAL MATCH (x)-[e:{COMPLETED_STEP_EDGE}]->(s) "
         "WITH s, count(e) AS refs WHERE refs = 0 DELETE s",
         {"org_id": org_id})


def _legacy_grandfathered(legacy_complete: bool | None,
                          steps: list[str]) -> bool:
    """`resolve_wire_completion`'s grandfathered branch, mirrored read-only.

    THAT branch is a second, independent way an org can be legitimately
    complete without a decision: node present, status != complete, ZERO AGENT
    step edges, and the legacy jsonb flag true. It lives in jsonb, which this
    graph-only module cannot read — so ``None`` means UNKNOWN and is treated
    as *possibly complete*— the fail-closed direction. Unknown is never the
    same as false: we would rather leave a status alone than regress a
    completion the wire still grants.
    """
    agent_steps = [s for s in steps if s not in _NON_AGENT_STEPS]
    return (legacy_complete is not False) and not agent_steps


def remove_decide_completed_edge(graph: Any, org_id: str, *,
                                 reason: str, at: str | None = None) -> bool:
    """#3912 AUDITED EXCEPTION — delete an unearned `decide-completed` edge.

    `COMPLETED_STEP` edges are first-write-wins: the normal state machine has
    NO removal path, by design. This is its single sanctioned use. It also
    prunes the OnboardingStep node when the edge was its last referrer, and
    stamps the removal on the OnboardingState node so the repair is
    INSPECTABLE (a later reader can tell a repaired org from one that simply
    never reached the step).

    Only `decide-completed` is removable — the #3912 defect — never an
    arbitrary step. Returns True when an edge was actually deleted.

    ORDER MATTERS: the removal stamp is written BEFORE the edge is deleted.
    Every `_run` is a separate autocommitted round trip, so the stamp is the
    write-ahead intent — if the process dies after the delete, the stamp is
    already there and (a) ``find_false_decide_completion`` still sees the node
    as a repair target, and (b) the retry finishes the status regression.
    Stamping last would leave a node with no edge, no stamp and
    ``status: complete`` — invisible to the guard and permanently false.
    """
    at = at or _utcnow_iso()
    with _org_lock(org_id):
        res = _run(graph,
                   f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}})"
                   f"-[e:{COMPLETED_STEP_EDGE}]->"
                   f"(s:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: 'decide-completed'}) "
                   "RETURN count(e)",
                   {"org_id": org_id})
        removed = bool(res.result_set and res.result_set[0][0])
        if not removed:
            return False
        # Write-ahead intent BEFORE the destructive write.
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
             f"SET n.{DECIDE_COMPLETED_REMOVED_AT} = $at, "
             "    n.decide_completed_removed_reason = $reason",
             {"org_id": org_id, "at": at, "reason": reason})
        _run(graph,
             f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}})"
             f"-[e:{COMPLETED_STEP_EDGE}]->"
             f"(s:{ONBOARDING_STEP_LABEL} "
             "{org_id: $org_id, step_id: 'decide-completed'}) "
             "DELETE e",
             {"org_id": org_id})
        _prune_orphan_decide_step(graph, org_id)
    return True


def count_stamped_repairs(graph: Any, org_id: str | None = None, *,
                          newer_than: str | None = None) -> int:
    """COMPLETED #3912 onboarding repairs in a graph — one per repaired org.

    A repair is counted when BOTH hold for an OnboardingState node in the
    graph (scoped to ``org_id`` when given):

    1. it carries the write-ahead repair stamp
       (``DECIDE_COMPLETED_REMOVED_AT``); and
    2. its ``decide-completed`` step node is GONE — the repair's destructive
       act has actually landed.

    (2) is not decoration: ``remove_decide_completed_edge`` writes the stamp
    BEFORE the DELETE, and the delete and the orphan prune are separate round
    trips, so a crash between them leaves a stamped node whose step node is
    STILL PRESENT. Such a stamp removed nothing and must not account for a
    label drop.

    ``remove_decide_completed_edge`` stamps ``decide_completed_removed_at`` on
    the OnboardingState node (write-ahead of the DELETE) precisely so a later
    reader can tell a repaired org from one that simply never reached the
    step. The DR per-label drift guard (#661) is that later reader and could
    not tell them apart (#8660): it compares per-label node counts across
    sweeps, so a deliberate, stamped `decide-completed` `OnboardingStep`
    removal read as DATA_LOSS_CANDIDATE — which deletes the just-uploaded
    archive and, because the guard returns before the baseline write, re-fires
    on every subsequent sweep.

    ``org_id`` restricts the read to one org's node (the same key the repair
    writer matches on); ``None`` counts every completed repair in the graph.

    The count is COMPLETED repairs, not repair EVENTS: a re-stamp overwrites
    and a repaired org contributes one, so it is a LOWER bound on how many
    repairs ever ran. It is an UPPER bound (a CEILING) on the label delta a
    repair window may explain: ``_prune_orphan_decide_step`` deletes only nodes
    matching ``step_id: 'decide-completed'``, and that node is ``MERGE``d
    uniquely per org, so a counted repair removed AT MOST one node — and an org
    whose node is absent for some less benign reason is counted too. A caller
    must therefore never explain a drop LARGER than this count; a drop within
    it is treated as the repair's own removal (the residual below).

    ``newer_than`` restricts the count to stamps STRICTLY after an ISO
    timestamp. It exists for ONE caller: the DR drift guard's window on a
    baseline written before the completed-repair count was recorded (see
    ``_COMPLETED_REPAIRS_KEY`` in `tortoise.backup_sweep`) — where the stamp
    time is the only available reference. An unparseable ``newer_than`` counts
    NOTHING (fail-closed: an unbounded window must not explain a drop), and a
    stamp whose own timestamp will not parse is skipped for the same reason.

    DELIBERATE LIMITATION — the attribution is LABEL-level. The sweep's
    baseline is a per-label CENSUS, not a node-identity set, so within the ONE
    sweep that absorbs a repair's drop, a coincident loss of a DIFFERENT
    `OnboardingStep` node on an already-repaired org is indistinguishable from
    the repair's own removal. Across sweeps there is no free pass: a caller
    that windows on the DELTA of this count (see
    `tortoise/backup_sweep.py::_explain_repair_stamped_breaches`) stops
    explaining the moment the baseline records the repair. That residual is
    documented for the operator (docs/ops/registry-backup-dr.md); removing it
    needs a baseline schema change (per-step identities), not another query
    here.

    Raises on a graph failure — the caller decides what an unreadable stamp
    means, and for the drift guard it means the drop is NOT explained
    (fail-closed toward firing).
    """
    if org_id is None:
        res = _run(graph,
                   f"MATCH (n:{ONBOARDING_NODE_LABEL}) "
                   f"WHERE n.{DECIDE_COMPLETED_REMOVED_AT} IS NOT NULL "
                   f"OPTIONAL MATCH (s:{ONBOARDING_STEP_LABEL} "
                   "{org_id: n.org_id, step_id: 'decide-completed'}) "
                   "WITH n, count(s) AS refs WHERE refs = 0 "
                   f"RETURN n.{DECIDE_COMPLETED_REMOVED_AT}")
    else:
        res = _run(graph,
                   f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   f"WHERE n.{DECIDE_COMPLETED_REMOVED_AT} IS NOT NULL "
                   f"OPTIONAL MATCH (s:{ONBOARDING_STEP_LABEL} "
                   "{org_id: $org_id, step_id: 'decide-completed'}) "
                   "WITH n, count(s) AS refs WHERE refs = 0 "
                   f"RETURN n.{DECIDE_COMPLETED_REMOVED_AT}",
                   {"org_id": org_id})
    stamps = [row[0] for row in res.result_set if row and row[0]]
    if newer_than is None:
        return len(stamps)
    cutoff = _iso_utc(newer_than)
    if cutoff is None:
        return 0
    return sum(1 for raw in stamps
               if (ts := _iso_utc(raw)) is not None and ts > cutoff)


def regress_status(graph: Any, org_id: str, *, reason: str,
                   at: str | None = None,
                   to: str = STATUS_ACTIVE) -> bool:
    """#3912 AUDITED EXCEPTION — move a server-owned status BACKWARDS.

    `write_status` is MONOTONIC by design: a grandfathered/first-FLOW-write
    org is never re-onboarded, so `complete` never regresses. A status that
    was earned by a FALSE edge, though, is not a completion at all — leaving
    it stands the served verdict false even after the edge is removed
    (`resolve_wire_completion` returns True on `status == complete` alone).

    This is the single sanctioned regression path. It is reachable ONLY for a
    node a repair has already stamped (``decide_completed_removed_at`` must be
    set), so it cannot be used as a free-standing status reset, and it only
    ever moves `complete → active` (the `WHERE` clause makes a second call a
    no-op). Returns True when the status actually moved.
    """
    if to != STATUS_ACTIVE:
        raise ValueError("regress_status may only target 'active'")
    at = at or _utcnow_iso()
    with _org_lock(org_id):
        res = _run(graph,
                   f"MATCH (n:{ONBOARDING_NODE_LABEL} {{org_id: $org_id}}) "
                   "WHERE n.status = $complete "
                   f"  AND n.{DECIDE_COMPLETED_REMOVED_AT} IS NOT NULL "
                   "SET n.status = $to, "
                   "    n.status_regressed_at = $at, "
                   "    n.status_regressed_from = $complete, "
                   "    n.status_regressed_reason = $reason "
                   "RETURN n.status",
                   {"org_id": org_id, "to": to, "complete": STATUS_COMPLETE,
                    "at": at, "reason": reason})
        return bool(res.result_set)


def repair_false_decide_completion(graph: Any, org_id: str, *, apply: bool = False,
                                   at: str | None = None,
                                   legacy_complete: bool | None = None,
                                   reason: str = REPAIR_REASON_FALSE_DECIDE,
                                   ) -> dict[str, Any]:
    """#3912 — the ONE remediation entry point for a single org graph.

    Re-runs the falseness test itself and REFUSES anything that is not
    ``false`` (a true completion, an absent node, a missing edge), so a
    caller cannot repair by request. ``apply=False`` (the default) is a
    read-only dry run. Returns the finding + the action taken.

    THE STATUS IS REGRESSED ONLY WHEN THE ORG IS NO LONGER COMPLETE WITHOUT
    THE EDGE. `decide-completed` is required by the SELF gate but NOT by the
    reduced gates — the compact and (post-#3913) build gates are both
    `{harness-connected, first-points-filed}` — and the pre-#3784 writer filed
    the edge on EVERY org, so a legitimately complete compact/build org can
    carry a spurious decide edge. Removing that edge is correct; regressing
    its status is not. After the removal the
    canonical fork-aware gate (and the legacy grandfathered branch — see
    ``_legacy_grandfathered``) is re-evaluated, and the status is left alone
    when either still grants completion. A half-repaired node (edge gone,
    status still complete) is reported ``false`` by
    ``find_false_decide_completion``, so re-running finishes it.

    ``legacy_complete`` is the jsonb mirror (`hosted_api._get_onboarding_state`)
    when the caller can read it; ``None`` = unknown = fail-closed.

    A graph read that raises propagates: an unconfirmable org is never
    reported as repaired.
    """
    finding = find_false_decide_completion(
        graph, org_id, legacy_complete=legacy_complete)
    if finding["verdict"] != "false":
        return {**finding, "action": f"skipped-{finding['verdict']}"}
    if not apply:
        return {**finding, "action": "would-repair"}
    removed = False
    if finding["has_decide_edge"]:
        removed = remove_decide_completed_edge(graph, org_id, reason=reason,
                                               at=at)
    node_after = read_onboarding_node(graph, org_id)
    steps_after = completed_steps(graph, org_id) if node_after else []
    _prune_orphan_decide_step(graph, org_id)  # finish an interrupted prune
    gate_ok = node_after is not None and _gate_satisfied(node_after, steps_after)
    still_complete = bool(
        gate_ok or _legacy_grandfathered(legacy_complete, steps_after)
        or (node_after is not None
            and _compact_unknown(node_after, steps_after)))
    regressed = False if still_complete else regress_status(
        graph, org_id, reason=reason, at=at)
    return {**finding, "action": "repaired", "edge_removed": removed,
            "status_regressed": regressed,
            "still_complete_without_the_edge": still_complete}
