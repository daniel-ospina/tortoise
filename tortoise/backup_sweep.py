"""Backup sweep — enumerate orgs and back up each org's knowledge GRAPHS
(default + custom, #2313).

The sweep is the driver's core action. It is decoupled from the alert store:
conditions that need an operator's attention (size-guard abort, data-loss
candidate, P0-guard failure, org-universe shrink) are RETURNED as incidents;
the caller (the internal endpoint, Task 7) routes them to the alert store.

Org enumeration is the seam for the #669 control-plane migration: the
source is an adapter exposing ``query()`` — the FalkorDB registry graph
handle (``registry_control_plane``, pre-#669) or the Supabase control plane
(``teams`` table, post-#669). The dialect is auto-detected; a CI fake
(``tests.fake_control_plane.FakeControlPlane``) implements the same
interface so the #596 suite runs with zero network. Fail-closed: an
enumeration failure is NEVER classified as the chronic NO_ORGS state.

Per-graph protection (all guards from the reviewed plan; each guard is
per-GRAPH — state, dumps, and retention are graph-scoped, #2313):
- Size guard: refuse staging on disk exhaustion or a configured byte limit.
- P0 guard: ``manifest.graph_name`` must equal the seam-derived graph name
  (``org_{id}`` from the registry, ``teams.graph_name`` post-#669 —
  independent of the dump projection) AND ``node_count >= 1`` — a backup
  of the wrong/empty graph never stands; the just-uploaded objects are deleted.
- Empty-content transition guard: DATA_LOSS_CANDIDATE fires only on a
  transition (>0 → 0 nodes, or >50% drop vs the org's prior persisted count);
  steady-0 is a signal, not an incident. On fire, state.json is NOT written.
- Label-level drift guard (#661): per-label node-count checks with
  absolute-count-aware thresholds — a <50% wipe of a low-count label
  (e.g. Invitation) that passes the overall >50% guard still fires
  DATA_LOSS_CANDIDATE. An audited onboarding repair is ATTRIBUTED first
  (#8660): a drop on the ``OnboardingStep`` label up to the number of repairs
  that have COMPLETED since the baseline (a count window — the `decide-completed`
  step node gone, recorded as `completed_repairs` in the state) is reported as
  EXPLAINED — the just-uploaded archive is kept and the baseline advances, which
  closes the window — never as a data-loss candidate (and never via a skip list,
  which would blind the guard to a real wipe).
  A breach on a LABEL-WIDE bookkeeping label (`_EXPORT_SKIP_LABELS`: `EpMeta` /
  `GraphEventMeta` / `TeamMeta`) is MIGRATED instead (#12136): the counting
  predicate excludes any node carrying such a label, so a legacy baseline's
  `n → 0` for it is an artefact of that baseline's definition — provable from the
  current predicate with no node read — and the archive is kept while the
  baseline advances. ⚠️ THE PROOF HAS A PREMISE, and this docstring states it
  rather than implying it (#12136 review round 5): what the predicate proves is
  that the label is not counted NOW. Concluding that the baseline PREDATES
  #8595 additionally requires `_EXPORT_SKIP_LABELS` to have been unchanged
  since — true of every baseline that exists today (`{GraphEventMeta,
  TeamMeta}` from #302, `EpMeta` from #1625, both long before #8595), and NOT
  guaranteed forever: a FUTURE addition to the skip set is invisible to an
  UNSTAMPED baseline (no provenance ⇒ `definition_changed` is False by
  construction), so a real drop on the newly-skipped label would be migrated
  instead of fired — the fail-open direction this guard exists to prevent.
  A STAMPED baseline is protected by `label_drift_provenance_changed`; an
  unstamped one is not, and the unstamped population INCLUDES — and is not
  limited to — the currently-firing graphs (empty_skipped and `status: error`
  runs also return before the state write, and an unswept graph keeps its
  baseline): so when a label is added to `_EXPORT_SKIP_LABELS`, re-baseline
  every graph whose baseline predates this field, not only the firing ones. A MIXED
  label (`Meta`) is NOT migrated: it may have been real content. Every accepted
  baseline also records `label_counts_provenance` (census query + predicate +
  skip sets + digest), so a FUTURE definition change reads as a definition
  change — the sweep keeps the archive, reports
  `label_drift_provenance_changed`, and re-establishes the baseline — instead of
  as an unprovable per-label loss. Two limits: the check sits INSIDE the breach
  branch (a definition change that breaches nothing reports nothing, which is
  correct — nothing was accused), and a drop landing in the re-establishment
  sweep is baked into the new baseline, so it survives only in THAT sweep's
  response (`label_drift_provenance_changed.label_breaches`), never in
  `/status`; firing there would re-fire and archive-delete forever. Narrowing
  that is #14956.
  Triage and disposition for the kind: the
  ``DATA_LOSS_CANDIDATE`` row of docs/ops/registry-backup-dr.md. Which field
  to read there follows the TRIGGER: this per-label path emits both
  ``overall_drop_pct`` and ``label_breaches``, while the overall >50% / >0 → 0
  paths emit ``drop_pct`` and no ``label_breaches`` key at all — so a detail
  carrying ``label_breaches`` is a label-path incident whatever its headline
  percentage, and one without that key is not. Both overall triggers DO
  consult the stamp for DIAGNOSIS (#14951), without weakening the guard: when
  the baseline's definition digest differs from this sweep's, the fire is
  kept (the total-wipe line stays absolute; there is no reprieve to launder a
  coincident real wipe into the baseline) and its detail carries
  ``definition_changed: {baseline, now}`` so an operator can tell a
  definition-change drop from real loss without reading the app log. An
  unstamped baseline (or a matching digest) carries no such key.
- Enumeration-delta guard: a prior org count > 0 → 0 fires an incident (a
  wiped enumeration source must not degrade silently to chronic NO_ORGS).
- Per-org serialization via the caller's lock factory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable  # noqa: UP035

from .backup_config import BackupConfig
from .backup_ledger import BACKUP_OBJECT_SUFFIXES, LEDGER_SUFFIX, MANIFEST_SUFFIX, object_digest
from .graph_storage import (
    _failed_reading,
    _is_missing_graph_reading,
    _zero_reading,
    _zero_substitution_logged,
    combine_graph_storage_readings,
    measure_projection_storage,
    record_graph_storage,
)  # #5331 metering ledger
from .hosted_backup import (
    _CONTENT_NODE_PREDICATE,
    BackupSizeExceeded,
    _copy_dump,
    _delete_backup_objects,
    _is_supabase_source,
    count_data_nodes,
    create_backup,
    mirror_backup,
    prune_backups,
    source_dialect,
)
from .incident_kinds import (
    KIND_DATA_LOSS_CANDIDATE,
    KIND_ENUM_DELTA,
    KIND_GRAPH_NAME_RESOLUTION_FAIL,
    KIND_NO_ELIGIBLE_TEAMS,
    KIND_P0_GUARD_FAIL,
    KIND_SIZE_GUARD_ABORT,
)
from .onboarding.state import ONBOARDING_STEP_LABEL, count_stamped_repairs
from .retention import RESTORE_WINDOW_DAYS  # #4179 single window authority
from .retry import call_with_predicate, is_dead_reader, is_instance_unavailable

# #2562 (re-audit P3): the sweep/purge per-org acquisitions are TIMED too
# — a stuck holder (a restore whose locked body wedged) must not block that
# org's pass forever. Same horizon as the restore wait (#2470).
_ORG_LOCK_TIMEOUT_S = 300


def _org_lock_ctx(lock_for: Callable[[str], Any] | None, org_id: str):
    """#2562: acquire the per-org lock for a sweep/purge with a TIMEOUT.
    Returns (ctx, acquired). A lock held past the horizon skips the org
    (the caller records an error and moves on — never wedges the pass); a
    timeout never leaves the lock held. lock_for may also return a
    contextmanager (legacy seam) — used as-is, untimed."""
    if lock_for is None:
        return nullcontext(), True
    lock = lock_for(org_id)
    # Duck-type: threading.Lock is a factory function (not a type) on
    # Python < 3.13, so isinstance is unusable — a lock-shaped object
    # (acquire/release) gets the timed path; anything else (a
    # contextmanager seam) is used as-is, untimed.
    if not (hasattr(lock, "acquire") and hasattr(lock, "release")):
        return lock, True
    got = lock.acquire(timeout=_ORG_LOCK_TIMEOUT_S)
    if not got:
        return nullcontext(), False

    class _ReleaseOnExit:
        def __enter__(self):
            return lock

        def __exit__(self, *_exc):
            lock.release()
            return False

    return _ReleaseOnExit(), True


logger = logging.getLogger(__name__)

OPS_STATE_KEY = "ops/state.json"
_TEAM_STATE_PREFIX = "ops/teams/"

# ── Enumeration COLLAPSE guard (#8040) ─────────────────────────────────────
# `KIND_ENUM_DELTA` used to fire ONLY on the `previous > 0 → now == 0` edge, so
# a census that lost most of its orgs in one run was SILENT. Measured on #8040
# (the two adjacent `registry-backup-cron` runs that bracket the event):
#
#   run 46306110535  2026-11-29T20:22Z  last_team_count=112  attempted=115
#   run 46311765263  2026-11-29T21:22Z  last_team_count= 25  attempted= 28
#
# 87 orgs — and every graph under them — left the DR surface between two hourly
# runs. No incident was filed: the count never passed through 0, so the only
# guard over this population never looked. Their R2 prefixes then aged past the
# driver's 90m bound and POOL_STALE (#8040) has read 70+ ever since, while the
# cause (a population collapse) was invisible in every alert channel.
#
# The ZERO case is only the degenerate end of the collapse class. The guard
# below is LEVEL-triggered against a monotone high-water mark (not the previous
# run's count), because the state write updates `last_team_count` every run: an
# edge-triggered test would fire once, be reset by its own run's write, and —
# `sweep_resolutions` clears `ENUM_DELTA` on the next conclusive run that does
# not emit it — close itself an hour later while the orgs are still gone.
_ENUM_COLLAPSE_RATIO = 0.5
#: Ops-state key holding the census HIGH-WATERMARK (the largest enumerated
#: population ever observed). Monotone: a collapse must not lower it, or the
#: guard would re-baseline itself into silence — the same self-erasing shape
#: `_noop_ops_state` documents for the roll-up fields.
_CENSUS_PEAK_KEY = "census_peak"
#: The smallest high-water mark the RATIO guard is willing to judge. Below it the
#: ratio alone would page on one org's tier change (3 -> 1 is 67%), and a tiny
#: fleet keeps its per-org `[DR] STALE` / POOL_STALE coverage, which is the
#: compensating control — the COLLAPSE alert is about a population large enough
#: that losing half of it is a fleet event rather than one customer leaving.
#:
#: ⛔ DIRECTION — this floor makes the census guard fire LESS at low counts, and
#: that is the OPPOSITE direction from the per-label `#661` floor below, which
#: makes ITS guard fire MORE at low counts ("small labels use a stricter guard
#: so a <50% wipe of a low-count label ... can't hide behind the overall ratio").
#: The two are not the same convention: the label floor exists because a RATIO
#: misses small wipes (silence), this floor because a ratio OVER-fires on tiny
#: populations (noise). Both are "absolute count matters at low counts"; only the
#: label one trades toward alerting. Direction is stated because a later reader
#: will otherwise infer consistency from the shared phrase and get it wrong.
_ENUM_COLLAPSE_MIN_PEAK = 10
#: Which population the high-water mark was read from: the DIALECT plus the
#: enumerator predicate, e.g. `registry:enumerate_orgs[all control-plane teams]`
#: (`_census_source`). Two populations are not comparable, so a peak recorded
#: under one and compared against the other is a definition change masquerading
#: as a collapse:
#: 
#: * the PREDICATE — `BACKUP_TEAM_SWEEP_ENABLED` selects
#:   `enumerate_eligible_orgs` (Builder-only) or `enumerate_orgs` (all), so
#:   enabling the Builder filter on the production fleet (112 all-orgs -> 28
#:   eligible) would read as a 75% "collapse" on the first run after the toggle;
#: * the DIALECT — both enumerators are dialect-branched (`enumerate_orgs`
#:   reads the `organizations` table through a Supabase source, or
#:   `MATCH (t:Team) RETURN t.id` through the graph — ⛔ no line numbers on
#:   purpose: a reference with one drifted inside this very PR), and a
#:   wrong-dialect read is already a first-class hazard here
#:   (`_refuse_wrong_dialect`, the #2823 class that hid for 31 days), so a flip
#:   that enumerates a subset must not read as a collapse.
#: 
#: ⚠️ THIRD RESIDUAL, recorded rather than defended against (it fails toward
#: ALERTING, never toward silence): on a state file with NO stamp — every
#: pre-#8040 deployment, i.e. the deploy day, and an unstamped rollback — the
#: peak may come from `last_team_count`, which some EARLIER run wrote under
#: whatever definition IT used, and this run then stamps it with its own. A
#: definition change in that same window therefore pages one FALSE collapse
#: whose `previous` is a foreign-definition count (112 all-orgs read against 28
#: eligible). ⛔ It does NOT re-seed itself away: that run persists
#: `max(peak, current)` — still the FOREIGN peak — stamped with its own
#: definition, so the next run finds a matching stamp, skips the re-seed, and
#: fires again. The false collapse is therefore LEVEL-triggered against the
#: foreign peak and re-emits on every run until the population is more than half
#: of it, or an operator accepts the smaller population with
#: `TORTOISE_SUPPRESS_ENUM_DELTA=1`. It still never HIDES a real collapse (the
#: direction is toward alerting), which is why it stays a recorded residual
#: instead of a `legacy:unstamped` token: the token would cost one census-BLIND
#: run on exactly the deploy day the guard is being introduced.
#: 
#: Same lesson #12136 recorded for the per-label baseline, whose
#: `label_counts_provenance` carries the query/predicate digest for exactly this
#: reason — here the definition is two short literals, so the NAME is enough.
_CENSUS_PEAK_SOURCE_KEY = "census_peak_source"

# ── Per-label DATA_LOSS thresholds (#661) ───────────────────────────────────
# Absolute-count-aware: small labels use a stricter guard so a <50% wipe of a
# low-count label (e.g. 3 → 1 Invitation nodes = 67% drop, 5 Invitation nodes
# on a 500-node graph) can't hide behind the overall node-count ratio.
#
# Configuration (env-driven, sensible defaults):
#   REGISTRY_LABEL_FLOOR (default 10): labels with fewer than this many nodes
#       use the absolute floor — ANY drop fires DATA_LOSS_CANDIDATE.
#   REGISTRY_LABEL_DRIFT_PCT (default 40): labels at or above the floor use
#       this relative threshold (a drop >= this % fires).


def _label_drift_floor() -> int:
    raw = os.environ.get("REGISTRY_LABEL_FLOOR", "10").strip()
    try:
        return int(raw)
    except ValueError:
        return 10


def _label_drift_pct() -> float:
    raw = os.environ.get("REGISTRY_LABEL_DRIFT_PCT", "40").strip()
    try:
        return float(raw) / 100.0
    except ValueError:
        return 0.4


def _enum_delta_suppressed() -> bool:
    """#669 flip window (P3-4, #771): suppression flag for ENUM_DELTA.

    At the flip the FalkorDB control-plane registry is deleted while Supabase
    (still empty at zero data) becomes the enumeration source — the org
    universe legitimately drops to 0, and the enumeration-delta guard would
    otherwise file a spurious incident ("wiped enumeration source"). The
    operator sets ``TORTOISE_SUPPRESS_ENUM_DELTA=1`` for the flip window
    ONLY (the pre-deploy gate asserts BOTH stores are empty, so suppressing
    during the flip cannot hide a real wipe); it must be unset after
    post-flip verification (#766) so the guard's protection is restored.
    """
    return os.environ.get("TORTOISE_SUPPRESS_ENUM_DELTA", "").strip().lower() in (
        "1", "true", "yes")


def _int_field_usable(value: Any) -> bool:
    """Whether a numeric roll-up field is absent or a usable NON-NEGATIVE int.

    #8040 (review R6-P3): `_census_peak`/`prev_team_count` COERCE a bad value to
    0 so the sweep survives it — but coercion alone is SILENCE, and silence here
    is the damage the corrupt-object arm exists to prevent: a roll-up carrying
    `{"census_peak": "112abc", "last_team_count": 25}` reads as a peak of 25,
    files nothing, and PERSISTS 25 as the new monotone mark, so the real 112 is
    gone and a later collapse is measured against the wrong bar. `None`/absent is
    a legitimate "no baseline yet"; anything else that will not `int()` is a
    finding, reported the way corruption is reported. A NEGATIVE count is
    unusable too — every reader clamps with `max(0, …)`.
    """
    if value is None or value == "":
        return True
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return False
    # ⛔ A COUNT is never negative, and `_census_peak`/`prev_team_count` both
    # clamp with `max(0, int(...))` — so a negative value reads as 0 to every
    # consumer. Grading it "usable" here left exactly the silent re-seed this
    # predicate exists to make loud: `{"census_peak": -5}` set no flag, logged
    # nothing, seeded `peak = 0`, and the next real run persisted the collapsed
    # population as the new monotone mark.
    return parsed >= 0


def _census_peak(ops_state: Any) -> int:
    """The persisted census high-watermark, or 0 when absent/unreadable.

    Unreadable is 0, i.e. the guard falls back to the previous run's count —
    never a fabricated peak that would page on a fresh ops state. ⛔ That
    fallback is NOT self-healing on its own: the run then WRITES the peak it
    computed, so a corrupt roll-up would re-seed the watermark from today's
    population and disarm the guard permanently. The caller takes that from
    `_read_ops_state_probed`'s second return value and reports it (warning + a
    flag on the run result) rather than letting it pass. A storage FAULT is not
    this case at all — it propagates (`503 Sweep failed`) and nothing is written,
    so the peak survives.
    """
    if not isinstance(ops_state, dict):
        return 0
    try:
        return max(0, int(ops_state.get(_CENSUS_PEAK_KEY) or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


#: The DECLARED population definition, spelled out. It is not decoration: the
#: stamp exists so a run whose definition differs re-seeds the watermark instead
#: of reading a definition change as a collapse, and a definition is
#: `enumerator + predicate`. Kept as a literal beside `enumerate_eligible_orgs`
#: deliberately — ⚠️ RESIDUAL: a future edit to the FILTER below does not change
#: this string, so changing the predicate without changing it here leaves the
#: old stamp in place and the change reads as a collapse. The per-label twin
#: (`_label_counts_provenance`) digests its query+predicate for exactly that
#: reason; here the predicate is a two-clause constant on this line, so the
#: digest would only be a hash of what is written a few lines away, and a
#: reader comparing the two can see the drift directly.
_CENSUS_POPULATIONS: dict[str, str] = {
    "eligible": "enumerate_eligible_orgs[tier!=free AND backup_enabled]",
    "all": "enumerate_orgs[all control-plane teams]",
}


def _census_source(config: BackupConfig, source: str = "") -> str:
    """The population definition stamp for THIS run (`<dialect>:<predicate>`).

    ⛔ THE DIALECT IS PART OF THE DEFINITION, not decoration. Both enumerators
    are dialect-branched (`enumerate_orgs` reads the `organizations` table
    through a Supabase source, or `MATCH (t:Team)` through the graph — no line
    numbers, they drift), so a dialect flip reads a DIFFERENT population from
    the same predicate — and this module already treats that as a first-class
    hazard
    (`_refuse_wrong_dialect`: a wrong-dialect read is otherwise
    indistinguishable from an empty deployment, the #2823 class that hid for 31
    days). Stamping only the predicate would leave exactly that flip reading as
    a collapse, and an operator ACCEPT would then permanently lower the
    watermark — the failure the stamp exists to prevent, for the one input this
    repo has actually been burned by.

    ⚠️ SECOND RESIDUAL: a PRE-#8040 writer (`_noop_ops_state`'s old fixed key
    set, i.e. a rollback or a mixed fleet during the rollout) drops
    `census_peak` from the roll-up with no warning, and the guard then falls back
    to `last_team_count` — the edge semantics it exists to replace. Self-limiting
    (one write by an old binary per rollback) and it fails toward silence for one
    run, so it is recorded rather than defended against.
    """
    predicate = _CENSUS_POPULATIONS["eligible" if config.org_sweep_enabled else "all"]
    return f"{source}:{predicate}" if source else predicate


def _read_ops_state_probed(storage) -> tuple[dict[str, Any], bool]:
    """`(parsed roll-up, present_but_unparsable)` from ONE download.

    :func:`read_ops_state` collapses every unreadable shape to `{}`, so without
    this probe a truncated roll-up silently re-seeds the census high-water mark
    from the CURRENT population — disarming the collapse guard for good with no
    warning (measured: a truncated object carrying `last_team_count: 112` read
    back and persisted as `census_peak: 1`). Same rule the module already applies
    to a baseline `state.json` (`_state_object_present_but_unparsable`): absent
    is silence, present-but-corrupt is a finding.

    ⛔ ONE READ, not two. The verdict and the values it describes must come from
    the SAME bytes: `_drop_purged_graphs_from_ops_state` and
    `_noop_ops_state_write` both rewrite this object, so a second download can
    see a different generation — in one direction that fabricates a corruption
    warning about a healthy state, in the other it misses one entirely and the
    run silently writes today's population as the own new watermark.

    ⛔ ONLY `KeyError` IS "ABSENT". A storage FAULT must propagate, exactly as it
    did through :func:`read_ops_state` before this probe existed (`_read_json`
    catches `(KeyError, ValueError)` and nothing else, and
    `R2Storage.download` normalizes a missing object to `KeyError` while raising
    `RuntimeError` for every other failure). Folding a fault into "absent" would
    hand the caller `({}, False)` — indistinguishable from a first-ever run — and
    this run then WRITES today's population as `census_peak`, silently lowering
    the "monotone" high-water mark and disarming the collapse guard for good with
    no warning and no run-result field (measured: a `RuntimeError` from
    `storage.download` read back as `census_peak: 1`). That is the very
    self-erasing shape the probe was added to prevent, so a fault is NOT
    corruption and NOT absence: it stays the pre-existing `503 Sweep failed`
    path, where nothing is written. The asymmetry proves the old fold was wrong —
    `_noop_ops_state_write` re-reads this object under the lock, so on a 0-org
    hour the same fault already RAISED while the probed read had returned `{}`.
    ⛔ No line number on purpose: this reference said `(:307)`, which had drifted
    to an unrelated `def` (the repo has paid for line-ref drift more than once),
    and the symbol name is what a reader greps.
    """
    try:
        raw = storage.download(OPS_STATE_KEY)
    except KeyError:
        return {}, False       # no roll-up yet — legitimately silent
    unparsable = _object_is_unparsable(raw)
    if unparsable:
        return {}, True
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):  # unreachable after the probe, kept total
        return {}, True
    return (parsed if isinstance(parsed, dict) else {}), False


def _enumeration_collapse(peak: int, current: int) -> dict[str, Any] | None:
    """The `ENUM_DELTA` detail for a MATERIAL census collapse, else None.

    "Material" is HALF OR MORE of the high-water mark gone, i.e. half or less of
    it remaining — the boundary is INCLUSIVE on the collapse side
    (``current <= peak * _ENUM_COLLAPSE_RATIO`` fires), and that is the opposite
    side from the sibling overall-loss arm (``node_count < prev_node_count * 0.5``
    does NOT fire at exactly half). The asymmetry is deliberate and is stated
    everywhere the bound appears: half a fleet is never churn, and the guard's
    direction is the SAFE one — filing a false collapse pages an operator, while
    missing a real one silently drops customers out of backup coverage for days
    (#8040).

    Two bounds, not one. ``_ENUM_COLLAPSE_MIN_PEAK`` keeps the ratio from paging
    on tiny fleets, where one org's tier change is a 50% "collapse" (see that
    constant's comment: the per-label guard is absolute-count-aware for the same
    reason, and per-org POOL_STALE remains the coverage signal there).

    ``peak`` is the monotone high-water mark, NOT the previous run's count, so
    the condition persists until the population recovers or an operator ACCEPTS
    the new size by setting ``TORTOISE_SUPPRESS_ENUM_DELTA=1`` for one run
    (which re-baselines the watermark — see `run_backup_sweep`). ``current == 0``
    is owned by the pre-existing no-orgs arm — it has its own status
    (``no_teams``/``no_eligible_teams``) and must not be reported twice.
    """
    if peak < _ENUM_COLLAPSE_MIN_PEAK or current <= 0:
        return None
    if current > peak * _ENUM_COLLAPSE_RATIO:
        return None
    return {
        "previous": peak,
        "now": current,
        "drop_pct": round((1.0 - (current / peak)) * 100.0, 1),
        "mechanism": (
            "the enumerated DR population collapsed — most of the orgs this "
            "sweep used to back up are no longer enumerated, so their graphs "
            "are NOT being backed up this run (their existing archives only "
            "age). This is not the same condition as a few teams churning: "
            "check the control-plane read (row cap / dialect / filter) and "
            "whether orgs were deliberately deleted. If the smaller "
            "population is CORRECT, ACCEPT it by setting "
            "TORTOISE_SUPPRESS_ENUM_DELTA=1 for one sweep run: that run "
            "re-baselines the high-water mark to the smaller population and "
            "files nothing. Do not leave the flag set — while it is set a "
            "real wipe is suppressed. Otherwise this incident stays open by "
            "design."),
    }


#: The change feed's label. Spelled once: the cutover's transition guard below
#: and the census it is compared against must name the same label.
_GRAPH_EVENT_LABEL = "GraphEvent"


def _graph_events_retired_by_cutover(
        prev_counts: dict[str, int] | None,
        current_counts: dict[str, int] | None,
        *, census_ok: bool = False) -> int:
    """How many ``:GraphEvent`` nodes the ``record_only`` cutover DELIBERATELY removed.

    #13094 PR 1 / #13094 P0 hazard 2. Stripping the change feed removes 42–61% of
    a graph's total nodes and 100% of ``:GraphEvent`` — which trips BOTH of this
    module's loss guards (the >50% total drop and the per-label drift floor) and
    makes the sweep DELETE a perfectly good backup as a
    ``KIND_DATA_LOSS_CANDIDATE``. That is a false accusation on the one night the
    graph legitimately shrank, and it destroys the archive that would prove it.

    So the transition is EXEMPTED — but only on the exact shape the cutover
    produces, never on a suspected one:

    * this process is on the ``record_only`` rung (the operator's own declaration
      that the feed's home moved — nothing is inferred from the counts), AND
    * the baseline recorded ``:GraphEvent`` nodes, AND
    * this sweep sees NONE of them, AND
    * the emptiness is MEASURED, not a failed count (``census_ok``).

    ⛔ ``census_ok`` IS THE CALLER'S, BECAUSE ``{}`` IS AMBIGUOUS (review P2): an
    empty dict is what a graph with no counted labels AND a count query that
    raised both look like here. The caller holds the distinction — it caught (or
    did not catch) the exception — so this function refuses to guess it. The
    fail-closed reading is the DEFAULT (``census_ok=False``): a census nobody
    proved must never blank a loss guard for every label. ⚠️ A successful
    all-``:GraphEvent`` census now reaches ``census_ok=True`` and the exemption
    fires, which is the `drop_pct: 100` false accusation this guard exists to
    avoid.

    ⛔ THE EXEMPTION IS SCOPED TO ONE LABEL. It subtracts ``:GraphEvent`` and
    removes ``:GraphEvent`` from the per-label breaches; ``Point``, ``Object``,
    ``Subject`` and every other label keep the guards they had. A genuine wipe of
    ``Point`` in the same sweep as a cutover still fires.

    Returns the baseline's ``:GraphEvent`` count when all four hold, else 0.
    """
    prev_n = int((prev_counts or {}).get(_GRAPH_EVENT_LABEL, 0) or 0)
    now_n = int((current_counts or {}).get(_GRAPH_EVENT_LABEL, 0) or 0)
    if prev_n <= 0 or now_n > 0:
        return 0
    if not current_counts and not census_ok:
        return 0
    try:
        from tortoise.event_record import is_record_only

        if not is_record_only():
            return 0
    except Exception:  # noqa: BLE001, RUF100 - an unreadable rung is NOT a licence
        return 0
    return prev_n


def _check_per_label_drift(
    *,
    prev_counts: dict[str, int],
    current_counts: dict[str, int],
    floor: int | None = None,
    drift_pct: float | None = None,
) -> dict[str, dict[str, int]] | None:
    """Check per-label node-count drift against absolute-count-aware thresholds.

    Returns a dict of label→{previous, now, drop_pct} for every label that
    breached its threshold, or None if all labels are within bounds.

    Guards (applied per-label):
      - prev count < floor: ANY drop fires (absolute floor — small labels
        can't silently dwindle).
      - prev count >= floor: drop >= drift_pct fires (relative threshold).
    """
    floor = _label_drift_floor() if floor is None else floor
    drift_pct = _label_drift_pct() if drift_pct is None else drift_pct
    breaches: dict[str, dict[str, int]] = {}
    for label, prev_n in prev_counts.items():
        now_n = current_counts.get(label, 0)
        if prev_n <= 0:
            continue
        if now_n >= prev_n:
            continue
        if prev_n < floor:
            # Absolute floor: any loss fires for small labels.
            if now_n < prev_n:
                breaches[label] = {
                    "previous": prev_n, "now": now_n,
                    "drop_pct": round((1 - now_n / prev_n) * 100, 1),
                    "threshold": f"floor={floor} (any drop)",
                }
        else:
            drop = (prev_n - now_n) / prev_n
            if drop >= drift_pct:
                breaches[label] = {
                    "previous": prev_n, "now": now_n,
                    "drop_pct": round(drop * 100, 1),
                    "threshold": f"drift>{drift_pct*100:.0f}%",
                }
    return breaches or None


#: The ONE label the #3912 onboarding repair can delete — a `decide-completed`
#: `OnboardingStep` node (`remove_decide_completed_edge` + its orphan prune).
#: The per-label guard attributes a drop on THIS label to a completed repair and
#: to nothing else. It is an ATTRIBUTION, deliberately NOT a skip-list entry: a
#: name in ``_EXPORT_SKIP_LABELS`` would stop counting the label altogether and
#: blind the guard to a genuine wipe of it — the opposite of the fix (#8660).
_REPAIR_STAMPED_LABEL = ONBOARDING_STEP_LABEL


#: The per-graph `state.json` field carrying the number of COMPLETED #3912
#: repairs at the time the baseline was taken
#: (:func:`tortoise.onboarding.state.count_stamped_repairs`). The guard explains
#: a drop only when repairs have landed SINCE the baseline — a COUNT window (see
#: :func:`_explain_repair_stamped_breaches`). A baseline written before this
#: field existed carries no count, and the guard falls back to the repair's own
#: stamp time against the baseline's ``updated_at`` (see
#: :func:`_repair_count_and_window`) — so the field is written only when the
#: count is actually known, never as a fabricated 0.
_COMPLETED_REPAIRS_KEY = "completed_repairs"


def _explain_repair_stamped_breaches(
    breaches: dict[str, dict[str, Any]],
    *,
    repairs_since_baseline: int,
) -> dict[str, dict[str, Any]]:
    """The subset of per-label breaches an audited repair ACCOUNTS for.

    A breach is explained only when BOTH hold:

    1. its label is ``_REPAIR_STAMPED_LABEL`` (``OnboardingStep``) — the single
       label the repair's DELETE + orphan prune can reduce. A repair on an org
       says nothing about any other label; and
    2. its drop is no larger than the number of repairs that COMPLETED since
       the baseline (``previous - now <= repairs_since_baseline``) — a repair
       that landed after the census can account for at most one pruned step.

    Everything else stays unexplained so the guard fires: the rule explains
    exactly what the repairs can account for, no more. Both clauses are
    load-bearing. Reverting (1) lets a repair excuse a drop on an unrelated
    label; replacing (2) with a label skip would turn a genuine wipe of
    ``OnboardingStep`` into a silent non-incident.

    ⛔ WHY THE WINDOW IS A COUNT AND NOT A TIMESTAMP. ``repairs_since_baseline``
    is normally the DELTA of the completed-repair count, ``now - at baseline`` —
    NOT "repairs stamped after the baseline's ``updated_at``". A stamp is
    WRITE-AHEAD of the DELETE, so its timestamp dates the STAMP, not the
    removal: repair at T2, crash before the prune, a sweep at T3 (no label
    drop, so the baseline advances past T2), the retry's prune at T4 with NO
    re-stamp, and a timestamp window at T5 excludes the T2 stamp and re-fires
    the #8660 false positive forever. The count delta has no such gap — the
    repair is not counted until its node is actually gone, so it is first
    explained on the sweep that sees the drop, whichever sweep that is. The
    stamp timestamp is used ONLY as a fallback for a baseline written before the
    count was recorded (:func:`_repair_count_and_window`), where no count delta
    exists to compute; it goes out of use once an accepted sweep RECORDS the
    count — and a failed read does not necessarily postpone that: with a prior
    value the count is carried forward and recorded, and only with NO prior
    value is there nothing to record, leaving the fallback in force (see that
    function).

    The BOUND (not equality) is because the census is a NET count: a repair
    landing while an ``OnboardingStep`` node is ADDED shows a smaller delta, so
    a drop is explained only when it does not exceed the repairs that landed. A
    drop ABOVE the count fires. Once the baseline advances past a repair it can
    never explain another drop: the NEXT single-node loss is a fresh ``delta``
    with ``repairs_since_baseline == 0`` and fires (pinned by
    ``test_sweep_recurring_single_node_loss_fires``).

    ⚠️ The bound is a CEILING, not a proof, and the direction of the risk is
    FAIL-OPEN: a counted repair's node can be absent for a less benign reason
    and still be counted, so a drop no larger than the count may be a loss the
    repairs did not cause. That is the residual below, and it is why the count
    is an UPPER bound on the explainable drop — never treat a larger count as
    licence to explain more.

    DELIBERATE LIMITATION: the baseline is a per-label census, not node
    identities, so within the ONE sweep that absorbs a repair's drop, a
    coincident loss of a DIFFERENT ``OnboardingStep`` node is not separately
    visible. Across sweeps there is no free pass. Documented in
    docs/ops/registry-backup-dr.md.

    Pure — the count and window live in :func:`_repair_count_and_window`.
    """
    if repairs_since_baseline <= 0:
        return {}
    explained: dict[str, dict[str, Any]] = {}
    for label, breach in breaches.items():
        if label != _REPAIR_STAMPED_LABEL:
            continue
        delta = int(breach.get("previous", 0)) - int(breach.get("now", 0))
        if 0 < delta <= repairs_since_baseline:
            explained[label] = breach
    return explained


def _repair_count_and_window(graph, prior: dict[str, Any],
                             ) -> tuple[int | None, int]:
    """This graph's COMPLETED repair count, and the COUNT WINDOW for the guard.

    Returns ``(now, repairs_since_baseline)``. ``now`` goes into the baseline
    (:data:`_COMPLETED_REPAIRS_KEY`) so the next sweep measures against it —
    ``None`` when the count could not be read AND the baseline had none, so the
    caller must leave the field ABSENT rather than write a fabricated 0 (which
    would turn a legacy baseline into a 0 baseline and disable the timestamp
    fallback below). ``repairs_since_baseline`` is what
    :func:`_explain_repair_stamped_breaches` may explain.

    ``now - baseline`` is the window. The baseline is ABSENT on a state file
    written before this field existed — every production baseline at deploy
    time — so an absent key must NOT be read as the integer 0: on the very orgs
    #8660 targets (the #4132–#4135 repair, whose pre-fix fire never advanced
    ``label_counts``) that would explain the repair's drop, which is the point
    of the fix, but on an org whose repair completed BEFORE its baseline was
    taken it would credit the WHOLE historical repair count to the current
    sweep and absorb a fresh loss. When the key is absent we therefore fall
    back to the repair's own TIMESTAMP against the baseline's ``updated_at`` —
    the one reference a pre-#8660 state carries — and close the window (0) when
    even that is unusable. Once an ACCEPTED sweep records the count the
    timestamp is never consulted again.

    On a primary read failure the baseline value is CARRIED FORWARD and the
    window is closed (0): writing a fresh 0 would make every already-completed
    repair look newly landed and over-explain, whereas carrying forward keeps
    the guard fail-closed toward firing. When the baseline itself has no value
    there is nothing to carry, so ``now`` is returned as ``None`` (the caller
    omits the field) rather than as 0 — that keeps the legacy timestamp
    fallback in force on the next sweep. The value self-heals on the next
    successful read.
    """
    baseline = prior.get(_COMPLETED_REPAIRS_KEY)
    try:
        now = int(count_stamped_repairs(graph))
    except Exception:
        if baseline is not None:
            logger.warning(
                "completed-repair count read failed — carrying forward %d, the "
                "count window stays closed (fail-closed)", int(baseline),
                exc_info=True)
            return int(baseline), 0
        logger.warning(
            "completed-repair count read failed and the baseline has none — "
            "leaving the field unrecorded so the legacy timestamp fallback "
            "still applies (window closed this sweep)", exc_info=True)
        return None, 0
    if baseline is not None:
        return now, max(0, now - int(baseline))
    updated_at = prior.get("updated_at")
    if not updated_at:
        # No count AND no reference time: the baseline is unusable, so the
        # window is closed rather than thrown wide open (fail-closed).
        return now, 0
    try:
        return now, int(count_stamped_repairs(graph, newer_than=updated_at))
    except Exception:
        logger.warning(
            "legacy-baseline repair-stamp read failed — no drop explained by "
            "it (fail-closed)", exc_info=True)
        return now, 0


#: The per-label count read. ONE query for the two surfaces that must agree on
#: the #661 guard's baseline: :func:`_backup_graph` PERSISTS it on a successful
#: backup, and ``hosted_api.backups_rebaseline`` REFRESHES it so a re-baseline
#: actually re-arms the guard. Sharing it means a re-baseline can never write a
#: baseline shaped differently from the one the next sweep compares against.
# The #661 guard compares this against a baseline written by the same sweep, so
# it must count the SAME node set `node_count` does. A bare `MATCH (n)` did not:
# it counted the projection's own bookkeeping (`EpMeta` / `GraphEventMeta` /
# `TeamMeta`, plus `Meta` nodes whose `key` is a runtime watermark —
# `_EXPORT_SKIP_META_KEYS`, e.g. `point_fts_v2`), which is
# not content. The two surfaces could then disagree about whether the marker
# exists — a projection opened on the org graph MERGEs `point_fts_v2` into it —
# and `Meta: 1 → 0` is a breach, because a label whose previous count is below
# the floor fires on ANY drop. That re-fires the very DATA_LOSS_CANDIDATE the
# baseline exists to clear, and it deletes the next run's archive when it does.
# The predicate is ``hosted_backup._CONTENT_NODE_PREDICATE`` — the SAME
# textual definition ``_COUNT_DATA_NODES_QUERY`` is built from — over the SAME
# ``_EXPORT_SKIP_LABELS`` / ``_EXPORT_SKIP_META_KEYS`` constants, so the
# per-label baseline and ``node_count`` cannot drift apart about what is
# content (#8595).
_LABEL_COUNT_QUERY = (
    f"MATCH (n) WHERE {_CONTENT_NODE_PREDICATE} "
    "UNWIND labels(n) AS lbl RETURN lbl, count(*) ORDER BY lbl"
)


def query_label_counts(graph) -> dict[str, int]:
    """Per-label node counts for a graph handle — the #661 drift guard's input.

    A server-side AGGREGATE grouped by label, like
    :func:`tortoise.hosted_backup.count_data_nodes` but NOT the same shape: it
    returns **one row per distinct label**, not one row, so its result is
    bounded by the label count rather than the node count — that is what keeps
    it clear of FalkorDB's ``RESULTSET_SIZE`` cap. It counts that function's
    node set — the
    content set, with the projection's bookkeeping excluded — because the #661
    guard compares labels across runs and a marker that appears or disappears
    with a projection is not data loss.

    Raises on a query failure — the CALLERS decide what a failed read means, and
    they differ on purpose. :func:`_backup_graph` continues without a label
    baseline (the overall-count guards still ran, and the next successful backup
    re-establishes it), while ``backups_rebaseline`` fails the request: a
    baseline left at its pre-drop value would re-fire the incident the operator
    just cleared, deleting the next run's archive and filing a NEW issue.
    """
    from tortoise.hosted_api import (
        _EXPORT_SKIP_LABELS,
        _EXPORT_SKIP_META_KEYS,
    )
    rows = graph.query(_LABEL_COUNT_QUERY, params={
        "skip_labels": sorted(str(l) for l in _EXPORT_SKIP_LABELS),  # noqa: E741
        "meta_keys": sorted(str(k) for k in _EXPORT_SKIP_META_KEYS),
    }).result_set
    return {str(r[0]): int(r[1]) for r in rows if r and r[0]}


#: The per-graph state field naming WHICH content definition produced
#: ``label_counts`` (#12136). It carries the census QUERY, its predicate and the
#: label/meta skip sets the census was evaluated over, plus a digest of all four
#: — see :func:`_label_counts_provenance` for why a baseline MUST carry it.
_LABEL_COUNTS_PROVENANCE_KEY = "label_counts_provenance"


def _label_counts_provenance() -> dict[str, Any]:
    """The content definition THIS sweep's ``label_counts`` are measured with.

    #12136 (a CLASS defect, not an instance of one). A baseline records a
    per-label CENSUS but not the PREDICATE that produced it, so a change to what
    counts as content — a label added to ``_EXPORT_SKIP_LABELS``, a meta key
    added to ``_EXPORT_SKIP_META_KEYS``, the predicate itself — is
    indistinguishable at the consumer from a real drop: every label the new
    definition stops counting reads ``n → 0``, the guard fires
    ``DATA_LOSS_CANDIDATE``, and because a fire returns BEFORE the baseline
    write it re-fires on every sweep, deleting each run's archive until a human
    re-baselines by hand. That is exactly the #8595 aftermath (a corrected query
    plus stranded baselines) and it recurs on EVERY future change, so the stamp
    is what makes the NEXT one detectable instead of a forever-refiring
    incident.

    Shape (all JSON-native, so it round-trips through ``state.json``):

    - ``query`` — ``_LABEL_COUNT_QUERY``, the read that actually produces the
      census. It is stamped ALONGSIDE the predicate because it is a second,
      independent definition of "content": the query adds the ``UNWIND
      labels(n)``/grouping semantics, so a filter there (``WHERE lbl <> …``) or a
      change from ``UNWIND labels(n)`` to ``head(labels(n))`` changes what is
      counted while leaving the predicate text byte-identical. Stamping only the
      predicate would let that change read as a loss — the exact forever-firing,
      archive-deleting class this field exists to end (review P3);
    - ``predicate`` — ``hosted_backup._CONTENT_NODE_PREDICATE``, the same
      textual definition ``_COUNT_DATA_NODES_QUERY`` is built from;
    - ``skip_labels`` / ``meta_keys`` — the sorted skip sets the predicate is
      evaluated with, so a change to either is visible in the record itself and
      not only in its digest;
    - ``digest`` — sha256 over the canonical JSON of all four, the one field a
      consumer compares. ``hashlib`` and NOT ``hash()``: the builtin is SALTED
      per process, so it would differ between the sweep and a re-baseline in
      another worker for the SAME definition and read every one as a change.
      The query and predicate are hashed in a WHITESPACE-NORMALISED form — both
      are multi-line concatenated literals that invite reflow, and a reflow is
      not a definition change; the unnormalised text is what the record keeps,
      because that is the human-readable half.

    ⛔ THE STAMP IS NOT A MIGRATION RULE. It licenses no retroactive judgement:
    a baseline WITHOUT it was written by an unknown predicate, so the consumer
    compares normally (see the per-label guard in ``_backup_graph``) —
    auto-migrating a legacy baseline on the stamp's absence would advance past a
    REAL loss. What migration IS licensed is decided per label, from what the
    CURRENT predicate proves (:func:`_split_structural_label_breaches`).
    """
    from tortoise.hosted_api import (
        _EXPORT_SKIP_LABELS,
        _EXPORT_SKIP_META_KEYS,
    )
    skip_labels = sorted(str(l) for l in _EXPORT_SKIP_LABELS)  # noqa: E741
    meta_keys = sorted(str(k) for k in _EXPORT_SKIP_META_KEYS)
    # ``sort_keys`` + explicit ``separators`` so the digest is a function of the
    # VALUES alone — not of dict insertion order or json's default whitespace.
    # The predicate AND the query are hashed in a WHITESPACE-NORMALISED form
    # (review P3): both are multi-line literals that invite reflow, and a reflow
    # is not a definition change — hashing them raw would buy a spurious
    # one-sweep reprieve on a semantically null edit. The UNNORMALISED text stays
    # in the record below, because it is the human-readable half.
    canonical = json.dumps(
        {
            "query": " ".join(_LABEL_COUNT_QUERY.split()),
            "predicate": " ".join(_CONTENT_NODE_PREDICATE.split()),
            "skip_labels": skip_labels,
            "meta_keys": meta_keys,
        },
        sort_keys=True, separators=(",", ":"),
    )
    return {
        "query": _LABEL_COUNT_QUERY,
        "predicate": _CONTENT_NODE_PREDICATE,
        "skip_labels": skip_labels,
        "meta_keys": meta_keys,
        "digest": hashlib.sha256(canonical.encode()).hexdigest()[:32],
    }


def _coerce_state_count(value: Any) -> tuple[int, bool]:
    """An ``int`` count from operator-writable state, or 0 when it is not one.

    #12136 (review P3): ``state.json`` is writable out-of-band and
    :func:`read_graph_state` type-checks nothing, so ``node_count`` can be
    ``"abc"``, ``[1]``, a dict, or ``Infinity`` (the JSON decoder accepts it,
    and ``int(float("inf"))`` raises ``OverflowError``, not ``ValueError``). Any
    of those raises out of the sweep, and ``_sweep_org``'s per-graph isolation
    turns that into ``status: error`` with NO state write — so the corrupt value
    is never overwritten and EVERY later sweep of that graph repeats it until an
    operator re-baselines. Reading it as 0 means "no usable prior count", which
    is what the guards can honestly compare against (they skip rather than
    accuse).

    A NEGATIVE count is normalised to 0 too: it makes no sense as a count, keeps
    `-3` out of an incident's ``previous`` field, and every guard already treats
    "not > 0" as "nothing to compare".

    Returns ``(count, usable)``. ``usable`` is about MEANING, not
    representation: a value that coerces without losing the count it encoded (an
    int, or a numeric string such as ``"42"`` — some out-of-band writers
    stringify) is USABLE, so the caller must NOT report a blind spot for it. Only
    an unusable value (unparsable, ``Infinity``, negative, non-numeric) costs the
    sweep its comparison (#12136 review P3).
    """
    if isinstance(value, bool) or value is None:
        # A bool is not a count (it coerces to 1/0 silently) and `None` is not a
        # value; both are unusable, and the caller should say so.
        return 0, False
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0, False
    # ⛔ USABLE MEANS "the count it encoded was recovered", NOT "positive"
    # (#12136 review P2): `node_count: 0` is a LEGITIMATE baseline — the
    # re-baseline endpoint writes it for an empty graph — so classifying it
    # unusable logged a permanent "is not readable" warning on a clean graph that
    # `empty_skipped` could never clear (it returns before the state write).
    return (count, True) if count >= 0 else (0, False)


def _coerce_state_label_counts(value: Any) -> tuple[dict[str, int], list[str]]:
    """The usable previous per-label census, and the entries that were DROPPED.

    Same corruption surface as :func:`_coerce_state_count`, one level deeper: a
    dict whose VALUES are not numbers (or are ``Infinity``) reaches
    ``_check_per_label_drift`` and raises there. Unusable ENTRIES are dropped and
    every usable one is kept, because the two alternatives are both worse
    (#12136 review round 2):

    - **raise** — the sweep dies, per-graph isolation turns it into `status:
      error` with no state write, and the graph never backs up again;
    - **drop the WHOLE census on one bad entry** — the per-label guard does not
      run at all, and the accepted sweep re-stamps the post-drop census, so a
      real drop on a HEALTHY label in that same sweep is neither accused nor
      kept. One corrupt entry would buy silence for every other label.

    Dropping only the unusable entries keeps the healthy comparison intact. The
    partial census does NOT look like a clean one: the returned ``dropped`` list
    is non-empty whenever anything was dropped — INCLUDING the whole-value shape
    (a ``label_counts`` that is not an object at all), which no set difference
    over the raw value could name — and the call site's WARNING prints that list,
    so "this sweep compared a subset" is stated, not inferred.

    Returns ``(counts, dropped)``: an empty ``dropped`` means the census was
    COMPLETE and is compared in full; anything else names what is missing from
    the comparison. (The previous ``(counts, usable)`` shape made the call site
    re-derive the names and print ``dropped: none`` for a non-object census,
    contradicting the line the runbook tells operators to trust — review round
    3.)

    ⚠️ THE COST that remains, stated because it is real: a dropped label is not
    compared on THIS sweep, and an accepted sweep re-stamps the post-drop census
    as the baseline, so that one label's drop does not survive (the #14956
    residual). It is a strictly narrower blind spot than the whole-census drop it
    replaces.

    ``dropped`` follows :func:`_coerce_state_count`'s meaning-not-representation
    rule: a census whose values are numeric strings is COMPLETE (every entry is
    compared), so the caller must not claim the guards ran blind for it.
    """
    if not isinstance(value, dict):
        # A non-object census cannot be enumerated, so the ONE honest spelling is
        # a sentinel that says so. `[]` here would print `dropped: none` on the
        # same line that reports 0 usable counts (review round 3).
        return {}, ["<entire census: not an object>"]
    counts: dict[str, int] = {}
    dropped: list[str] = []
    for label, count in value.items():
        if isinstance(count, bool) or count is None:
            # Mirrors `_coerce_state_count`: a bool coerces to 1/0 SILENTLY, so
            # `{"Point": true}` would otherwise be compared as a genuine baseline
            # of 1 with no warning at all (#12136 review P3).
            dropped.append(str(label))
            continue
        try:
            coerced = int(count)
        except (TypeError, ValueError, OverflowError):
            dropped.append(str(label))
            continue
        if coerced <= 0:
            # `query_label_counts` only ever emits counts > 0, so a
            # non-positive entry is CORRUPT, not a real baseline: keeping it
            # would let `_check_per_label_drift` skip it (`if prev_n <= 0:
            # continue`) with no warning — the invisible variant of the blind
            # spot this whole normalisation exists to make visible (#12136
            # review P3).
            dropped.append(str(label))
            continue
        counts[str(label)] = coerced
    return counts, sorted(dropped)


def _split_structural_label_breaches(
    breaches: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Split per-label breaches into ``(structurally-excluded, content)``.

    #12136, item (1) — the label-set migration, and the largest measured cause
    of the red ``drive`` check.

    A label in ``_EXPORT_SKIP_LABELS`` is OUTSIDE the counting predicate
    (``NOT any(l IN labels(n) WHERE l IN $skip_labels)``), so the census can
    never contain it: ``current_counts.get(label, 0)`` is 0 for a skip label on
    EVERY sweep. A baseline that DOES carry one was written by the pre-#8595
    bare ``MATCH (n)`` counter, which counted the projection's own bookkeeping
    (``EpMeta`` / ``GraphEventMeta`` / ``TeamMeta``). Its ``n → 0`` is therefore
    STRUCTURAL — an artefact of the baseline's definition, provable from the
    current predicate with no node read — and it is what
    makes the guard fire, delete the just-uploaded archive, and re-fire forever
    (a fire does not advance the baseline).

    ⛔ WHAT THAT PROOF ASSUMES (#12136 review round 5). The predicate proves the
    label is not counted NOW; concluding the baseline PREDATES #8595 also
    requires ``_EXPORT_SKIP_LABELS`` to have been unchanged since. It has been
    (``{GraphEventMeta, TeamMeta}`` from #302, ``EpMeta`` from #1625 — all long
    before #8595), so the inference is sound for every baseline that exists
    today. It is NOT sound in general: a FUTURE addition to the skip set is
    invisible to an UNSTAMPED baseline (``label_counts_provenance`` absent ⇒ the
    consumer's ``definition_changed`` is False by construction), so a real drop
    on a newly-skipped label would be MIGRATED — archive kept, baseline advanced
    — instead of fired. A STAMPED baseline is protected by
    ``label_drift_provenance_changed``; an unstamped one is not, and the
    unstamped population INCLUDES, and is not limited to, the currently-firing
    graphs — `empty_skipped` and `status: error` runs also return before the state
    write, and an unswept graph keeps its baseline — so a future addition to the
    skip set needs a re-baseline of EVERY graph whose baseline predates this
    field, not only of the firing ones. A fire does not write state, which is why
    the firing graphs are always inside that set. Closing that fully means refusing to migrate on an
    unstamped baseline, which would reinstate the forever-firing archive delete
    for every graph this change exists to rescue — the trade is recorded here
    rather than left implicit.

    Migration is deliberately limited to what is PROVABLE, i.e. the label-wide
    skip set. A MIXED label such as ``Meta`` is NOT migrated, even though the
    pre-#8595 counter inflated it too: ``_CONTENT_NODE_PREDICATE`` excludes
    ``Meta`` only when its ``key`` is in ``_EXPORT_SKIP_META_KEYS``, so a legacy
    ``Meta: 1`` may have been a real content node (``Meta {key:
    'calibration_milestone'}``, or a ``Meta`` with NO key — both CONTENT, pinned
    by ``tests/test_dr_endpoints.py``'s #4233 parity test) and migrating it
    would advance the baseline past a real loss. The keyed markers the pre-fix
    counter also inflated are unprovable retroactively: the nodes are gone, so
    no read can reveal what the baseline's ``1`` was (#12136's withdrawn
    measurement). Those baselines need a re-baseline.

    Returning the SPLIT and not a boolean is what keeps the guard honest on a
    mixed breach: a real label drop in the same sweep still fires, and the fire
    names only the content labels — so a phantom bookkeeping entry can neither
    be read as the loss nor mask one.
    """
    from tortoise.hosted_api import _EXPORT_SKIP_LABELS

    structural: dict[str, dict[str, Any]] = {}
    content: dict[str, dict[str, Any]] = {}
    for label, breach in breaches.items():
        target = structural if label in _EXPORT_SKIP_LABELS else content
        target[label] = breach
    return structural, content


def _refuse_wrong_dialect(source) -> None:
    """#2823 fail-closed: the enumeration source must match the CONFIGURED lane.

    A Supabase control-plane deployment handed a registry-dialect source is a
    MISCONFIGURATION, not an empty deployment: post-#669 the registry graph is
    deleted, so the Cypher branch returns 0 rows forever and the caller reports
    the chronic NO_ORGS state this seam's docstring promises to prevent. That
    is exactly the production defect behind #2823 (sweep: `no_teams`, 0 orgs
    backed up for 31 days) and #2340 (acl-reconcile: `{"teams": 0}` no-op).
    Raise instead so the caller surfaces `enum_failed` — which the driver does
    NOT self-heal as a healthy run.

    Deliberately ONE-DIRECTIONAL: a Supabase-dialect source under registry mode
    (selfhost under test, CI fakes) is legitimate and never refused. A genuinely
    empty read FROM THE CORRECT LANE stays ``[]`` (confirmed-empty, per the
    docstring): a fresh deployment has no orgs, and the regression signal for a
    deployment that HAD orgs is the ENUM_DELTA guard — on the >0 → 0 transition
    (#2821 filed correctly from production on 2026-09-10) AND, since #8040, on
    a partial collapse of half or more of the high-water mark (the shape that
    silently dropped 87 of 112 orgs in one run on 2026-11-29).
    """
    if _is_supabase_source(source):
        return
    try:
        from .supabase_control import is_supabase_enabled
    except Exception:  # import guard — never fail the read on it
        return
    if is_supabase_enabled():
        raise RuntimeError(
            "control-plane dialect mismatch: the Supabase lane is configured "
            "but the enumeration source is the FalkorDB registry handle "
            "(deleted/empty post-#669) — resolve the source via the shared "
            "dialect-aware seam"
        )


def _certified_org_rows(source, *, select: list[str],
                        filters: list[tuple[str, str, object]] | None,
                        census: str) -> list[dict]:
    """Read org rows for a CENSUS — certified complete, or raise (#14984).

    ``SupabaseControlPlane.query`` is a SINGLE PostgREST page, and PostgREST
    caps a row list at the deployment's ``max_rows`` SILENTLY: a truncated read
    arrives as a non-empty PARTIAL list with no error (#5388). Published as a
    census, that is the worst shape this module has — every org past the page
    is (a) invisible to the sweep, so its archive ages with nothing filing, and
    (b) absent from ``last_team_count``, so the #8040 collapse guard measures a
    truncation as a population loss, and (c) indistinguishable from a DEPARTED
    org, which is the very class #15104 is deciding whether to reclaim. Every
    remaining remedy in that issue depends on "absent from the census" meaning
    ABSENT, so the read has to be able to say it does not know.

    Three tiers, in order of what the seam can vouch for:

    * ``query_all`` (the real control plane) — keyset walk, an EMPTY page as the
      only end-of-walk signal, ``(rows, complete)``. This both CERTIFIES and
      PAGINATES PAST the cap, so a fleet larger than one page is read in full
      rather than refused. ``complete=False`` means the certificate could not be
      issued — no empty page, a cursor that would not advance, or fewer distinct
      ids than the store's own stated total — and the walk is RETRIED ONCE
      before it raises. The retry is the discrimination the certificate cannot
      make for us: a population that merely CHANGED while we walked (an org
      deleted, or one that left a filtered population, between pages) fails the
      same ``len(seen) >= total`` test a non-terminating walk does, so without
      it a transient edit would black out every org's backup for that hour —
      precisely the availability cliff the third tier below refuses to buy for
      no evidence. A second failure is treated as real.
    * ``query_with_total`` — one page plus the server's own row count. A count
      that DOES NOT MATCH the page RAISES: when the page is SHORT it is a
      LOWER BOUND, and when it is LONG the store's count and its page disagree,
      so neither can certify the census. Both directions are refused on purpose
      — a count that contradicts its own page is not evidence about the
      population, in either direction. An ABSENT count is UNKNOWN, not a
      refusal — see the third tier, and the residual below. ``count_exact=True``
      is required: without it PostgREST may state no total, which would read as
      "nothing to compare" rather than "cannot certify".
    * neither (a test double, or a host predating the seam) — the plain page, as
      before. Deliberately NOT a raise: nothing here is evidence of truncation,
      and this reads through the sweep's single seam, so refusing would turn
      every double and rollback host into a sweep that backs up nothing.

    ⚠️ RESIDUAL — the walk's certificate is scoped to the MOMENT of the walk.
    #5388's keyset moves past rows already served, so it cannot certify a
    population that changes under it — the reference walker
    (``_iter_registered_orgs``) has a MUTABLE predicate too (``deleted_at is
    None``) and handles it the same way this module does: it refuses to certify
    when the walk came up short against the store's own total, which is exactly
    what the retry above discriminates. These two censuses add one more mutable
    input, ``tier`` / ``backup_enabled``: an org whose membership flips
    **behind** the cursor mid-walk is missed by THAT walk while the page-1 total
    still matches, so it is published as absent from the population it just
    joined. Bounded to one CONFIRMED reading — a sweep re-reads the whole
    population every run, and the watcher re-reads it every POLL, but
    ``_eligible_set`` falls back to its last CONFIRMED set (``_known_eligible``)
    while eligibility reads keep failing, so an omission that lands in a
    confirmed read survives that degraded streak. That is what
    ``eligible_degraded`` discloses, and why the flag is published rather than
    inferred. Closing the window itself needs a snapshot the store cannot give
    through PostgREST; moving the predicate into Python over an unfiltered walk
    would trade it for the literal-beside-predicate drift this repo has been
    burned by (#8040's own ``census_peak_source`` records that hazard), so it is
    recorded, not
    half-fixed. The direction is a single ``not_eligible`` reading, never a
    permanent classification.
    """
    walker = getattr(source, "query_all", None)
    if callable(walker):
        rows: list[dict] = []
        for attempt in (1, 2):
            rows, complete = walker("organizations", select=list(select),
                                    filters=filters, cursor="id")
            if complete:
                return list(rows)
            if attempt == 1:
                logger.warning(
                    "%s walk did not certify (%d row(s) returned) — retrying "
                    "once, because a population that changed mid-walk fails "
                    "the same test a non-terminating walk does (#14984)",
                    census, len(rows))
        raise RuntimeError(
            f"the {census} could not be CERTIFIED complete "
            f"({len(rows)} row(s) returned as a LOWER BOUND, twice) — the "
            "walk reached no empty page, a cursor would not advance, or it "
            "saw fewer distinct ids than the store's own stated total; "
            "refusing to publish a partial page as the org census "
            "(#14984/#5388)")
    total_aware = getattr(source, "query_with_total", None)
    if callable(total_aware):
        rows, total = total_aware("organizations", select=list(select),
                                  filters=filters, order="id",
                                  count_exact=True)
        # An UNSTATED total is UNKNOWN, not REFUTED: it is the same tier as a
        # seam that cannot be asked at all (no ``Content-Range``, a ``*``
        # total, a double without the seam), and it is NOT evidence of
        # truncation. Raising here would turn a stripped header into a sweep
        # that backs up nothing, every hour — an availability cliff bought for
        # no evidence. The residual is recorded in the runbook beside #14984;
        # the other two arms cover every shape that DID state a count.
        if total is not None and total != len(rows):
            # BOTH directions are refused, and the message says WHICH: a SHORT
            # page is a lower bound (rows were left out); a LONG page means the
            # store's own count contradicts what it served, so the count is not
            # evidence about the population either. Naming only the short
            # direction would be a false diagnosis for the other, and a triager
            # would go looking for a `max_rows` cap that is not there.
            shape = ("a LOWER BOUND — rows were left out" if len(rows) < total
                     else "INCONSISTENT — the page served MORE rows than the "
                          "store's own count, so neither is evidence about "
                          "the population")
            raise RuntimeError(
                f"the {census} cannot be certified: the store stated "
                f"{total!r} row(s) and the page returned {len(rows)}, i.e. the "
                f"page is {shape} — refusing to publish a partial page as the "
                "org census (#14984/#5388)")
        return list(rows)
    return source.query("organizations", select=list(select), filters=filters)


def enumerate_orgs(source) -> list[str]:
    """Seam: list Org ids from the control-plane source (#669).

    ``source`` is an adapter exposing ``query()``: the FalkorDB registry
    graph handle (pre-#669) or the Supabase control plane (post-#669) — the
    single swap point for the migration, dialect auto-detected. Supabase
    mode selects ``graph_name`` alongside ``id``: the sweep reads the graph
    name from ``teams`` (the column is the source of truth — SDK org
    creation names graphs ``org_{name}``, not ``org_{id}``; see #770).

    Confirmed-empty returns []; a query failure raises RuntimeError
    (fail-closed — never chronic NO_ORGS). #2823 extends that contract to the
    source itself: a registry-dialect source under a configured Supabase lane
    is refused loudly (``_refuse_wrong_dialect``) instead of being
    indistinguishable from an empty deployment. #14984 extends it again to a
    PARTIAL page, which is neither empty nor complete: the Supabase lane's
    read is certified (``_certified_org_rows``) or it raises, so a truncated
    page cannot be published as the census — nor seeded into the #8040
    high-water mark, nor read as a population of DEPARTED orgs. ⚠️ Exactly: a
    page the store itself counts as short, or a walk that will not certify. The
    residual is narrower than "no count": a ``query_with_total``-only store that
    states NO total falls back to the plain single page, and a source exposing
    neither seam keeps that same pre-#14984 read — while a ``query_all`` seam
    certifies on the empty page with no total at all, so it is NOT affected by
    an absent count.
    """
    try:
        _refuse_wrong_dialect(source)
        if _is_supabase_source(source):
            rows = _certified_org_rows(
                source, select=["id", "graph_name"], filters=None,
                census="org census")
            return [str(r["id"]) for r in rows if r.get("id")]
        rows = source.query("MATCH (t:Team) RETURN t.id").result_set
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception as e:
        raise RuntimeError(f"team enumeration failed: {e}") from e


def enumerate_eligible_orgs(source) -> list[str]:
    """List Builder orgs eligible for hosted backup (#655).

    Eligibility: tier != 'free' AND backup_enabled = true — a Cypher ``Team``
    filter on the registry lane, or the ``organizations`` filters below on the
    Supabase lane (dialect auto-detected, same seam as ``enumerate_orgs``).

    Fail-closed: a query failure raises RuntimeError (same contract as
    ``enumerate_orgs``, including the #2823 dialect-mismatch refusal).

    #14984: the Supabase read is CERTIFIED (``_certified_org_rows``) — a page
    truncated at the deployment's ``max_rows`` raises instead of being consumed
    as the eligible set (with the tiers' documented residual: an UNSTATED count
    and a source exposing neither seam still proceed). That matters more here than anywhere: a SHORT BUT
    OVERLAPPING page passes the watcher's credibility check (any overlap with
    the census), so every org it omitted is classified ``not_eligible``, and
    ``not_eligible`` RESOLVES that org's staleness incidents rather than filing
    them. The raise degrades exactly the way the watcher already handles a
    failed eligibility read — ``eligible_degraded`` true, last-known-good set,
    else the gate opens (fail open toward ALERTING), never a silent
    classification of live orgs as out of scope.
    """
    try:
        _refuse_wrong_dialect(source)
        if _is_supabase_source(source):
            rows = _certified_org_rows(
                source, select=["id", "graph_name"],
                filters=[("tier", "neq", "free"), ("backup_enabled", "eq", True)],
                census="eligible-org census")
            return [str(r["id"]) for r in rows if r.get("id")]
        rows = source.query(
            "MATCH (t:Team) WHERE t.tier <> 'free' AND t.backup_enabled = true RETURN t.id"
        ).result_set
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception as e:
        raise RuntimeError(f"eligible-team enumeration failed: {e}") from e


def org_graph_name(source, org_id: str) -> str:
    """Graph name for an org, read from the seam source (#669).

    Registry mode: deterministic ``org_{id}`` (the registry stores no graph
    name — provision writes ``org_{org_id}``, #770). Supabase mode:
    ``teams.graph_name`` is the source of truth (SDK org creation names
    graphs ``org_{name}`` — a sweep that assumed ``org_{id}`` would back up
    a nonexistent graph for SDK-created orgs). Since #1903 the Supabase-lane
    provisions (create_org, onboarding sub-org) mint ``org_{org_id}``, so
    ``teams.graph_name`` now resolves ``org_{org_id}`` for dashboard orgs
    and ``org_{name}`` only for registry-lane (sdk.org_create) orgs (#2023).

    Fail-closed: a query error or a vanished/missing ``graph_name`` row
    raises RuntimeError — the sweep never guesses a graph name.
    """
    if _is_supabase_source(source):
        try:
            rows = source.query(
                "organizations", select=["graph_name"], filters=[("id", "eq", org_id)]
            )
        except Exception as e:
            raise RuntimeError(
                f"team graph-name lookup failed for {org_id}: {e}"
            ) from e
        if not rows:
            raise RuntimeError(f"team {org_id} vanished from the control plane")
        graph_name = rows[0].get("graph_name")
        if not graph_name:
            raise RuntimeError(
                f"team {org_id} has no graph_name in the control plane"
            )
        # #15138: the sweep dumps and meters THIS name, so it must be a name the
        # write path could open — otherwise the backup archives a graph nobody
        # reads (or, worse, is refused for a graph the fleet does read). Fail
        # closed: a control-plane value that is a graph ID is a row defect for a
        # human, never a dump target.
        # ⛔ The EMBEDDED-foreign-id refusal is deliberately NOT applied here, and
        # an earlier cut of this comment claimed it was "refused by the same call",
        # which is false: `graph_id=None` makes `assert_tenant_locator` return
        # before its embedded check. It cannot be applied HONESTLY at this seam,
        # because this pointer claims no graph id — it is synthesized for orgs that
        # have no `kind='default'` row at all (pre-`#2083`), while for a post-#3543
        # tenant the legitimate default IS `org_{org}_{gid}` (see
        # `supabase_control.moved_default_namespace`). Without a claimed id the
        # guard cannot tell this tenant's own embedding from a foreign one, so
        # refusing "any embedded id" here would refuse live tenants to close a
        # defect that is repaired in the row. That residual is stated in
        # `graph_identity.assert_tenant_locator`'s own docstring ("a foreign
        # locator with an ABSENT or MATCHING id, and a foreign bare default, are
        # not refused here") and pinned by
        # `tests/test_15138_graph_topology.py::test_the_sweep_default_pointer_states_the_embedded_id_residual`.
        # The CUSTOM arm below DOES refuse it, because there the row claims a gid.
        return _assert_dumpable_namespace(str(graph_name), org_id=org_id,
                                          graph_id=None)
    return _assert_dumpable_namespace(f"org_{org_id}", org_id=org_id, graph_id=None)


class GraphLocatorRefused(RuntimeError):
    """The control plane named a graph this tenant cannot open (#15138).

    A SUBCLASS of ``RuntimeError`` on purpose: every existing handler of the
    sweep's locator failures catches ``RuntimeError`` (the guard's contract is
    fail-closed, never a guess), so raising this changes nothing for them — while
    a REQUEST door can now tell this class apart from ``org_graph_name``'s other
    ``RuntimeError``s (a failed lookup, a vanished row) and answer 409 for the row
    defect instead of an unclassified 500. Measured reason it exists: the
    guard's refusal at `hosted_api.import_org`'s call site escaped the handler's
    ``try`` (whose only arm there is a ``finally``) as a plain 500 on a live import
    endpoint — fail-closed in DIRECTION, unclassified in SHAPE.
    """


def _assert_dumpable_namespace(name: str, *, org_id: str,
                              graph_id: str | None = None) -> str:
    """Refuse to dump/meter a graph name that is not this tenant's locator (#15138).

    The sweep, the storage meter and the ACL must all name the SAME graph for a
    tenant (`graph_identity`). A control-plane value shaped like a graph id is a
    row defect, and dumping it would publish an archive of a graph the product
    never opens as if it were the tenant's data — the "backup of nothing"
    direction that is worse than no backup, because it looks like one.

    ⛔ The id shape was not the only way to name the WRONG graph: a namespace that
    EMBEDS another graph's id (`org_{other}_{other_gid}`) is not id-shaped, so the
    id guard alone archived and METERED that graph under this org's key while the
    ACL fell back to this tenant's derived pattern. `assert_tenant_locator`
    applies both refusals; a name claiming no tenant at all (`tortoise`, a human
    name) is still left alone.
    """
    from tortoise.graph_identity import GraphIdentityError, assert_tenant_locator

    try:
        return assert_tenant_locator(
            name, org_id=org_id, graph_id=graph_id,
            where=f"backup_sweep({org_id})")
    except GraphIdentityError as exc:
        raise GraphLocatorRefused(str(exc)) from exc


def enumerate_org_graphs(source, org_id: str) -> list[dict[str, Any]]:
    """Per-org ACTIVE graph list — the per-graph sweep seam (#2313).

    Returns registry-shaped rows ``[{graph_id, kind, namespace}]``
    default-first (the DEFAULT graph always first, then customs by id) so
    the per-graph sweep loop can dump each active graph. Supabase mode
    delegates to the shared ``graph_metadata`` seam (derives the default
    from ``teams.graph_name`` + reads active kind='custom' rows) — one
    definition, no drift. Registry mode reads the Graph nodes in the
    registry graph and filters ``status == 'deleted'`` in-process (the
    registry lane returns tombstones; callers filter — same contract as
    GET /v1/graphs, hosted_api.py). The registry default node (random gid,
    kind='default') is normalized to the literal ``"default"`` so object
    keys are stable across lanes (Q4 owner decision).

    Fail-closed: a query failure raises RuntimeError — the sweep never
    guesses a graph list (same contract as ``enumerate_orgs``).
    """
    if _is_supabase_source(source):
        try:
            from .supabase_control import graph_metadata

            rows = graph_metadata(source, org_id)
        except Exception as e:
            raise RuntimeError(
                f"team-graph enumeration failed for {org_id}: {e}") from e
        out = []
        for r in rows:
            entry = {"graph_id": r["graph_id"], "kind": r["kind"],
                     "namespace": r["namespace"]}
            # #16405: a Supabase kind='default' row carries its REAL id in
            # ``stable_id`` while ``graph_id`` is the "default" literal. Keep the
            # real id so a demoted default can be swept under its own object key
            # instead of colliding with the synthesized default. (Custom rows
            # have stable_id == graph_id, so nothing is added for them.)
            stable = r.get("stable_id")
            if stable is not None and stable != entry["graph_id"]:
                entry["stable_id"] = stable
            out.append(entry)
        # graph_metadata is default-first + active-only already; keep a
        # deterministic order regardless of seam version.
        out.sort(key=lambda g: (0 if g["kind"] == "default" else 1,
                                g["graph_id"]))
        return out
    try:
        rows = source.query(
            "MATCH (g:Graph {org_id:$tid}) RETURN properties(g)",
            params={"tid": org_id},
        ).result_set
    except Exception as e:
        raise RuntimeError(
            f"team-graph enumeration failed for {org_id}: {e}") from e
    out = []
    for (props,) in rows:
        if (props.get("status") or "active") == "deleted":
            continue  # tombstones are never swept (#2304 quarantine)
        kind = props.get("kind") or "custom"
        out.append({
            # default-first key normalization (Q4): the registry default
            # node's random gid maps to the stable literal "default".
            "graph_id": "default" if kind == "default" else props.get("id"),
            "kind": kind,
            "namespace": props.get("namespace"),
        })
    out.sort(key=lambda g: (0 if g["kind"] == "default" else 1,
                            str(g["graph_id"] or "")))
    return out


def _state_object_present_but_unparsable(storage, org_id: str, graph_id: str) -> bool:
    """Whether a baseline ``state.json`` EXISTS and does NOT parse as a JSON object.

    :func:`_read_json` collapses EVERY unreadable shape to ``{}`` — an absent
    key (``KeyError``), malformed/truncated JSON (``ValueError``), a non-dict top
    level — so the sweep cannot tell "this org has no baseline yet" from "this
    org's baseline is CORRUPT", and the difference is the whole diagnostic: a new
    org legitimately has none (silence), while a truncated or partial write runs
    the guards blind and must be reported (#12136 review P3).

    ⛔ PRESENCE IS NOT THE QUESTION, and answering it alone was wrong (#12136
    review round 6): a ``state.json`` of ``{}`` downloads fine AND parses to a
    dict, so a presence-only probe called it "present but unparsable" — logging a
    parse failure the read had already disproved, and on a 0-node graph filing a
    permanent ``DATA_LOSS_CANDIDATE`` on a surface that never held a node. The
    probe therefore runs the SAME parse the read does: a downloaded object is
    unparsable only when ``json`` rejects it or its top level is not an object. A
    parsed-but-empty object records no content, so nothing was accused and it
    stays silent — which is the honest reading of "the baseline is empty", not
    "the baseline is corrupt".

    ⛔ A FAILED download that is not a ``KeyError`` means UNKNOWN, and this treats
    it as ABSENT (#12136 review round 5): claiming PRESENT on an unclassifiable
    storage fault minted a false, never-closing ``DATA_LOSS_CANDIDATE`` on a clean
    empty org — see the comment at the except.

    ⚠️ The LEGACY FALLBACK is part of what the probe answers, and it must match
    :func:`read_graph_state`'s order. That fallback is taken only for the
    ``default`` graph: probing the org mirror for a custom graph would report
    "present but unparsable" for a graph that simply has no baseline of its own
    (the mirror is on disk for essentially every org, written by the default
    graph), i.e. a permanent hourly warning on a CLEAN custom graph — the exact
    noise this branch exists to avoid (#12136 review P2).
    """
    keys = [_graph_state_key(org_id, graph_id)]
    if graph_id == "default":
        keys.append(f"{_TEAM_STATE_PREFIX}{org_id}/state.json")
    unparsable = False
    for key in keys:
        try:
            raw = storage.download(key)
        except KeyError:
            continue
        except Exception:
            # ⛔ ANY OTHER FAILURE IS "PRESENCE UNKNOWN", AND UNKNOWN MUST NOT
            # CLAIM PRESENT (#12136 review round 5). Reporting `True` here feeds
            # `state_object_unparsable`, which sets `prior_total_unknown` and —
            # on a 0-node sweep — files `DATA_LOSS_CANDIDATE` with
            # `previous: null`. Reachable on a CLEAN surface: the `default`
            # graph's legacy mirror GET raises a non-`KeyError` on a transient
            # storage fault (R2 normalises only "no such key"), so ONE bad GET
            # minted a P0-class incident on a brand-new org that never held a
            # node — and because a fire does not write state it re-filed on
            # every sweep and needed a manual close. That is the false-
            # `DATA_LOSS_CANDIDATE` noise this whole change exists to end, so
            # the direction is flipped: a failed probe reads as ABSENT (the
            # sweep proceeds, backs up and re-stamps, which self-heals), and the
            # genuinely corrupt shapes are still caught — by the parse below,
            # which now runs on the bytes this probe already had to fetch.
            continue
        # ⛔ WALK THE CHAIN AS THE READ DOES (#12136 review P2). `read_graph_state`
        # returns the FIRST key that parses to a TRUTHY dict, and only then falls
        # through to the next one; returning on the first key that merely
        # DOWNLOADS disagreed about which keys form the baseline. Measured:
        # `graph = b"{}"`, `mirror = b"{"` ⇒ the read falls through, gets `{}`
        # from the truncated mirror and returns `{}`, while the probe stopped at
        # the per-graph key (`{}` parses ⇒ False) — so `prior` was falsy with
        # `unusable_fields` False and a 0-node sweep took `empty_skipped` in
        # SILENCE, on every later sweep, because that branch never writes state.
        # A parsed-EMPTY object therefore contributes nothing here either.
        if _object_is_unparsable(raw):
            unparsable = True
            continue
        if _object_is_truthy_object(raw):
            return False
    return unparsable


def _object_is_truthy_object(raw: Any) -> bool:
    """Whether these bytes parse to a NON-EMPTY JSON object.

    The other half of :func:`_object_is_unparsable`: together they say which of
    ``_read_json``'s two answers a key produced, so a caller can walk the read
    chain (``state = _read_json(k); if state or …: return state``) exactly.
    """
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed)


def _object_is_unparsable(raw: Any) -> bool:
    """Whether these downloaded bytes fail to parse as a JSON OBJECT.

    The exact inverse of :func:`_read_json`'s condition, kept beside it so the two
    cannot drift: ``_read_json`` returns the parsed dict when it is one and ``{}``
    otherwise, and this says which of those two happened.
    """
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return True
    return not isinstance(parsed, dict)


def _read_json(storage, key: str) -> dict[str, Any]:
    try:
        parsed = json.loads(storage.download(key))
        return parsed if isinstance(parsed, dict) else {}
    except (KeyError, ValueError):
        return {}


def _write_json(storage, key: str, data: dict[str, Any]) -> None:
    storage.upload(key, json.dumps(data, indent=2).encode("utf-8"), content_type="application/json")


def read_ops_state(storage) -> dict[str, Any]:
    return _read_json(storage, OPS_STATE_KEY)


def read_org_state(storage, org_id: str) -> dict[str, Any]:
    return _read_json(storage, f"{_TEAM_STATE_PREFIX}{org_id}/state.json")


# ── #2370: legacy flat classification index ────────────────────────────────
# Pre-#2313 org-level ("flat") archives (backups/{org}/{ts}_{rnd}/…) carry
# their graph in the manifest graph_name but no graph_id key segment. The
# sweep classifies the flat pool ONCE per run (it already lists the org)
# and persists {backup_id: {graph_name, graph_id}} under
# ops/legacy-flat-index/{org}.json — flat manifest KEYS are immutable
# (prune only deletes, nothing rewrites an existing manifest), so a written
# classification never goes stale while the key exists. Consumers:
#   • the watcher's per-poll freshness reads ONE index object instead of
#     downloading every flat manifest per poll;
#   • GET /backups buckets legacy flats from the index instead of running a
#     control-plane reverse lookup per request;
#   • the legacy drain can tell default archives from C5-era custom flats.
# graph_id: the ACTIVE graph's id when the manifest names a custom namespace
# (list under that graph), "default" when it names the default namespace,
# or "" when unresolvable (deleted graph / drifted name — the default
# bucket stands, fail-soft).
_LEGACY_FLAT_INDEX_PREFIX = "ops/legacy-flat-index/"
_LEGACY_FLAT_INDEX_MAX = 2000
# #2466: purge-erased flat bids are recorded here so a concurrent sweep's
# stale reclassification can never resurrect index entries for deleted
# objects (the sweep and purge both rewrite the full index object — the R2
# last-writer-wins race). Entries age out after this horizon (any real
# concurrent window is minutes; 14 days is generous).
_PURGE_FLAT_GHOSTS_PREFIX = "ops/purge-flat-ghosts/"
_PURGE_FLAT_GHOSTS_MAX_AGE_DAYS = 14


def _legacy_flat_index_key(org_id: str) -> str:
    return f"{_LEGACY_FLAT_INDEX_PREFIX}{org_id}.json"


def _purge_flat_ghosts_key(org_id: str) -> str:
    return f"{_PURGE_FLAT_GHOSTS_PREFIX}{org_id}.json"


def read_purge_flat_ghosts(storage, org_id: str) -> dict[str, Any]:
    """#2466: purge-erased flat bids of an org ({full_bid: {erased_at}})."""
    return _read_json(storage, _purge_flat_ghosts_key(org_id))


def _record_purged_flat_bids(storage, org_id: str, bids: list[str],
                             erased_at: str) -> None:
    """#2466: record purge-erased flat bids so the sweep's next index
    rewrite drops any stale reclassification of them. Best-effort: a failure
    to record is logged (the index-rewrite race window is small; the purge
    row is stamped regardless)."""
    if not bids:
        return
    ghosts = read_purge_flat_ghosts(storage, org_id)
    ghosts.update({str(b): {"erased_at": erased_at} for b in bids})
    try:
        _write_json(storage, _purge_flat_ghosts_key(org_id), ghosts)
    except Exception as e:
        logger.warning("purge ghost record failed for %s: %s", org_id, e)


def _filter_flat_index_ghosts(flats: dict[str, Any], ghosts: dict[str, Any],
                              now: datetime) -> dict[str, Any]:
    """#2466: drop purge-erased bids from a freshly-classified flats map and
    age out stale ghost records (bids no longer present in the live R2
    listing have finished racing — drop them once old)."""
    out = {bid: ent for bid, ent in flats.items()
           if str(bid) not in ghosts}
    return out


def read_legacy_flat_index(storage, org_id: str) -> dict[str, Any]:
    return _read_json(storage, _legacy_flat_index_key(org_id))


def _write_flat_index_filtered(storage, org_id: str, flats: dict[str, Any],
                               *, now: datetime | None = None) -> None:
    """#2466: write the legacy flat index with purge-ghost reconciliation —
    the sweep's write path. A purge that erased flat objects (possibly while
    this sweep listed them) recorded the bids in the ghost list; a stale
    reclassification must not resurrect index entries for deleted objects.
    Ghosts older than the horizon are pruned on the same write."""
    ghosts = read_purge_flat_ghosts(storage, org_id)
    if not ghosts:
        _write_json(storage, _legacy_flat_index_key(org_id), flats)
        return
    now = now or datetime.now(timezone.utc)  # noqa: UP017
    cutoff = (now - timedelta(days=_PURGE_FLAT_GHOSTS_MAX_AGE_DAYS))
    out = _filter_flat_index_ghosts(flats, ghosts, now)
    remaining = {
        bid: meta for bid, meta in ghosts.items()
        if _within_ghost_horizon(meta, cutoff)
    }
    _write_json(storage, _legacy_flat_index_key(org_id), out)
    if remaining != ghosts:
        try:
            _write_json(storage, _purge_flat_ghosts_key(org_id), remaining)
        except Exception as e:
            logger.warning("purge ghost prune failed for %s: %s", org_id, e)


def _within_ghost_horizon(meta: Any, cutoff: datetime) -> bool:
    """True when a ghost record is newer than the prune horizon (kept); a
    malformed/absent erased_at is kept too (never drop a guard early)."""
    try:
        ts = datetime.fromisoformat(str(meta.get("erased_at") or ""))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)  # noqa: UP017
    return ts > cutoff


def _classify_flat_pool(storage, org_id: str,
                        rows: list[dict[str, Any]]) -> dict[str, Any]:
    """#2370: read the org's legacy FLAT manifests and classify each by its
    manifest graph_name against the ACTIVE graph rows (namespace → graph_id).
    Only flat keys (backups/{org}/{key}/manifest.json — 4 segments) are
    indexed; nested (default + custom) manifests never appear here. Keys whose
    manifest read fails are skipped (retried next run; a classification is
    never guessed). Returns {listing-derived backup_id: {graph_name,
    graph_id}} — the index key and any later delete derive from the R2
    LISTING key (prune_backups' untrusted-manifest parity, #2414), never a
    manifest's self-declared backup_id."""
    ns_to_gid = {
        str(r.get("namespace") or ""): r.get("graph_id")
        for r in rows if not r.get("_invalid")
    }
    out: dict[str, Any] = {}
    try:
        for k in storage.list(f"backups/{org_id}/"):
            parts = k.split("/")
            if len(parts) != 4 or not k.endswith("/manifest.json"):
                continue
            try:
                m = json.loads(storage.download(k))
            except Exception:
                continue  # transient — retried next run
            if not isinstance(m, dict):
                continue
            name = str(m.get("graph_name") or "")
            # #2414: key from the LISTING (backups/{org}/{key}/…) — the
            # manifest's backup_id is untrusted (a forged/stale manifest must
            # never redirect the index or the drain's delete to another
            # backup's objects).
            bid = f"{parts[1]}/{parts[2]}"
            out[bid] = {"graph_name": name,
                        "graph_id": str(ns_to_gid.get(name) or "")}
            if len(out) >= _LEGACY_FLAT_INDEX_MAX:
                break
    except Exception as e:
        logger.warning("legacy flat classification failed for %s: %s",
                       org_id, e)
    return out


def _graph_state_key(org_id: str, graph_id: str) -> str:
    return f"{_TEAM_STATE_PREFIX}{org_id}/graphs/{graph_id}/state.json"


def read_graph_state(storage, org_id: str, graph_id: str) -> dict[str, Any]:
    """Per-graph sweep state (#2313). For the DEFAULT graph, an absent
    per-graph file falls back to the legacy org-level state file (the
    pre-#2313 bridge — first per-graph run inherits the transition-guard
    baseline; the sweep mirrors org-state for the default graph every run,
    so the fallback only ever fires for orgs whose sweep never wrote a
    graph file before). Custom graphs have no legacy file — empty dict.
    """
    state = _read_json(storage, _graph_state_key(org_id, graph_id))
    if state or graph_id != "default":
        return state
    return _read_json(storage, f"{_TEAM_STATE_PREFIX}{org_id}/state.json")


def _pins_key(org_id: str, graph_id: str) -> str:
    """Per-graph retention-pin state object (same tree as state.json)."""
    return f"{_TEAM_STATE_PREFIX}{org_id}/graphs/{graph_id}/pins.json"


def read_pinned_backup_ids(storage, org_id: str, graph_id: str) -> frozenset[str]:
    """Read the graph's pinned backup ids — fail-soft to an empty frozenset.

    A missing ``pins.json`` is the normal state (no pins). Corrupt JSON is
    logged and treated as no pins (retention pruning stays recovery-window
    bounded; the incident that wrote the pin is its own durable record).
    """
    key = _pins_key(org_id, graph_id)
    try:
        raw = storage.download(key)
    except KeyError:
        return frozenset()
    except Exception as e:
        logger.warning("pins read failed for %s/%s: %s", org_id, graph_id, e)
        return frozenset()
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as e:
        logger.warning("pins state %s is corrupt (%s) — treating as no pins",
                       key, e)
        return frozenset()
    if not isinstance(parsed, dict):
        logger.warning("pins state %s is not a JSON object — treating as no pins",
                       key)
        return frozenset()
    ids: set[str] = set()
    pinned_ids = parsed.get("pinned_ids")
    if isinstance(pinned_ids, list):
        ids.update(x for x in pinned_ids if isinstance(x, str) and x)
    pins = parsed.get("pins")
    if isinstance(pins, dict):
        ids.update(k for k in pins if isinstance(k, str) and k)
    return frozenset(ids)


def pin_backup_id(storage, org_id: str, graph_id: str, backup_id: str, *,
                  reason: str, now: datetime) -> None:
    """Idempotently pin one backup_id against retention pruning.

    Best-effort: a pin write failure never raises (it must never hide the
    incident that triggered the pin). Metadata records the first reason/time.
    """
    if not backup_id:
        return
    key = _pins_key(org_id, graph_id)
    data: dict[str, Any] = {}
    try:
        raw = storage.download(key)
    except KeyError:
        raw = None
    except Exception as e:
        logger.warning("pin_backup_id could not read %s: %s", key, e)
        return
    if raw is not None:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
            else:
                logger.warning(
                    "pins state %s is not a JSON object — replacing with a "
                    "clean pin set", key)
        except (ValueError, UnicodeDecodeError) as e:
            logger.warning(
                "pins state %s is corrupt (%s) — replacing with a clean pin set",
                key, e)
    pinned_ids = data.get("pinned_ids")
    if not isinstance(pinned_ids, list):
        pinned_ids = []
    pins = data.get("pins")
    if not isinstance(pins, dict):
        pins = {}
    # Preserve ids present only in the metadata map (defensive merge).
    for existing in list(pins):
        if isinstance(existing, str) and existing and existing not in pinned_ids:
            pinned_ids.append(existing)
    if backup_id in pinned_ids and backup_id in pins:
        return
    if backup_id not in pinned_ids:
        pinned_ids.append(backup_id)
    if backup_id not in pins:
        pins[backup_id] = {"reason": reason, "pinned_at": now.isoformat()}
    try:
        _write_json(storage, key,
                    {"pinned_ids": pinned_ids, "pins": pins})
    except Exception as e:
        logger.warning(
            "pin_backup_id failed for %s/%s %s: %s — the incident still stands",
            org_id, graph_id, backup_id, e)


def _backup_id_from_object_key(latest_object_key: str | None) -> str:
    """Extract the backup_id from ``backups/{backup_id}/dump.enc``."""
    if not isinstance(latest_object_key, str):
        return ""
    key = latest_object_key.strip()
    if not key.startswith("backups/") or not key.endswith("/dump.enc"):
        return ""
    backup_id = key[len("backups/"):-len("/dump.enc")]
    return backup_id


def _delete_uploaded(storage, org_id: str, backup_id: str, *,
                     prefix: str = "backups") -> None:
    """Best-effort removal of a just-uploaded (guard-rejected) backup.

    Delegates to :func:`hosted_backup._delete_backup_objects` — the ONE delete
    implementation (#5062) — so this path deletes the shared object set in the
    shared order (manifest last, #5062 review F3) and a guard-rejected backup
    can never leave an orphan ``ledger.json`` behind.
    """
    _delete_backup_objects(storage, backup_id, prefix=prefix)


def _prune_quarantine(storage, org_id: str, graph_id: str,
                      config: BackupConfig) -> None:
    """Bound the quarantine pool to the same retention shape (best-effort)."""
    try:
        prune_backups(
            storage, org_id,
            keep_daily=config.retention_daily,
            keep_weekly=0,
            keep_hourly=config.retention_hourly,
            graph_id=graph_id,
            prefix="quarantine",
        )
    except Exception as e:
        logger.warning("quarantine prune failed for %s/%s: %s",
                       org_id, graph_id, e)


def _rewrite_ledger_prefix(data: bytes, backup_id: str,
                           *, src_prefix: str, dst_prefix: str) -> bytes:
    """Rewrite ledger key prefixes when moving an archive between pools."""
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        return data
    old_root = f"{src_prefix}/{backup_id}/"
    new_root = f"{dst_prefix}/{backup_id}/"
    self_key = parsed.get("self_key")
    if isinstance(self_key, str) and self_key.startswith(old_root):
        parsed["self_key"] = new_root + self_key[len(old_root):]
    objs = parsed.get("objects")
    if isinstance(objs, list):
        for entry in objs:
            if isinstance(entry, dict):
                k = entry.get("key")
                if isinstance(k, str) and k.startswith(old_root):
                    entry["key"] = new_root + k[len(old_root):]
    return json.dumps(parsed, indent=2, sort_keys=True).encode("utf-8")


def _move_backup_prefix(storage, backup_id: str, *,
                        src_prefix: str, dst_prefix: str) -> bool:
    """Copy-verify every archive object from ``src_prefix`` to ``dst_prefix``.

    Rewrites ``ledger.json`` key prefixes so destination read-back verification
    stays truthful, reads back every destination object before deleting the
    source, and cleans up partial destination uploads on copy failure.
    Returns True iff the copy verified AND the source objects were deleted.
    """
    if not backup_id:
        return False
    copied: dict[str, bytes] = {}
    dump_src = f"{src_prefix}/{backup_id}/{BACKUP_OBJECT_SUFFIXES[0]}"
    dump_dst = f"{dst_prefix}/{backup_id}/{BACKUP_OBJECT_SUFFIXES[0]}"
    expected_size = None
    try:
        for suffix in BACKUP_OBJECT_SUFFIXES[1:]:
            src = f"{src_prefix}/{backup_id}/{suffix}"
            try:
                data = storage.download(src)
            except KeyError:
                if suffix == LEDGER_SUFFIX:
                    continue
                logger.warning(
                    "archive move %s->%s: required object %s is missing — "
                    "leaving %s in %s/", src_prefix, dst_prefix, src,
                    backup_id, src_prefix)
                return False
            copied[suffix] = data
        expected_sha256 = json.loads(copied[MANIFEST_SUFFIX])["sha256"]
        if not isinstance(expected_sha256, str):
            raise ValueError("invalid manifest dump digest")
        if LEDGER_SUFFIX in copied:
            data = copied[LEDGER_SUFFIX]
            entries = json.loads(data)["objects"]
            (dump,) = [entry for entry in entries if entry["key"] == dump_src]
            expected_size = dump["bytes"]
            if type(expected_size) is not int or dump["sha256"] != expected_sha256:
                raise ValueError("invalid dump ledger entry")
            copied[LEDGER_SUFFIX] = _rewrite_ledger_prefix(
                data, backup_id, src_prefix=src_prefix, dst_prefix=dst_prefix
            )
        uploaded: list[str] = []
        try:
            size, _ = _copy_dump(
                storage,
                storage,
                dump_src,
                dump_dst,
                expected_sha256=expected_sha256,
                expected_size=expected_size,
            )
            uploaded.append(dump_dst)
            for suffix, data in copied.items():
                dst = f"{dst_prefix}/{backup_id}/{suffix}"
                uploaded.append(dst)
                storage.upload(dst, data, content_type="application/json")
            if object_digest(storage, dump_dst) != (size, expected_sha256):
                raise ValueError(f"move read-back mismatch for {dump_dst}")
            for suffix, data in copied.items():
                dst = f"{dst_prefix}/{backup_id}/{suffix}"
                if storage.download(dst) != data:
                    raise ValueError(f"move read-back mismatch for {dst}")
        except Exception as e:
            logger.warning(
                "archive move %s->%s failed for %s: %s — removing partial "
                "copy and leaving %s/ intact",
                src_prefix, dst_prefix, backup_id, e, src_prefix)
            for dst in uploaded:
                try:  # noqa: SIM105
                    storage.delete(dst)
                except Exception:
                    pass
            return False
    except Exception as e:
        logger.warning("archive move %s->%s failed for %s: %s",
                       src_prefix, dst_prefix, backup_id, e)
        return False
    moved = _delete_backup_objects(storage, backup_id, prefix=src_prefix)
    if not moved:
        logger.warning(
            "moved %s %s->%s but the %s/ copy could not be fully deleted "
            "(lock/transient) — it remains listed until the retry",
            backup_id, src_prefix, dst_prefix, src_prefix)
    return moved


def _quarantine_uploaded(storage, org_id: str, graph_id: str, backup_id: str,
                         config: BackupConfig) -> bool:
    """Move one fresh non-empty suspect archive into the quarantine prefix."""
    moved = _move_backup_prefix(
        storage, backup_id, src_prefix="backups", dst_prefix="quarantine")
    if moved:
        _prune_quarantine(storage, org_id, graph_id, config)
    return moved

def _sweep_graph_list(source, org_id: str, *,
                      active_rows: list[dict] | None = None) -> list[dict[str, Any]]:
    """Per-org ACTIVE sweep target list — default graph always first (#2313).

    The default graph is synthesized from the authoritative graph-name seam
    (``org_graph_name`` — registry ``org_{id}`` / Supabase
    ``teams.graph_name``), NOT from a kind='default' Graph row: pre-#2083
    orgs have no Graph nodes at all, and for registry-lane SDK orgs the
    seam is the name the sweep has always dumped (behavior-preserving; see
    #770/#2023). Custom graphs come from ``enumerate_org_graphs``; the row
    ``namespace`` is the FalkorDB graph to select/dump (customs are
    ``org_{tid}_{gid}``). On the registry lane kind='default' rows from the
    seam are skipped (the default is synthesized — never doubled); on the
    Supabase lane a kind='default' row whose namespace is DISTINCT from the
    default pointer is a real graph and is emitted under its own row id.

    #16405: the default pointer may ALIAS a custom row's namespace (a
    promotion moved ``organizations.graph_name`` onto a custom graph whose
    row still reads ``kind='custom'``). That namespace is then emitted ONCE
    — as the synthesized default — never again as the custom row. And a
    ``kind='default'`` row whose namespace is DISTINCT from the pointer
    (the demoted graph, still ``kind='default'`` after a partial promotion)
    is a real graph that must be measured/dumped under its OWN row id, not
    the ``"default"`` literal the synthesized default already occupies.

    Rows: ``[{graph_id, kind, namespace, graph_name}]`` where
    ``graph_name`` is the dump/select name (namespace for customs; the
    seam-resolved default name). The synthesized default row may also carry
    ``alias_ids`` — the real row id of the row its namespace aliases (read by
    ``resolve_active_graph``). A distinct-namespace ``kind='default'`` row is
    emitted with ``kind="custom"`` under its real row id. Fail-closed: any
    seam failure raises RuntimeError (the caller's resolution-failure
    isolation).
    """
    default_name = org_graph_name(source, org_id)  # raises → per-org resolution failure
    # A quota read supplies the complete, counted active set. Use the same
    # legacy default resolution and custom locator checks for both callers.
    rows = enumerate_org_graphs(source, org_id) if active_rows is None else active_rows
    supabase = _is_supabase_source(source)
    graphs: list[dict[str, Any]] = [{
        "graph_id": "default", "kind": "default",
        "namespace": default_name, "graph_name": default_name,
    }]
    matched_default = False
    seen_namespaces = {default_name}
    for r in rows:
        if r.get("kind") == "default" and not supabase:
            # Registry lane: the default :Graph node is a MARKER (its gid is the
            # "default" literal) — the default is synthesized above, never doubled.
            continue
        gid = r.get("graph_id")
        ns = r.get("namespace")
        real_gid = r.get("stable_id") or (None if gid == "default" else gid)
        row_gid = real_gid or gid
        row_kind = r.get("kind", "custom")
        # A default-sentinel row with no stable id must never reuse the
        # synthesized default's graph_id in an error row: it would overwrite
        # graph_results["default"] in the sweep loop.
        invalid_gid = (
            f"invalid_default_{len(graphs)}"
            if gid == "default" and real_gid is None
            else (row_gid or f"custom_{len(graphs)}"))
        # An invalid row cannot be selected for backup. Preserve its
        # namespace separately so recovery can refuse any other claimant,
        # even when locator validation fails before duplicate detection.
        conflict = {"conflicting_graph_name": ns} if isinstance(ns, str) and ns else {}
        if not gid or not ns:
            # A Graph row missing id/namespace cannot be dumped or keyed — fail
            # that graph closed (visible per-graph error), the sweep never
            # guesses a namespace.
            graphs.append({
                "graph_id": invalid_gid,
                "kind": row_kind,
                "namespace": "", "graph_name": "", "_invalid": True, **conflict,
                "_invalid_reason": (
                    f"{row_kind} Graph row missing id/namespace — cannot dump"),
            })
            continue
        # #15138: the row's namespace must be a NAME, not a graph ID. An id-shaped
        # namespace is a row defect (an id stored where a locator belongs) and is
        # the phantom third scheme this issue measured — fail THIS graph closed so
        # the sweep never publishes an archive of a graph the writer cannot open,
        # and never starts metering a name nothing else resolves.
        # ⛔ A namespace that EMBEDS a DIFFERENT graph's id is not id-shaped, so the
        # id guard alone accepted it and the sweep archived and METERED that graph
        # under this org's key while the ACL fell back to this tenant's derived
        # pattern (#15138 review). `assert_tenant_locator` applies both refusals.
        from tortoise.graph_identity import GraphIdentityError, assert_tenant_locator

        try:
            ns = assert_tenant_locator(
                ns, org_id=org_id, graph_id=real_gid,
                where=f"sweep({org_id}/{row_gid})")
        except GraphIdentityError:
            logger.warning("sweep: invalid tenant graph namespace refused")
            graphs.append({
                "graph_id": invalid_gid, "kind": row_kind,
                "namespace": "", "graph_name": "", "_invalid": True, **conflict,
                # ⛔ The ROW DEFECT is the reason, not a missing column: this arm
                # fires on a namespace that is PRESENT and wrong (an id, or a name
                # embedding another graph's id). Reporting it as "missing" sends
                # the operator to re-provision a row that exists (#15138 review).
                "_invalid_reason": (
                    f"{row_kind} Graph row has a namespace that is not a storage "
                    "name (a graph ID, or a name embedding a different graph's "
                    "ID) — repair the row, do not re-provision it"),
            })
            continue
        if gid == "default" and real_gid is None and ns != default_name:
            # A Supabase default row with no stable row id whose namespace no
            # longer matches the default pointer is a torn read — emitting it
            # would share graph_id="default" with the synthesized default and
            # collide on the graph_results key. Fail it closed.
            graphs.append({
                "graph_id": invalid_gid,
                "kind": row_kind,
                "namespace": "", "graph_name": "", "_invalid": True, **conflict,
                "_invalid_reason": (
                    "default Graph row has no stable row id and its namespace "
                    "does not match the default pointer — cannot key it without "
                    "colliding with the synthesized default"),
            })
            continue
        if ns == default_name and not matched_default:
            # #16405: the default pointer aliases ONE row's namespace (either a
            # cleanly promoted kind='default' row or a promoted custom row whose
            # organizations.graph_name moved ahead of kind) — the synthesized
            # default above already emits it, so skip it ONCE and record the
            # alias so `resolve_active_graph` still resolves the row's real id
            # to the default surface (#2376).
            matched_default = True
            if row_gid and row_gid != "default":
                graphs[0].setdefault("alias_ids", []).append(row_gid)
            continue
        if ns in seen_namespaces:
            # ⛔ A SECOND row claiming an already-emitted namespace (the default
            # pointer or any non-default graph) is a row defect (fail closed):
            # emit it as ``_invalid`` so EVERY caller refuses —
            # ``_active_graph_names`` raises and ``_record_org_storage`` fails
            # the aggregate instead of metering/dumping the same graph twice.
            graphs.append({
                "graph_id": invalid_gid,
                "kind": row_kind,
                "namespace": "", "graph_name": "", "_invalid": True, **conflict,
                "_invalid_reason": (
                    "Duplicate active graph namespace — another active row "
                    "already claims this namespace; repair the duplicate row"),
            })
            continue
        seen_namespaces.add(ns)
        graphs.append({
            # A distinct-namespace row is a non-default graph; its object key is
            # its REAL row id (stable_id on the Supabase default row, or gid
            # otherwise) — never the "default" literal, which the synthesized
            # default occupies.
            "graph_id": row_gid,
            "kind": "custom",
            "namespace": ns, "graph_name": ns,
        })
    return graphs


def _record_org_storage(
        db, org_id: str,
        graphs: list[dict[str, Any]]) -> tuple[Any, dict[str, float]]:
    """Measure every graph of *org_id* and record ONE reading (#5331).

    The metering ledger keys on ``(org_id, period_start)`` — a GAUGE with no
    graph dimension — so this runs ONCE per org, over the SUM of the org's
    graphs. Recording per graph would make the LAST graph visited win, and
    ``_sweep_graph_list`` puts ``default`` first: a data-rich default would be
    replaced by a small or empty custom graph's bytes, understating exactly the
    cap input this exists to supply.

    ⛔ The projection MUST carry ``db`` and ``graph_name``: the meter reads
    ``proj.db`` and ``proj.graph_name``, NOT ``.g`` (``measure_projection_storage``).
    A projection with only ``.g`` yields a FAILED reading and records nothing,
    silently — so do not "simplify" it away.

    Owner ruling (2026-09-27, #4495/#5331): storage is denominated in MB/GB with
    purchased overage, REPLACING the node cap. A byte allowance can only be
    enforced against a byte reading; the meter merged in #5696 had ZERO
    production callers, so no org-period ever carried a figure. This is it.

    Best-effort by contract — metering must NEVER abort a backup. Backup
    durability outranks metering: a dropped reading recovers on the next sweep,
    an aborted backup is an unprotected graph.
    """
    readings = []
    try:
        for graph in graphs:
            gname = graph.get("graph_name") or ""
            if not gname:
                # ⛔ A skipped graph must FAIL the aggregate, not vanish from it.
                # Dropping it here would leave `len(ok) == len(readings)` and
                # record the survivors' sum as the org's figure — the same
                # silent understatement the aggregator is guarded against, just
                # one layer up (an `_invalid` custom row emits graph_name="").
                readings.append(_failed_reading(
                    str(graph.get("graph_id") or "?"), 0, 0, "",
                    "no graph name resolved (invalid Graph row)"))
                continue
            try:
                g = db.select_graph(gname)
            except Exception as e:
                logger.warning(
                    "storage metering: cannot open %s/%s — skipping", org_id, gname,
                    exc_info=True)
                readings.append(_failed_reading(gname, 0, 0, "", e))
                continue
            # NOT wrapped in try/except-of-always: a non-ok reading is the real
            # failure signal and must be visible (a discarded reading is how
            # this meter stayed dormant). The meter is total by contract; the
            # guard below is belt-and-braces for an unexpected raise.
            try:
                reading = measure_projection_storage(
                    SimpleNamespace(g=g, db=db, graph_name=gname))
            except Exception as e:
                # ⛔ THE THIRD SKIP PATH — and until review round 1 it was the ONE
                # that dropped the graph instead of failing the aggregate. Its two
                # siblings above append `_failed_reading` for exactly this reason:
                # with nothing appended, `len(ok) == len(readings)`, so `combine`
                # returns ok=True and the SURVIVORS' sum is written as the ORG's
                # figure — the same silent understatement the aggregator and the
                # guard at the top of this loop exist to prevent. MEASURED before
                # this fix: a two-graph org whose data-rich graph raised recorded
                # `('org_a', 5.0, True)` — the SMALL graph's bytes as the org's.
                # (The meter is total by contract, so this is belt-and-braces for
                # an unexpected raise; belt-and-braces that fails OPEN is worse
                # than none, because it is the opposite of what the docstring and
                # the commit message promise.)
                logger.exception(
                    "storage metering: measurement raised for %s/%s — failing "
                    "the aggregate", org_id, gname)
                reading = _failed_reading(gname, 0, 0, "", e)
            if not getattr(reading, "ok", False) and _is_missing_graph_reading(reading):
                # Mirror `measure_org_live_storage`: a registered-but-never-written
                # graph (e.g. a demoted `team_<org>` legacy row) holds 0 bytes;
                # letting it veto `combine_graph_storage_readings` leaves the org
                # ledger unrecorded (`0.0 MB` on read — fail-open). One warning
                # per (org, graph) pair, not per sweep, for the same reason the
                # live meter dedupes it.
                if (org_id, gname) not in _zero_substitution_logged:
                    if len(_zero_substitution_logged) > 4096:
                        _zero_substitution_logged.clear()
                    _zero_substitution_logged.add((org_id, gname))
                    logger.warning(
                        "storage metering: %s/%s answered as a MISSING graph (%s) — "
                        "counting it as 0 bytes; if this graph should hold data, "
                        "the control plane and the engine disagree about its name",
                        org_id, gname, getattr(reading, "error", ""))
                reading = _zero_reading(gname)
            readings.append(reading)
        combined = combine_graph_storage_readings(readings, graph_name=org_id)
        if combined is None:
            logger.debug("storage metering: no measurable graph for %s", org_id)
            return None, {}
        if not combined.ok:
            logger.warning(
                "storage metering FAILED for %s: %s — no reading recorded for "
                "this period", org_id, combined.error)
            # ⛔ NEVER write a failed reading — total OR partial. Its total is a
            # placeholder zero, and the read side maps an ABSENT row to
            # `graph_storage_mb = 0.0` too (`metering._zero_view`), so neither a
            # zero nor a survivor-sum may be written: both understate the cap
            # input. All-or-nothing is chosen because a PARTIAL total looks
            # measured — the one signal that distinguishes a real reading from a
            # gap (`graph_storage_measured_at is None`, `samples == 0`) would be
            # absent. A consumer of this ledger for a CAP must therefore treat
            # an absent/zero reading as UNMEASURED, not as "no storage".
            return None, {}
        per_graph_mb = {
            str(reading.graph_name): float(reading.total_mb)
            for reading in readings if getattr(reading, "ok", False)
        }
        record_graph_storage(org_id, combined)
        return combined, per_graph_mb
    except Exception:
        # The backup must survive any metering fault (#5331 fail-soft).
        logger.exception(
            "storage metering failed for %s — continuing (never aborts a backup)",
            org_id)
        return None, {}


def _graph_read_error(org_id: str, graph_id: str, exc: BaseException) -> dict[str, Any]:
    """A per-graph `error` result that NAMES the cause class when it has one (#6977).

    Every arm below that can lose a graph to a dead connection — the size-guard
    count, the dump, and the mirror copy (an object-store write, classified here
    because its failure is just as easy to misread as the graph's) — reports
    through this, so a torn-down connection is never presented as a finding about
    the graph's data. The run keeps the
    failing result — nothing was backed up — and adds `error_kind`, which the
    roll-up surfaces as `graph_failures[].error_kind` (the field name the repo
    already uses for an error's cause class; `kind` on this body means an
    INCIDENT kind and is left alone).
    """
    result: dict[str, Any] = {
        "status": "error", "org_id": org_id, "graph_id": graph_id,
        "error": str(exc),
    }
    if is_instance_unavailable(exc):
        result["error_kind"] = "transport"
    return result


def _probe_graph(db, graph_name: str):
    """(graph handle, node count) — the sweep's FIRST read of a graph (#6977).

    Re-issued ONCE when the read races a connection parser's teardown. That is
    safe by the rule this module already records rather than a new one:
    #7405/#7685 forbid re-issuing a bare ``CREATE`` because its outcome is
    UNKNOWN, and a read changes nothing. The re-issue also RECONNECTS — redis-py
    discards the connection before a parse error propagates and rebuilds the
    parser on the next ``connect`` — which is why the observed race was a
    one-shot red rather than a persistent one.

    The predicate is the NARROW dead-reader arm, not the whole
    `is_instance_unavailable` family: a redis ``TimeoutError`` is ALSO that
    family, and re-issuing a count that legitimately outlived the client's read
    bound would double the bound and eat the driver's run budget — a slower red,
    not a truer one. Classification for the run result still uses the wide
    family (`_graph_read_error`).

    Before #6977 the teardown landed in the plain ``except`` below and was
    folded into a per-graph DATA error, so a transport blip redded the #2823 P0
    guard with ``team_s2/default: I/O operation on closed file.`` — measured at
    ~20% of runs, and indistinguishable in the run result from a graph that
    genuinely could not be dumped.
    """
    def _read():
        g = db.select_graph(graph_name)
        return g, int(g.query("MATCH (n) RETURN count(n)").result_set[0][0])

    return call_with_predicate(
        _read, predicate=is_dead_reader, retries=1,
        what=f"size-guard count for {graph_name}", marker_armed=False,
    )


def _evaluate_nonempty_data_loss_guard(
    *,
    node_count: int,
    label_counts: dict[str, int],
    prev_node_count: int,
    prev_label_counts: dict[str, int],
    label_census_ok: bool,
    definition_changed: bool,
    definition_change_detail: dict[str, Any] | None,
    repairs_since_baseline: int,
    node_count_usable: bool,
    prior_total_unknown: bool,
) -> dict[str, Any]:
    """ONE shared non-empty loss-guard decision (pre-dump and post-dump).

    Returns the overall ``>50%`` decision and the #661 per-label decision
    (including structural migration, definition-change skip and repair
    attribution) so the pre-dump branch and the post-dump guard can never
    disagree about whether a snapshot breaches.
    """
    retired = _graph_events_retired_by_cutover(
        prev_label_counts, label_counts, census_ok=label_census_ok)
    effective_prev = prev_node_count - retired
    out: dict[str, Any] = {
        "retired_graph_events": retired,
        "effective_prev_count": effective_prev,
        "overall_fire": False,
        "overall_detail": None,
        "label_fire": False,
        "label_detail": None,
        "graph_event_breach_removed": False,
        "structural_breaches": {},
        "explained_breaches": {},
        "unexplained_breaches": {},
        "definition_skipped": {},
    }
    if effective_prev > 0 and node_count < effective_prev * 0.5:
        detail: dict[str, Any] = {
            "previous": effective_prev,
            "now": node_count,
            "drop_pct": round(
                (1 - node_count / effective_prev) * 100, 1),
        }
        if definition_change_detail is not None:
            detail["definition_changed"] = definition_change_detail
        out["overall_fire"] = True
        out["overall_detail"] = detail
        return out
    if not (prev_label_counts and label_counts):
        return out
    breaches = _check_per_label_drift(
        prev_counts=prev_label_counts, current_counts=label_counts,
    ) or {}
    if retired and breaches:
        breaches.pop(_GRAPH_EVENT_LABEL, None)
        out["graph_event_breach_removed"] = True
    if not breaches:
        return out
    if definition_changed:
        out["definition_skipped"] = breaches
        return out
    structural, content = _split_structural_label_breaches(breaches)
    out["structural_breaches"] = structural
    if not content:
        return out
    explained = _explain_repair_stamped_breaches(
        content, repairs_since_baseline=repairs_since_baseline)
    unexplained = {
        label: breach for label, breach in content.items()
        if label not in explained
    }
    out["explained_breaches"] = explained
    out["unexplained_breaches"] = unexplained
    if unexplained:
        label_detail: dict[str, Any] = {
            "previous": (
                prev_node_count
                if (node_count_usable and not prior_total_unknown) else None),
            "now": node_count,
            "overall_drop_pct": (
                round((1 - node_count / prev_node_count) * 100, 1)
                if prev_node_count > 0 else None
            ),
            "label_breaches": unexplained,
        }
        if prior_total_unknown:
            label_detail["previous_unreadable"] = True
        if explained:
            label_detail["label_breaches_explained"] = explained
        if structural:
            label_detail["label_breaches_structural"] = structural
        out["label_fire"] = True
        out["label_detail"] = label_detail
    return out


def _is_legacy_default_rename(org_id: str, prior_name: str,
                              new_name: str) -> bool:
    """True for the legacy team_{org} -> org_{org}[_*] default rename."""
    if prior_name != f"team_{org_id}":
        return False
    return (new_name == f"org_{org_id}"
            or new_name.startswith(f"org_{org_id}_"))


def _prior_graph_confirmed_inactive(registry, org_id: str,
                                    prior_graph_name: str) -> bool:
    """Confirm prior graph_name is not an ACTIVE graph of this org.

    Fail-closed: any query/enumeration error returns False (do not migrate).
    For the Supabase lane this queries the ``graphs`` table DIRECTLY rather
    than through ``graph_metadata`` — that seam deliberately degrades to a
    default-only list on a graphs-table read error, which would make an
    unreadable registry look like "the prior graph is absent".
    """
    if _is_supabase_source(registry):
        rows = None
        try:
            rows = registry.query(
                "graphs",
                select=["id", "namespace", "status"],
                filters=[("org_id", "eq", org_id)],
            )
        except Exception as e:
            from tortoise.supabase_control import _is_schema_drift_error

            if _is_schema_drift_error(e):
                try:
                    rows = registry.query(
                        "graphs",
                        select=["id", "namespace"],
                        filters=[("org_id", "eq", org_id)],
                    )
                except Exception as e2:
                    logger.warning(
                        "default_graph baseline check failed for %s/%s: "
                        "cannot confirm prior graph %r is inactive (%s) — "
                        "NOT migrating the baseline (fail-closed)",
                        org_id, "default", prior_graph_name, e2)
                    return False
            else:
                logger.warning(
                    "default_graph baseline check failed for %s/%s: cannot "
                    "confirm prior graph %r is inactive (%s) — NOT migrating "
                    "the baseline (fail-closed)",
                    org_id, "default", prior_graph_name, e)
                return False
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            if (str(row.get("namespace") or "") == prior_graph_name
                    and (row.get("status") or "active") == "active"):
                return False
        return True
    try:
        rows = enumerate_org_graphs(registry, org_id)
    except Exception as e:
        logger.warning(
            "default_graph baseline check failed for %s/%s: cannot confirm "
            "prior graph %r is inactive (%s) — NOT migrating the baseline "
            "(fail-closed)", org_id, "default", prior_graph_name, e)
        return False
    return all(
        str(row.get("namespace") or "") != prior_graph_name
        for row in rows
    )


def _pin_prior_healthy_backup(storage, org_id: str, graph_id: str,
                              prior: dict[str, Any], *, now: datetime) -> None:
    """Pin the prior baseline's last archive so retention cannot prune it."""
    prior_backup_id = _backup_id_from_object_key(prior.get("latest_object_key"))
    if not prior_backup_id:
        return
    pin_backup_id(storage, org_id, graph_id, prior_backup_id,
                  reason="data_loss_candidate_pre_drop", now=now)


def _quarantine_snapshot(storage, org_id: str, graph_id: str, backup_id: str,
                         config: BackupConfig, upload_prefix: str) -> None:
    """Complete the quarantine step for a fired non-empty candidate.

    A pre-dump-detected breach was written directly to ``quarantine/`` (no
    backups/ churn under bucket lock) and only needs bounded pruning; a
    post-dump catch copies-and-verifies the snapshot out of ``backups/``.
    """
    if upload_prefix == "quarantine":
        _prune_quarantine(storage, org_id, graph_id, config)
    else:
        _quarantine_uploaded(storage, org_id, graph_id, backup_id, config)


def _backup_graph(
    *,
    db,
    registry,
    storage,
    config: BackupConfig,
    org_id: str,
    graph: dict[str, Any],
    now: datetime,
    incidents: list[dict[str, Any]],
    mirror=None,
    alias_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Back up ONE graph (default or custom) of an org (#2313).

    ``graph``: a ``_sweep_graph_list`` row — graph_id (object-key segment;
    ``"default"`` literal for the default graph, Q4 owner decision),
    graph_name (FalkorDB graph to select/dump). Every existing guard (size,
    P0, empty-transition, per-label drift) is per-graph: state, dumps, and
    retention are graph-scoped (Option A). For the default graph the
    artifacts/state are the graph-keyed equivalents of the pre-#2313
    org-level layout (the legacy org file is mirrored each run for the
    pre-#2313 consumers; legacy flat R2 objects drain via the org-level
    legacy prune in ``_sweep_org``).
    """
    graph_id = graph["graph_id"]
    graph_name = graph.get("graph_name") or ""
    if graph.get("_invalid"):
        return {"status": "error", "org_id": org_id, "graph_id": graph_id,
                "error": graph.get("_invalid_reason")
                or "custom Graph row missing id/namespace — cannot dump"}
    if not graph_name:
        return {"status": "error", "org_id": org_id, "graph_id": graph_id,
                "error": "no graph name resolved for graph"}

    # ── Count before dumping to detect a loss of content. ──
    try:
        # #6977: re-issued once if the read races a parser teardown.
        g, count = _probe_graph(db, graph_name)
    except Exception as e:
        return _graph_read_error(org_id, graph_id, e)
    # NOTE (#5331): graph-storage metering is per-ORG, not per-graph — see
    # `_record_org_storage`, called once at the end of `_sweep_org`. It must
    # not be done here: the metering ledger is a per-(org, period) GAUGE, so
    # recording per graph makes the LAST graph visited win and understates a
    # multi-graph org by replacing its default graph's bytes with a small
    # custom graph's.

    # Content-node count (excludes export-skipped bookkeeping markers like
    # Meta{point_fts_v2}): the same node set the dump manifest and the loss
    # guard use, so a bookkeeping-only graph is correctly EMPTY for carry-
    # forward and pre-dump breach decisions.
    content_count = count
    content_count_known = True
    if count > 0:
        try:
            content_count = count_data_nodes(db, graph_name)
        except Exception as e:
            content_count_known = False
            logger.warning(
                "content-node count failed for %s/%s: %s — using raw probe "
                "count %d (carry-forward fails closed)",
                org_id, graph_name, e, count)

    prior = read_graph_state(storage, org_id, graph_id)
    # Seamless default-graph promotion / rename baseline carry-forward.
    # A promoted custom graph aliases the default pointer while the old
    # default baseline still names a deleted/replaced graph; carrying the
    # matching alias baseline forward (or starting fresh on a confirmed
    # replacement) keeps every downstream guard consistent with the graph it
    # is actually comparing. Fail-closed on an EMPTY replacement (the loss
    # guard must still fire) and on an unconfirmed registry lookup.
    if (graph_id == "default"
            and isinstance(prior.get("graph_name"), str)
            and prior.get("graph_name")
            and prior.get("graph_name") != graph_name):
        prior_graph_name = prior["graph_name"]
        old_backup_id = _backup_id_from_object_key(prior.get("latest_object_key"))
        migrated = False
        for alias_id in alias_ids:
            alias_state = read_graph_state(storage, org_id, alias_id)
            if alias_state and alias_state.get("graph_name") == graph_name:
                if old_backup_id:
                    pin_backup_id(
                        storage, org_id, graph_id, old_backup_id,
                        reason="default_graph_baseline_migrated_from_alias",
                        now=now)
                logger.warning(
                    "default_graph_baseline_migrated_from_alias: %s/%s default "
                    "graph is now %r (was %r) — adopted the baseline from "
                    "promoted graph %s and pinned the old default archive %s",
                    org_id, graph_id, graph_name, prior_graph_name,
                    alias_id, old_backup_id or "<none>")
                prior = alias_state
                migrated = True
                break
        if not migrated:
            legacy_rename = _is_legacy_default_rename(
                org_id, prior_graph_name, graph_name)
            inactive = False
            if content_count_known and content_count > 0 and not legacy_rename:
                inactive = _prior_graph_confirmed_inactive(
                    registry, org_id, prior_graph_name)
            if (content_count_known and content_count > 0
                    and (legacy_rename or inactive)):
                if old_backup_id:
                    pin_backup_id(
                        storage, org_id, graph_id, old_backup_id,
                        reason="default_graph_pointer_changed", now=now)
                logger.warning(
                    "default_graph_pointer_changed: %s/%s default graph is "
                    "now %r (was %r; %s) — pinned the old default archive %s "
                    "and starting a fresh baseline on the non-empty "
                    "replacement graph",
                    org_id, graph_id, graph_name, prior_graph_name,
                    "legacy team_* rename" if legacy_rename
                    else "prior graph confirmed inactive",
                    old_backup_id or "<none>")
                prior = {}
            elif not content_count_known:
                logger.warning(
                    "default_graph_baseline_not_migrated_content_count_"
                    "unavailable: %s/%s default graph is now %r (was %r) but "
                    "the content-node count could not be read — NOT migrating "
                    "the baseline (fail-closed)",
                    org_id, graph_id, graph_name, prior_graph_name)
            elif content_count == 0:
                logger.warning(
                    "default_graph_baseline_not_migrated_empty: %s/%s default "
                    "graph is now %r (was %r) but the replacement graph is "
                    "EMPTY — no baseline migration (fail-closed: "
                    "DATA_LOSS_CANDIDATE still fires)",
                    org_id, graph_id, graph_name, prior_graph_name)
            else:
                logger.warning(
                    "default_graph_baseline_not_migrated_unconfirmed: %s/%s "
                    "default graph is now %r (was %r) but the prior graph is "
                    "not a legacy rename and the registry did not confirm it "
                    "inactive — NOT migrating the baseline (fail-closed)",
                    org_id, graph_id, graph_name, prior_graph_name)
    prev_node_count, node_count_usable = _coerce_state_count(
        prior.get("node_count"))
    # `state.json` is operator-writable and `read_graph_state` does not type-check,
    # so a TRUTHY non-dict or a dict of non-numbers is a real input shape. Left
    # unguarded it reaches `_check_per_label_drift`'s `.items()`/`prev_n <= 0` and
    # raises out of the sweep, and per-graph isolation turns EVERY sweep of that
    # graph into `status: error` with no state write — a graph that never backs up
    # again (review P3). Normalise it to "no baseline census": the guard then has
    # nothing to compare, which is the conservative reading of a value the code
    # cannot interpret, and the next accepted sweep re-stamps a clean one.
    raw_census = prior.get("label_counts")
    # ⛔ ABSENT is not CORRUPT (#12136 review P3). The coercer sees only the
    # VALUE, so a baseline that records no census at all — every graph whose
    # baseline predates the field — arrives as `None`, exactly like an explicit
    # `null`, and it must refuse both as "not an object" because it cannot tell
    # them apart. Reported through that sentinel, the one line the runbook tells
    # operators to grep said a census was PRESENT with the wrong type when it was
    # simply ABSENT. The key's presence is still known here, so name it here.
    census_absent = "label_counts" not in prior
    prev_label_counts, dropped_labels = _coerce_state_label_counts(raw_census)
    # ⛔ The DROPPED names come from the coercion itself (#12136 review round 3).
    # Re-deriving them here by set difference could not name a non-object census
    # — it printed `dropped: none` beside `0 usable label counts`, contradicting
    # the one line the runbook tells operators to grep. The helper knows exactly
    # what it refused, so it reports it.
    if census_absent:
        # Nothing was dropped because nothing was recorded: an absent census is
        # comparable-with-nothing, not a partial comparison. `{}` stays distinct
        # — it is a COMPLETE census that happens to be empty.
        dropped_labels = []
    census_usable = not dropped_labels and not census_absent
    # ⛔ Say WHICH of the two it is on the operator line (#12136 review P3):
    # `dropped: none` alone cannot distinguish an absent census from a complete
    # empty one, and the shapes carry different meanings for the guards above.
    dropped_text = ", ".join(dropped_labels) or (
        "none — no census recorded" if census_absent else "none")
    # ⛔ Only a PRESENT-and-unusable field warns: `prior.get("node_count")` is
    # `None` for a graph with no baseline at all (every new org), and `None != 0`
    # would log the corruption warning on EVERY sweep of every chronic-empty org
    # forever — `empty_skipped` returns before the state write, so such a graph
    # never acquires a baseline to stop warning about. That is log noise on clean
    # runs, and it dilutes the very grep the runbook tells operators to trust
    # (#12136 review P3).
    # ⛔ Gate on the coercion's OUTCOME, not on the representation (#12136 review
    # P3): `{"node_count": "42"}` coerces to a fully usable 42 and the guards DO
    # compare it, so reporting "the guards do not compare" for it would invert an
    # operator's conclusion — and this very line is what the runbook tells them to
    # grep. Only a value that could NOT be made usable is a blind spot.
    # ⛔ PRESENT-but-unusable is NOT the same condition as ABSENT (#12136 review
    # round 2). Absent (`None` on a graph with no baseline at all — every new
    # org) is legitimately "no prior total": steady-0, silent. PRESENT-but-
    # unusable is a prior total that EXISTS and cannot be read, i.e. a possible
    # 100% loss we cannot quantify — and it must not be read as "steady-0", or
    # the `>0 → 0` guard below is dead for a graph that may have just been
    # wiped.
    # ⛔ "Present" is not only the COUNT key (#12136 review rounds 4-5): a
    # baseline that carries a CENSUS but no `node_count` key demonstrably
    # recorded content, so its prior total is unreadable rather than absent —
    # absence of the key is not absence of a baseline.
    #
    # The two census variants behave DIFFERENTLY without the arm below, and the
    # runbook's grep-able signal differs too, so do not merge them:
    #   • USABLE census, no count key — `census_usable` is True, so
    #     `unusable_fields` is False and `state_object_unparsable` needs
    #     `not prior` (this `prior` is truthy): an empty sweep returned
    #     `empty_skipped` with NO incident and NO warning at all. This one was
    #     silent.
    #   • CORRUPT census, no count key (next paragraph) — the
    #     `elif unusable_fields` warning DID fire and promised the incident the
    #     code then did not file.
    #
    # ⛔ `bool(raw_census)`, not `bool(prev_label_counts)` (#12136 review round
    # 5): `prev_label_counts` is the USABLE census, so a PRESENT-but-corrupt one
    # (`["Point"]`, `{"Point": 0}`, `{"Point": null}`) is empty there and the
    # shape fell back to `steady-0`: no incident, never repaired — and the
    # `elif unusable_fields` warning DID fire and closed by promising "An
    # unreadable prior COUNT on a 0-node sweep is reported as
    # DATA_LOSS_CANDIDATE, never skipped as steady-0", i.e. the code did the one
    # thing its own signal said it would not. ANY recorded census counts as
    # content, usable or not.
    # ⛔ RECORDED CONTENT or AN UNREADABLE CENSUS — never bare key presence
    # (#12136 review rounds 5, 8, 9). Three shapes, three answers:
    #   • `{"Point": 10}` — records content                       ⇒ present.
    #   • `null` / `[]` / `0` / `""` / `false` — present but coerces to ZERO
    #     usable entries and DROPS them (`census_usable` False), so the prior
    #     total is genuinely unknown ⇒ present.
    #   • `{}` — the coercer certifies it as COMPLETE and empty (`({}, [])`, so
    #     `census_usable` True, nothing dropped): it records no content, exactly
    #     like an absent key ⇒ silent. Treating presence alone as "present"
    #     manufactured a DATA_LOSS_CANDIDATE on a healthy empty graph, hourly,
    #     while the corruption warning called a complete census "not readable".
    # No writer in the tree omits `node_count`, so all of these are out-of-band
    # states — which is the surface this whole coercion family exists for.
    node_count_unreadable = not node_count_usable and (
        "node_count" in prior
        # RECORDED content (>=1 census entry)…
        or bool(raw_census)
        # …or a census that IS present and CANNOT be read: `null` / `[]` / `0` /
        # `""` / `false` coerce to zero usable entries, so a prior total is
        # genuinely unknown for them — unlike `{}`, which the coercer certifies
        # as complete and empty (nothing was dropped), where an accusation would
        # be manufactured on a healthy empty graph and re-fire hourly (#12136
        # review round 9).
        or ("label_counts" in prior and not census_usable))
    unusable_fields = (
        node_count_unreadable
        or ("label_counts" in prior and not census_usable))
    # ⛔ THE UNPARSABLE SHAPE IS A THIRD CONDITION, AND IT IS THE ONE THAT LOOKS
    # LIKE "ABSENT" (#12136 review round 3). `_read_json` collapses a truncated
    # /partial `state.json` (and a non-dict top level) to `{}`, exactly as it
    # does for a graph with no baseline — so `node_count_unreadable` above is
    # False for it (the key is absent, not unusable) and the empty branch below
    # would read a total wipe as `steady-0`, forever: neither this path nor
    # `empty_skipped` writes state, so the corrupt object is never replaced.
    # Hoisted into ONE flag so the warning and the empty arm cannot diverge, and
    # kept behind the same short-circuit so a healthy prior costs no extra
    # storage read.
    state_object_unparsable = bool(
        not unusable_fields and not prior
        and _state_object_present_but_unparsable(storage, org_id, graph_id))
    # ⛔ A READABLE `node_count: 0` BESIDE A CONTENT CENSUS IS SELF-
    # INCONSISTENT, so its total is unknown too (#12136 review round 10, P3).
    # `count_data_nodes` and `query_label_counts` are two independent round
    # trips (the re-baseline endpoint reads them separately), so a re-baseline
    # racing an import writes `node_count: 0` with a non-empty census. Every
    # other arm misses that shape — the count is USABLE, so
    # `node_count_unreadable` is False — and an empty sweep then reads a
    # recorded-content baseline as `steady-0` and returns BEFORE the state
    # write, so the miss is permanent. ⛔ THE SKIP-LABEL EXCLUSION IS
    # LOAD-BEARING: without it every chronic-empty legacy graph whose baseline
    # carries only `EpMeta`/`GraphEventMeta`/`TeamMeta` — exactly the population
    # this PR rescues — would file a false `DATA_LOSS_CANDIDATE` hourly.
    from tortoise.hosted_api import _EXPORT_SKIP_LABELS as _structural_labels

    # ⛔ THE `Meta` TRADE, STATED RATHER THAN PROVED AWAY (#12136 review rounds
    # 11-12, P2). `_CONTENT_NODE_PREDICATE` has TWO exclusion classes: the
    # label-wide skip set, and `Meta` nodes whose `key` is in
    # `_EXPORT_SKIP_META_KEYS`. A legacy baseline from the pre-#8595 bare
    # `MATCH (n)` census records the projection's `point_fts_v2` /
    # `event_fts_v2` markers as `"Meta"`, and the chronic-empty graphs this PR
    # rescues carry exactly such a baseline — counting a `Meta` entry beside a
    # zero count as CONTENT filed a false `DATA_LOSS_CANDIDATE` on them every
    # hour.
    #
    # ⛔ BUT THE OBVIOUS PROOF DOES NOT HOLD, and this comment is the record: it
    # is tempting to say `count_data_nodes` counts a keyless `Meta`, so a
    # `node_count: 0` baseline "cannot" contain a content `Meta`. It can — that
    # is precisely the race this arm exists for (the count and the census are
    # two independent round trips, count first, `hosted_api.backups_rebaseline`),
    # so a content `Meta` written between them lands beside a zero count. Since
    # at fire time the graph is empty, NOTHING on disk distinguishes the keyed
    # FTS marker from a content `Meta` that was wiped — the same unprovability
    # `_split_structural_label_breaches` cites when it REFUSES to migrate
    # `Meta`. So this arm masks a content-`Meta` wipe by design, and the trade
    # is only acceptable because the residual is made VISIBLE: the warning below
    # names the shape, so a masked loss is greppable instead of silent (the
    # doctrine every coercion arm in this function follows).
    content_labels = set(_structural_labels) | {"Meta"}
    # ⛔ A DROPPED content entry is recorded content too (#12136 review round 15):
    # `prev_label_counts` is the USABLE census, so `{"Point": null}` coerces to
    # `{}` with `dropped == ["Point"]` — and `node_count: 0` beside it read as
    # `steady-0`, while the identical shape with a readable value fired. The
    # coercer already says which labels it refused; a refused CONTENT label is
    # content, a refused bookkeeping label stays silent (the chronic-empty
    # legacy population must not be accused hourly).
    # ⛔ ONLY ENTRY-LEVEL REFUSALS COUNT (#12136 review round 16, P2): a
    # NON-OBJECT census is refused as a whole, and the coercer reports it with a
    # descriptive sentinel (`"<entire census: not an object>"`), not a label
    # name — so an unguarded `dropped_labels` scan matched that sentinel and
    # fired on `{"node_count": 0, "label_counts": null}`, a baseline whose total
    # is a READABLE zero and whose census names nothing at all (a census that
    # records no content stays silent: at a readable 0 there is nothing to
    # lose). The `isinstance` gate keeps this arm to "a refused CONTENT LABEL
    # inside an object census", which is the shape it was built for.
    content_census_without_a_total = (
        prev_node_count == 0
        and (any(label not in content_labels for label in prev_label_counts)
             or (isinstance(raw_census, dict)
                 and any(label not in content_labels
                         for label in dropped_labels))))
    # ⛔ THE `Meta` SIGNAL IS EMITTED WHERE IT IS TRUE — inside the `steady-0`
    # return below, never here (#12136 review round 13, P2). At this point the
    # outcome is not decided: the 0-node arm may fire (a coerced/unknown prior
    # total) and the per-label guard may still breach `Meta` and DELETE this
    # run's archive. A warning emitted here said "does NOT accuse" on both of
    # those paths.
    meta_census_without_a_total = (
        node_count_usable and prev_node_count == 0
        and "Meta" in prev_label_counts
        and not content_census_without_a_total)
    # The prior TOTAL is unknown if any unreadable shape applies. Report it as
    # unknown (never a fabricated `0`) wherever the total is used.
    prior_total_unknown = (
        node_count_unreadable
        or state_object_unparsable
        or content_census_without_a_total)
    if state_object_unparsable:
        # ⛔ PRESENT BUT UNPARSABLE is the OTHER corruption shape, and the
        # field-level gate above cannot see it: `_read_json` returns `{}` for a
        # truncated/partial `state.json` and for a non-dict top level, exactly as
        # it does for an absent one. Without this branch the most plausible real
        # corruption (a partial write) would run the guards blind with no signal
        # at all — and the runbook tells operators this line IS the signal.
        logger.warning(
            "baseline state for %s/%s is not readable (the state object exists "
            "but does not parse as a JSON object) — coerced to no baseline; the "
            "baseline guards do not compare on THIS sweep, and an ACCEPTED "
            "(non-empty) sweep overwrites it with a clean census, so a drop "
            "landing in this sweep is NOT accused. An unparsable baseline on a "
            "0-node sweep is reported as DATA_LOSS_CANDIDATE, never skipped as "
            "steady-0", org_id, graph_id)
    elif unusable_fields:
        # ⚠️ LOUD, because the coercion is a one-sweep BLIND SPOT, not a repair:
        # with `prev_label_counts` dropped the per-label guard does not run at
        # all, and an accepted sweep re-stamps the post-drop census — so a drop
        # landing in THIS sweep is neither accused nor kept (the #14956 class).
        # A silent coercion would make a corrupt baseline look like a clean one.
        logger.warning(
            "baseline state for %s/%s is not readable (node_count=%r, "
            "label_counts=%r) — coerced to node_count=%d and %d usable label "
            "counts (dropped: %s); the baseline guards do not compare against "
            "an unreadable value on THIS sweep, and the accepted sweep "
            "re-stamps a clean census, so a drop landing in THIS sweep is NOT "
            "accused. A DROPPED label is not compared this sweep — the "
            "remaining labels still are. An unreadable prior COUNT on a 0-node "
            "sweep is reported as DATA_LOSS_CANDIDATE, never skipped as "
            "steady-0",
            org_id, graph_id, prior.get("node_count"),
            raw_census, prev_node_count, len(prev_label_counts),
            dropped_text)

    # ── #12136: WHICH content definition produced the baseline census this
    # sweep is about to compare against. Stamped on every accepted run and
    # compared here, so a FUTURE predicate/skip-set change is measurable as a
    # definition change instead of reading as a 100% loss of every label it
    # stops counting. A baseline with NO stamp (every production baseline at
    # deploy time, and any written by a host that predates this field) yields
    # `definition_changed = False`: the stamp must never license a RETROACTIVE
    # migration, only make forward changes detectable. ──
    baseline_provenance = prior.get(_LABEL_COUNTS_PROVENANCE_KEY)
    # ⛔ "Usable" means a dict carrying a NON-EMPTY STRING digest, not merely a
    # truthy value (review P3). `bool(stamp) and stamp.get("digest") != digest`
    # would read `{"digest": None}` (or a missing/int digest) as a DIFFERENT
    # definition and grant the blanket reprieve — the opposite of the
    # conservative meaning, over a possibly real loss. Anything that is not a
    # usable stamp is normalised to `{}` = LEGACY (absent provenance), which
    # licenses no migration. The same guard keeps `.get` below from raising out
    # of the sweep on a non-dict stamp, which per-graph isolation would turn into
    # `status: error` on every sweep of that graph.
    if not (
        isinstance(baseline_provenance, dict)
        and isinstance(baseline_provenance.get("digest"), str)
        and baseline_provenance["digest"]
    ):
        baseline_provenance = {}
    provenance = _label_counts_provenance()
    definition_changed = (
        bool(baseline_provenance)
        and baseline_provenance.get("digest") != provenance["digest"]
    )
    # #14951: the overall >50% / >0 → 0 guards keep firing across a definition
    # change (they are the total-wipe line, so no reprieve), but when the
    # baseline is stamped with a DIFFERENT definition they NAME it in the
    # incident detail and response — otherwise a definition-change drop is
    # indistinguishable from a real loss at the consumer.
    definition_change_detail = (
        {"baseline": baseline_provenance.get("digest"),
         "now": provenance["digest"]}
        if definition_changed else None
    )

    # ── Query per-label counts (before dump — same snapshot window). ──
    label_counts: dict[str, int] = {}
    label_census_ok = True
    try:
        label_counts = query_label_counts(g)
    except Exception:
        label_census_ok = False
        logger.warning("per-label count query failed for %s — continuing", graph_name)

    # ── #8660: read the graph's completed-repair count in the SAME snapshot
    # window as the label census, and persist it on this accepted backup. The
    # guard explains a label drop only up to the repairs that landed SINCE the
    # baseline, so the baseline must carry this count or every repair would
    # keep explaining one future loss per sweep forever. A pre-#8660 baseline
    # has no count, so the window falls back to the repair's stamp time against
    # the baseline's `updated_at` — and closes if even that is unusable. A read
    # failure carries a PRIOR value forward and closes the window; with no
    # prior value there is nothing to carry, so the field is left unrecorded
    # (never a fabricated 0) and the stamp fallback stays in force. ──

    completed_repairs, repairs_since_baseline = _repair_count_and_window(g, prior)

    # Pre-dump breach decision: the SAME helper the post-dump guard uses. When
    # a non-empty breach is already certain before the dump, upload straight to
    # ``quarantine/`` — avoiding an upload+delete churn into the locked
    # ``backups/`` pool under R2 Object Lock (a post-dump catch still copies
    # and verifies out of ``backups/`` via ``_quarantine_uploaded``).
    predump_decision = _evaluate_nonempty_data_loss_guard(
        node_count=content_count,
        label_counts=label_counts,
        prev_node_count=prev_node_count,
        prev_label_counts=prev_label_counts,
        label_census_ok=label_census_ok,
        definition_changed=definition_changed,
        definition_change_detail=definition_change_detail,
        repairs_since_baseline=repairs_since_baseline,
        node_count_usable=node_count_usable,
        prior_total_unknown=prior_total_unknown,
    )
    predump_breach = content_count > 0 and (
        predump_decision["overall_fire"] or predump_decision["label_fire"])
    upload_prefix = "quarantine" if predump_breach else "backups"

    # ── Dump via the shipped pipeline (registry-stream-key, not GH-key, #661). ──
    proj = SimpleNamespace(g=g)
    if not config.registry_stream_key or len(config.registry_stream_key) != 32:
        return {"status": "error", "org_id": org_id, "graph_id": graph_id,
                "error": "REGISTRY_STREAM_KEY missing or invalid — fail-closed (#661)"}
    try:
        manifest = create_backup(
            proj, registry, storage,
            org_id=org_id, graph_name=graph_name, graph_id=graph_id,
            key=config.registry_stream_key, prefix=upload_prefix,
            max_bytes=config.size_guard_max_bytes,
        )
    except BackupSizeExceeded as exc:
        incidents.append(
            {
                "kind": KIND_SIZE_GUARD_ABORT,
                "org_id": org_id,
                "graph_id": graph_id,
                "detail": {
                    "count": count,
                    "max_bytes": config.size_guard_max_bytes,
                    "graph_name": graph_name,
                    "reason": str(exc),
                },
            }
        )
        return {
            "status": "aborted_size_guard",
            "org_id": org_id,
            "graph_id": graph_id,
            "count": count,
        }
    except Exception as e:
        # #6977: the dump is the sweep's LONGEST read, so a teardown is likelier
        # here than at the count — and it must not be read as a data finding
        # either. Not re-issued: `create_backup` uploads before it can fail, so a
        # second attempt is not the same no-side-effect read the count is.
        return _graph_read_error(org_id, graph_id, e)

    # ── P0 guard: the manifest must name the seam-derived graph and carry data.
    # The graph name comes from the sweep list seam (registry: org_{id};
    # Supabase: teams.graph_name — #669), so this is a broken-pipeline tripwire
    # rather than an independent wrong-graph detector — the independent teeth
    # are the non-empty requirement plus the restore-time isolation checks
    # (review P2-1). ──
    if manifest.get("graph_name") != graph_name:
        backup_id = manifest.get("backup_id", "")
        if backup_id:
            _delete_uploaded(storage, org_id, backup_id, prefix=upload_prefix)
        incidents.append(
            {
                "kind": KIND_P0_GUARD_FAIL,
                "org_id": org_id,
                "graph_id": graph_id,
                "detail": {
                    "manifest_graph_name": manifest.get("graph_name"),
                    "node_count": manifest.get("node_count"),
                },
            }
        )
        return {"status": "p0_guard_failed", "org_id": org_id, "graph_id": graph_id}

    # #3030 (review): record that the guard demonstrably RAN and PASSED. Callers
    # must never infer this from a graph being present in the results map — a
    # graph whose dump errored, was aborted by the size guard, or never resolved
    # returns BEFORE this line, so "present" does not mean "checked".
    p0_checked = True

    node_count = int(manifest["node_count"])

    # #13094 P0 hazard 2: in ``record_only`` the strip's removal of the change
    # feed is PLANNED. The shared guard decision carries the retired-feed count
    # and the explained previous total, computed before the empty-content arm so
    # a graph whose remaining content WAS the change feed reaches
    # `node_count == 0` and would NOT file a false `KIND_DATA_LOSS_CANDIDATE`.
    decision = _evaluate_nonempty_data_loss_guard(
        node_count=node_count,
        label_counts=label_counts,
        prev_node_count=prev_node_count,
        prev_label_counts=prev_label_counts,
        label_census_ok=label_census_ok,
        definition_changed=definition_changed,
        definition_change_detail=definition_change_detail,
        repairs_since_baseline=repairs_since_baseline,
        node_count_usable=node_count_usable,
        prior_total_unknown=prior_total_unknown,
    )
    retired_graph_events = decision["retired_graph_events"]
    effective_prev_count = decision["effective_prev_count"]

    # ── Empty-content transition guard (no state.json write on fire). ──
    if node_count == 0:
        # An empty archive is never a usable backup — remove it either way,
        # from whichever prefix this run uploaded it to (never quarantine).
        _delete_uploaded(storage, org_id, manifest.get("backup_id", ""),
                         prefix=upload_prefix)
        # ⛔ THE TRANSITION TEST IS `> 0`, SO A COERCED COUNT MUST BE ITS OWN ARM
        # (#12136 review round 2). `_coerce_state_count` reads a present-but-
        # unreadable prior count as 0, and this branch returns BEFORE the state
        # write — so treating that as "steady-0" skipped the graph silently on
        # EVERY later sweep (the corrupt value is never replaced), and
        # `empty_skipped` is not `error`, so `graph_error_streaks` did not carry
        # it either. A total wipe of a graph whose baseline cannot be read is
        # exactly the finding this guard exists for: report it, and say plainly
        # that the prior total is UNKNOWN rather than fabricating a `0`/`100%`.
        # ⛔ THE TEST IS THE *EXPLAINED* PREVIOUS TOTAL (review P2). With the
        # changed feed retired, `effective_prev_count == 0` means the whole
        # node population this baseline counted WAS the `:GraphEvent` label — so
        # ">0 then 0" is the cutover, not a wipe. Kept as its own arm rather than
        # widened: `prior_total_unknown` still fires, because a baseline nobody
        # can read is not an explanation.
        if effective_prev_count > 0 or prior_total_unknown:
            # ⛔ ONE gate for all three fields: `previous_unreadable` means the
            # prior total is UNKNOWN, so a `previous: 0` (or a `drop_pct: 100`
            # derived from it) beside it would read as a measured wipe from
            # empty — the same fabrication the readable-count arm avoids
            # (#12136 review round 10).
            total_known = node_count_usable and not prior_total_unknown
            transition: dict[str, Any] = {
                "previous": effective_prev_count if total_known else None,
                "now": 0,
                "drop_pct": 100 if total_known else None,
            }
            if prior_total_unknown:
                transition["previous_unreadable"] = True
            if definition_change_detail is not None:
                # #14951: keep the fire (total-wipe line) but make the
                # definition change distinguishable from a real loss.
                transition["definition_changed"] = definition_change_detail
                logger.warning(
                    "overall loss guard on %s/%s (>0 -> 0) fired across a "
                    "content definition change (baseline %s, now %s) — the "
                    "census is not comparable across definitions, so this may "
                    "be the definition change itself rather than a loss "
                    "#14951", org_id, graph_id,
                    definition_change_detail["baseline"],
                    definition_change_detail["now"])
            # A >0 → 0 transition is the #101-empty class: incident, not signal.
            incidents.append(
                {
                    "kind": KIND_DATA_LOSS_CANDIDATE,
                    "org_id": org_id,
                    "graph_id": graph_id,
                    "detail": transition,
                }
            )
            return {"p0_checked": p0_checked, "status": "data_loss_candidate", "org_id": org_id,
                    "graph_id": graph_id, "node_count": 0,
                    **({"definition_changed": definition_change_detail}
                       if definition_change_detail is not None else {})}
        # Steady-0 (chronic empty org) is a signal, never an incident. This is
        # the ONLY place the `Meta` trade can be stated truthfully: the 0-node
        # arm did not fire, and the per-label guard is not reached (this return
        # precedes it), so nothing on this sweep accuses anything.
        if meta_census_without_a_total:
            logger.warning(
                "baseline state for %s/%s carries node_count=0 with a `Meta` "
                "entry (%r): a keyed FTS marker and a CONTENT Meta wiped while "
                "the census was read are indistinguishable, and this sweep "
                "accepts the graph as steady-0 — treat a `Meta` drop as "
                "POSSIBLY MASKED and re-baseline if the graph ever held a "
                "keyless `Meta`", org_id, graph_id, prev_label_counts)
        return {"p0_checked": p0_checked, "status": "empty_skipped", "org_id": org_id,
                "graph_id": graph_id, "node_count": 0}
    if retired_graph_events:
        logger.warning(
            "backup sweep %s/%s: %d `:GraphEvent` node(s) are absent because this "
            "box is on the record_only cutover rung — excluded from the total-drop "
            "guard (the baseline's other %d node(s) are still guarded) #13094",
            org_id, graph_id, retired_graph_events, effective_prev_count)
    if decision["overall_fire"]:
        backup_id = manifest.get("backup_id", "")
        overall_detail = dict(decision["overall_detail"])
        overall_detail["quarantined_backup_id"] = backup_id
        if definition_change_detail is not None:
            # #14951: keep the fire (total-wipe line) but make the definition
            # change distinguishable from a real loss.
            logger.warning(
                "overall loss guard on %s/%s (>50%% drop) fired across a "
                "content definition change (baseline %s, now %s) — the "
                "census is not comparable across definitions, so this may be "
                "the definition change itself rather than a loss #14951",
                org_id, graph_id, definition_change_detail["baseline"],
                definition_change_detail["now"])
        _pin_prior_healthy_backup(storage, org_id, graph_id, prior, now=now)
        incidents.append(
            {
                "kind": KIND_DATA_LOSS_CANDIDATE,
                "org_id": org_id,
                "graph_id": graph_id,
                "detail": overall_detail,
            }
        )
        _quarantine_snapshot(storage, org_id, graph_id, backup_id, config,
                             upload_prefix)
        return {"p0_checked": p0_checked, "status": "data_loss_candidate", "org_id": org_id,
                "graph_id": graph_id, "node_count": node_count,
                "quarantined_backup_id": backup_id,
                **({"definition_changed": definition_change_detail}
                   if definition_change_detail is not None else {})}

    # ── Per-label drift guard (#661): fires when the overall >50% ratio is
    # quiet but a low-count label took a hit (e.g. invitations). The decision
    # comes from the SAME shared helper the pre-dump branch used. ──
    explained_breaches = decision["explained_breaches"]
    structural_breaches = decision["structural_breaches"]
    definition_skipped = decision["definition_skipped"]
    explained_accepted: dict[str, dict[str, Any]] = {}
    if decision["graph_event_breach_removed"]:
        logger.warning(
            "backup sweep %s/%s: per-label drift on `%s` NOT accused — the "
            "label was retired by the record_only cutover (%d node(s) in the "
            "baseline, 0 now); every other label is still evaluated #13094",
            org_id, graph_id, _GRAPH_EVENT_LABEL, retired_graph_events)
    if definition_skipped:
        logger.warning(
            "per-label drift on %s/%s NOT evaluated: the baseline's "
            "content definition (%s) is not this sweep's (%s) — a "
            "cross-definition comparison cannot tell a real drop from "
            "the definition change, so the baseline is to be "
            "re-established (the accept path logs it, and only a sweep "
            "that WRITES state does); breaches not accused: %s",
            org_id, graph_id, baseline_provenance.get("digest"),
            provenance["digest"],
            ", ".join(sorted(definition_skipped)))
    elif structural_breaches:
        logger.warning(
            "per-label drift on %s/%s names labels the CURRENT "
            "content predicate excludes (%s) — pre-#8595 baseline, "
            "NOT accused this sweep (they leave the baseline only "
            "if this sweep is accepted)",
            org_id, graph_id,
            ", ".join(sorted(structural_breaches)))
    if decision["label_fire"]:
        backup_id = manifest.get("backup_id", "")
        detail = dict(decision["label_detail"])
        detail["quarantined_backup_id"] = backup_id
        _pin_prior_healthy_backup(storage, org_id, graph_id, prior, now=now)
        incidents.append(
            {
                "kind": KIND_DATA_LOSS_CANDIDATE,
                "org_id": org_id,
                "graph_id": graph_id,
                "detail": detail,
            }
        )
        _quarantine_snapshot(storage, org_id, graph_id, backup_id, config,
                             upload_prefix)
        return {"p0_checked": p0_checked, "status": "data_loss_candidate", "org_id": org_id,
                "graph_id": graph_id, "node_count": node_count,
                "quarantined_backup_id": backup_id}
    # Every breach was an audited repair's own removal (or none). If a pre-dump
    # check uploaded this snapshot to ``quarantine/`` and the graph recovered
    # mid-dump so post-dump accepted it, promote it to ``backups/`` BEFORE
    # mirroring or writing ``state.json`` (never leave latest_object_key
    # pointing at a non-existent ``backups/`` object).
    if upload_prefix == "quarantine":
        backup_id = manifest.get("backup_id", "")
        promoted = _move_backup_prefix(
            storage, backup_id, src_prefix="quarantine", dst_prefix="backups")
        if not promoted:
            err = RuntimeError(
                f"mid-dump recovery archive {backup_id} could not be promoted "
                "from quarantine/ to backups/")
            result = _graph_read_error(org_id, graph_id, err)
            result["p0_checked"] = p0_checked
            return result
    explained_accepted = explained_breaches

    # ── #2319 geo-mirror (env-guarded second-store copy): an ACCEPTED
    # archive (every guard passed) is copied to the mirror store and
    # read-back sha256-verified against its manifest. The primary backup is
    # already durable — a mirror failure must never fail it — but it IS a
    # durability-policy breach when BACKUP_MIRROR_ENABLED=true, so it is
    # reported LOUD (per-graph error + streak on /status last_sweep; the next
    # run re-mirrors a fresh archive once the mirror is healthy).
    if mirror is not None:
        try:
            mirror_result = mirror_backup(storage, mirror, manifest["backup_id"])
        except Exception as e:
            logger.exception(
                "mirror of %s/%s failed (primary backup durable): %s",
                org_id, graph_id, e)
            result = _graph_read_error(
                org_id, graph_id, e)
            result["p0_checked"] = p0_checked
            result["error"] = f"backup accepted but mirror failed: {e}"
            return result
    else:
        mirror_result = None

    state = {
        "source": "backup",
        "latest_backup_at": manifest.get("created_at"),
        "latest_object_key": f"backups/{manifest.get('backup_id')}/dump.enc",
        "node_count": node_count,
        "counts": {"nodes": node_count, "edges": manifest.get("edge_count")},
        "label_counts": label_counts,
        # #12136: the content definition `label_counts` above was measured with.
        # Stamped on every write so a FUTURE change to that definition is
        # detectable at the consumer, instead of being permanently
        # indistinguishable from a 100% data loss.
        _LABEL_COUNTS_PROVENANCE_KEY: provenance,
        # #8660: the completed-repair count at THIS baseline — the reference the
        # next sweep measures `repairs_since_baseline` against. Written ONLY
        # when the count is known: on a legacy baseline whose count could not be
        # read, omitting the key keeps the timestamp fallback in force, whereas
        # writing 0 would turn it into a 0 baseline and re-open the window.
        **({_COMPLETED_REPAIRS_KEY: completed_repairs}
           if completed_repairs is not None else {}),
        # graph_name names the dumped FalkorDB graph — the watcher uses the
        # DEFAULT graph's state graph_name to disambiguate legacy flat
        # manifests (custom-era on-demand dumps must not gate org freshness).
        "graph_name": graph_name,
        "graph_id": graph_id,
        "updated_at": now.isoformat(),
    }
    # ── Persist per-graph state (counts feed the transition guard next run).
    # The default graph ALSO mirrors the legacy org-level file (the pre-#2313
    # consumers — watcher staleness, GET /backups summary, re-baseline —
    # read it until Tasks 4/5 move them per-graph; the mirror keeps them
    # truthful about the default graph in the same PR). ──
    _write_json(storage, _graph_state_key(org_id, graph_id), state)
    if graph_id == "default":
        _write_json(storage, f"{_TEAM_STATE_PREFIX}{org_id}/state.json", state)
    # ── #12136: the accept-path claims go HERE, after the WRITE (#12136 review
    # P2, twice). "archive kept, baseline advances" is a statement about state
    # that has been persisted, and everything between the guards and this point
    # can still abandon the sweep without persisting it: a fire returns early,
    # the #2319 mirror leg returns `_graph_read_error` on a copy/verify failure,
    # and a raise from `_write_json` itself unwinds to per-graph isolation. A
    # claim logged before any of those tells an operator the baseline moved when
    # it did not — and a legacy baseline then re-detects and re-logs it hourly.
    # ⛔ GATED ON `definition_skipped`, NOT `definition_changed` (#12136 review
    # round 10). A definition change that breaches nothing is silent by design —
    # the response field `label_drift_provenance_changed` is gated on the same
    # map, and the module docstring says exactly that ("a definition change that
    # breaches nothing reports nothing, which is correct — nothing was
    # accused"). Logging on `definition_changed` emitted "per-label drift on …"
    # with an EMPTY accusation list on two accepted shapes — a digest change
    # that moved no label past its threshold, and any sweep whose census read
    # failed — asserting a drift the guard never found, in the grep surface the
    # runbook points operators at.
    if definition_skipped:
        logger.warning(
            "per-label drift on %s/%s: baseline re-established under content "
            "definition %s (was %s) — archive kept, baseline advances; "
            "breaches not accused: %s",
            org_id, graph_id, provenance["digest"],
            baseline_provenance.get("digest"),
            ", ".join(sorted(definition_skipped)))
    if structural_breaches:
        logger.warning(
            "per-label drift on %s/%s: migrated %s — pre-#8595 bookkeeping "
            "left with the baseline; archive kept, baseline advances",
            org_id, graph_id, ", ".join(sorted(structural_breaches)))
    if explained_accepted:
        logger.warning(
            "per-label drift on %s/%s is explained by a stamped onboarding "
            "repair — accepted, baseline advances: %s",
            org_id, graph_id, explained_accepted)

    # ── Retention (per-graph pool; the default graph's nested pool plus the
    # org-wide legacy flat drain in _sweep_org). ──
    try:
        deleted = prune_backups(
            storage, org_id,
            keep_daily=config.retention_daily,
            keep_weekly=config.retention_weekly,
            keep_hourly=config.retention_hourly,
            graph_id=graph_id,
            pinned_ids=read_pinned_backup_ids(storage, org_id, graph_id),
        )
    except Exception as e:
        logger.warning("prune failed for %s: %s", graph_name, e)
        deleted = []

    return {
        "p0_checked": p0_checked,
        "status": "backed_up",
        "org_id": org_id,
        "graph_id": graph_id,
        "node_count": node_count,
        "pruned": len(deleted),
        "mirror": mirror_result,
        # #5062: the destination's read-back coverage. `backed_up` is reachable
        # only through a create_backup whose ledger was read back verified, so
        # this is evidence, not a restatement of the writer's counters.
        "coverage": manifest.get("coverage"),
        # #8660: present ONLY when an audited repair explained a per-label drop
        # on this backup — the archive was accepted anyway and the baseline
        # advanced. Absent on an ordinary backed-up run, so its presence in the
        # sweep RESPONSE is the signal; /status does not carry per-graph
        # results, so the WARNING emitted above is the app-log trace.
        **({"label_drift_explained": explained_breaches}
           if explained_breaches else {}),
        # #12136 (1): present ONLY when a per-label breach named a label the
        # CURRENT content predicate excludes, and was migrated past (the archive
        # was kept and the baseline advanced). Its presence is the signal that a
        # legacy baseline was carried forward; /status does not carry per-graph
        # results, so the WARNING emitted above is the app-log trace.
        **({"label_drift_structural_migrated": structural_breaches}
           if structural_breaches else {}),
        # #12136 (2): present ONLY when the baseline's content definition
        # differed from this sweep's, so the per-label guard was not evaluated
        # and the baseline was re-established instead. Names the two digests and
        # the breaches that were NOT accused, so a definition change is
        # auditable after the fact rather than looking like a quiet acceptance.
        **({"label_drift_provenance_changed": {
              "baseline": baseline_provenance.get("digest"),
              "now": provenance["digest"],
              "label_breaches": definition_skipped,
           }}
           if definition_skipped else {}),
    }


def _sweep_org(
    *,
    db,
    registry,
    storage,
    config: BackupConfig,
    org_id: str,
    now: datetime,
    incidents: list[dict[str, Any]],
    mirror=None,
) -> dict[str, Any]:
    """Sweep ONE org's active graphs (default + customs) (#2313).

    Returns the org summary — the DEFAULT graph's result (back-compat: the
    org-level result was the default graph pre-#2313) with a ``graphs``
    sub-map of per-graph results, plus a per-org legacy-flat-pool drain
    (pre-#2313 org-level R2 objects are only pruned org-wide — nested
    per-graph keys are never touched by an org-wide prune).
    """
    try:
        graphs = _sweep_graph_list(registry, org_id)
    except Exception as e:
        # #6977, one level up from the per-graph arm: a graph-list read that
        # dies on a torn-down connection is a TRANSPORT failure, not a finding
        # about the org's data — and this is the path where the class matters
        # most, because NOTHING of the org was even attempted. Classified HERE
        # rather than at the consumer: `run_backup_sweep`'s org arm carries
        # `error_kind` through, and a consumer-side branch that no producer
        # ever feeds is dead code that reads as coverage (#12136, round-3).
        failure: dict[str, Any] = {"status": "error", "org_id": org_id,
                                   "error": str(e), "resolution": True}
        if is_instance_unavailable(e):
            failure["error_kind"] = "transport"
        return failure

    graph_results: dict[str, Any] = {}
    any_backed_up = False
    for graph in graphs:
        try:
            gr = _backup_graph(
                db=db, registry=registry, storage=storage, config=config,
                org_id=org_id, graph=graph, now=now, incidents=incidents,
                mirror=mirror,
                alias_ids=tuple(graph.get("alias_ids") or ()),
            )
        except Exception as e:  # per-graph isolation: one bad graph never
            # aborts the org's other graphs (review P3-2)
            logger.exception("sweep of %s/%s failed: %s", org_id,
                             graph.get("graph_id"), e)
            gr = {"status": "error", "org_id": org_id,
                  "graph_id": graph.get("graph_id"), "error": str(e)}
        graph_results[graph["graph_id"]] = gr
        if gr.get("status") == "backed_up":
            any_backed_up = True

    # ── #5331: storage metering — ONE reading per ORG per period, over the SUM
    #    of this org's graphs. Deliberately here and not in `_backup_graph`:
    #    the ledger is a per-(org, period) gauge, so per-graph writes would let
    #    the last graph visited overwrite the org's true figure. Independent of
    #    the per-graph size guard, so oversized graphs are still measured.
    storage_reading, per_graph_mb = _record_org_storage(db, org_id, graphs)
    if storage_reading is not None and getattr(storage_reading, "ok", False):
        # #15576: maintain eviction headroom on the hourly cadence too. Best-
        # effort — a drain fault must never fail a backup sweep.
        try:
            from . import projection_eviction

            projection_eviction.run_sweep_eviction_if_needed(
                db, registry, org_id=org_id,
                total_mb=float(storage_reading.total_mb),
                per_graph_mb=per_graph_mb)
        except Exception:
            logger.warning(
                "sweep eviction check failed for %s — continuing", org_id,
                exc_info=True)

    # Legacy flat-pool drain: pre-#2313 org-level artifacts (and any
    # straggler from pre-T5 on-demand endpoints) are pruned org-wide under
    # the same retention policy. Nested per-graph keys are never touched
    # here. The drain runs ONLY when the DEFAULT graph backed up this pass —
    # the pre-#2313 prune that managed the flat pool ran exactly on a
    # successful default dump. A default stuck in data-loss/error keeps its
    # last-known-good flat archives for restore/forensics instead of the
    # drain time-eroding the recovery source.
    default_status = graph_results.get("default", {}).get("status")
    # #2370: classify the flat pool every run and persist the index (one
    # object the watcher/list read instead of per-manifest downloads / CP
    # reverse lookups). Classification itself lists + reads the flats once
    # per run — cheap at hourly cadence.
    flats = _classify_flat_pool(storage, org_id, graphs)
    if default_status == "backed_up":
        try:
            prune_backups(
                storage, org_id,
                keep_daily=config.retention_daily,
                keep_weekly=config.retention_weekly,
                keep_hourly=config.retention_hourly,
                pinned_ids=read_pinned_backup_ids(storage, org_id, "default"),
            )
        except Exception as e:
            logger.warning("legacy team-level prune failed for %s: %s",
                           org_id, e)
    else:
        # #2370 indicator 4: while the default is failing (drain frozen to
        # protect its last-good archives), C5-era custom FLAT dumps are pure
        # duplicates of the custom's own nested pool (kept under the same
        # retention in _backup_graph) — prune them regardless of default
        # health. Only flats of ACTIVE customs that backed up this pass are
        # touched (nested copy confirmed); unresolvable/deleted-graph flats
        # stay (their disposition is #2304's purge decision).
        for bid, meta in list(flats.items()):
            gid = meta.get("graph_id") or ""
            if (gid and gid != "default"
                    and graph_results.get(gid, {}).get("status") == "backed_up"):
                if bid in read_pinned_backup_ids(storage, org_id, gid):
                    continue
                # ONE delete implementation and ONE object set (#5062 review
                # F4): the flat pool's objects are the same suffixes as a
                # nested archive's, so this must not carry its own hardcoded
                # pair — a flat artifact that carried a ledger.json would
                # otherwise be orphaned here.
                _delete_backup_objects(storage, bid)
                flats.pop(bid, None)
    # #2466: the sweep's index write reconciles purge-erased flat bids (a
    # stale reclassification must never resurrect deleted objects) and prunes
    # aged ghost records.
    try:
        _write_flat_index_filtered(storage, org_id, flats)
    except Exception as e:
        logger.warning("legacy flat index write failed for %s: %s",
                       org_id, e)

    default = graph_results.get("default", {})
    org_res = dict(default)
    org_res["org_id"] = org_id
    org_res["graphs"] = graph_results
    # Back-compat status: an org is backed_up iff its default graph was
    # (the pre-#2313 semantics); ``graphs`` carries per-graph detail.
    org_res["status"] = (
        default.get("status") if default else ("backed_up" if any_backed_up else "error")
    )
    return org_res


# ── #2317 scheduled-restore-drill archive selection ───────────────────────
# The scheduled (monthly, unattended) drill restores the OLDEST eligible
# archive into _drill_* scratch. Selection is a pure storage walk (no
# control-plane query): only NESTED per-graph pools qualify
# (backups/{org}/{graph}/{ts}_{rnd}/dump.enc — 5 key segments). Legacy
# FLAT 4-segment artifacts are excluded: their key shape does not name a
# graph, and the operator-invoked drill surface already covers the pre-#2313
# shapes. The caller resolves each candidate through the ACTIVE-graph seam
# (tombstone guard), so a quarantined/deleted graph's archive is skipped,
# never drilled (#2304).


def list_drill_candidates(storage, *, max_candidates: int = 8) -> list[dict[str, Any]]:
    """Oldest-first eligible nested archives across all orgs.

    Returns candidate rows ``[{org_id, graph_id, backup_key, created_at}]``
    sorted by manifest ``created_at`` ascending (oldest first). Dumps with an
    unreadable/missing manifest are skipped (restore_backup manifest-verifies
    whatever is drilled anyway). Raises RuntimeError on a storage-list
    failure — the caller must never guess an empty archive set off a failed
    read (the same never-confirm-empty invariant as the watcher).
    """
    from .hosted_backup import _parse_backup_key

    rows: list[dict[str, Any]] = []
    for key in storage.list("backups/"):
        if not key.endswith("/dump.enc"):
            continue
        if len(key.split("/")) != 5:  # backups/{org}/{graph}/{ts}_{rnd}/dump.enc
            continue  # legacy flat (4 segments) and any future shape
        try:
            org_id, graph_id, _ = _parse_backup_key(key)
        except ValueError:
            continue
        if not graph_id:
            continue
        try:
            manifest = _read_json(storage, key.replace("/dump.enc", "/manifest.json"))
        except Exception:
            continue  # no usable manifest — never a drill source
        created_at = str(manifest.get("created_at") or "")
        if not created_at:
            continue
        rows.append(
            {
                "org_id": org_id,
                "graph_id": graph_id,
                "backup_key": key,
                "created_at": created_at,
            }
        )

    def _sort_key(row: dict[str, Any]):
        try:
            ts = datetime.fromisoformat(row["created_at"])
        except ValueError:
            ts = datetime.min.replace(tzinfo=UTC)
        return (ts, row["backup_key"])

    rows.sort(key=_sort_key)
    return rows[:max_candidates]


def resolve_active_graph(source, org_id: str, graph_id: str) -> dict[str, Any]:
    """Resolve a restore/re-baseline target graph to its ACTIVE sweep row.

    #2313 Task 5 tombstone guard: a restore target must be an ACTIVE graph
    of the org. The sweep list (``_sweep_graph_list``) contains ONLY active
    graphs — deleted (tombstoned/quarantined, #2304) and unknown graphs are
    absent, so resolution failure refuses the op with a clear error instead of
    swapping an archive into a quarantined or unregistered namespace. The
    default graph is always present (synthesized; never deletable).

    Returns the row (graph_id/kind/namespace/graph_name). Raises ValueError
    for deleted/unknown graphs (never RuntimeError — a MISSING graph is a
    client error, not a control-plane failure).
    """
    invalid_seen = False
    invalid_reason = None
    for row in _sweep_graph_list(source, org_id):
        if row.get("_invalid"):
            # #15138: an `_invalid` row is a ROW DEFECT (an id-shaped namespace),
            # not a deleted graph. Skipping it silently made this raise
            # "deleted or unknown" for a graph that is active and exists, and
            # sent the operator looking for a tombstone instead of the column.
            if row.get("graph_id") == graph_id:
                invalid_seen = True
                invalid_reason = row.get("_invalid_reason")
            continue
        if row["graph_id"] == graph_id or graph_id in (row.get("alias_ids") or ()):
            return row
    if invalid_seen:
        if invalid_reason:
            raise ValueError(
                f"graph {graph_id!r} is ACTIVE but its row is invalid "
                f"({invalid_reason}) -- so the sweep cannot dump or measure it; "
                f"repair that row first (#15138)")
        raise ValueError(
            f"graph {graph_id!r} is ACTIVE but its `public.graphs.namespace` is "
            f"not a storage name for THIS graph -- the row is id-shaped, it embeds "
            f"ANOTHER graph's id, or it carries no usable namespace at all -- so "
            f"the sweep cannot dump or measure it; repair that row first (#15138)")
    raise ValueError(
        f"graph {graph_id!r} is not an active graph of team {org_id} "
        "-- restore/re-baseline refused (deleted or unknown)"
    )


# #2560 (re-audit P3): ALL read-modify-write cycles on the global
# ops/state.json go through ONE lock — the purge's ghost-drop (#2471), the
# no-op merge-preserves, and the real-run roll-up otherwise interleave
# freely (a no-op that read state BEFORE a purge drop writes its stale
# merge back and resurrects the purged graph's streak keys forever).
_OPS_STATE_LOCK = threading.Lock()


def _noop_ops_state_write(storage, now: datetime,
                          *, source: str | None = None,
                          census_peak: int | None = None,
                          census_reseed: bool = False,
                          census_floor: int | None = None,
                          census_source: str | None = None) -> None:
    """#2560: write the merge-preserving no-op roll-up AFTER re-reading the
    state under _OPS_STATE_LOCK — a no-op run whose start-of-run read
    predates a concurrent purge's ghost-drop would otherwise resurrect the
    dropped keys. Serialized against the purge drop + real-run write.

    ``source`` is THIS no-op run's resolved dialect (see _noop_ops_state): it
    lands in ``last_run_source``, never in the preserved ``source``.

    ``census_peak`` (#8040) OVERRIDES the preserved high-water mark, and it must
    be passed ONLY for an operator ACCEPTANCE of a smaller population — a 0-org
    fleet is the #669 flip window's normal shape, and preserving the old peak
    there would fire a false collapse on the first unflagged run.

    ⛔ ``census_peak`` must NOT carry the caller's start-of-run reading for the
    ordinary no-op: the value this function preserves comes from the re-read
    UNDER THE LOCK. Passing the start-of-run value on every no-op return makes
    the peak last-writer-wins — a concurrent sweep that finished in the window
    would have its HIGHER peak silently lowered back, which is the one invariant
    (monotone) the whole guard rests on. Only an ACCEPTANCE (an operator ruling)
    or a definition RE-SEED (nothing comparable to keep) may lower it, and both
    are decisions the caller has already made for THIS run.

    ``census_floor`` is the different, SAFE half of that: seeded ONLY when the
    roll-up carries no peak at all, so there is nothing on disk to lower. It is
    what makes the deploy day work (see _noop_ops_state)."""
    with _OPS_STATE_LOCK:
        ops_state = read_ops_state(storage)
        _write_json(storage, OPS_STATE_KEY,
                    _noop_ops_state(ops_state, now, source=source,
                                    census_peak=census_peak,
                                    census_reseed=census_reseed,
                                    census_floor=census_floor,
                                    census_source=census_source))


def _noop_ops_state(ops_state: Any, now: datetime,
                    *, source: str | None = None,
                    census_peak: int | None = None,
                    census_reseed: bool = False,
                    census_floor: int | None = None,
                    census_source: str | None = None) -> dict[str, Any]:
    """#2412: a no-op run (0 eligible / 0 orgs) must NOT erase the last real
    run's roll-up — merge-preserve the #2372 sweep fields (last_sweep_at,
    graph_totals, graph_failures, graph_error_streaks) so /status last_sweep
    keeps showing the last REAL sweep and the cross-run error-streak
    bookkeeping survives no-op runs (the pre-#2412 code replaced the whole
    object, rendering last_sweep: None "sweep never ran" right after a
    healthy run).

    #2823 lineage: ``source`` is preserved with those OUTCOME fields because it
    describes the run they came from — the block is surfaced verbatim as
    /status last_sweep, so overwriting the dialect while keeping the previous
    run's timestamps/totals would claim the wrong lane produced them. This
    run's own dialect lands in the separate ``last_run_source`` field, so both
    questions are answerable from one object: "which lane produced the totals
    shown?" (``source``) and "which lane did the most recent run read?"
    (``last_run_source`` — equal to ``source`` after a real sweep)."""
    prev = ops_state if isinstance(ops_state, dict) else {}
    out = {"last_team_count": 0, "updated_at": now.isoformat()}
    for key in ("last_sweep_at", "graph_totals", "graph_failures",
                "graph_error_streaks", "source",
                # #8040: the census HIGH-WATERMARK is not a run outcome — it is
                # cross-run state the collapse guard reads. Dropping it here (as
                # the fixed key set did) let one no-op run erase the baseline and
                # silence the guard for every run after it, which is the
                # self-erasing shape this merge already exists to prevent.
                _CENSUS_PEAK_KEY, _CENSUS_PEAK_SOURCE_KEY):
        if key in prev:
            out[key] = prev[key]
    if census_peak is not None:
        # ACCEPTANCE: an explicit override — the only path allowed to LOWER the
        # high-water mark.
        out[_CENSUS_PEAK_KEY] = census_peak
        if census_source is not None:
            out[_CENSUS_PEAK_SOURCE_KEY] = census_source
    elif census_reseed:
        # A population-DEFINITION change re-seeds the watermark. ⛔ Applied only
        # while the on-disk value still carries the OTHER definition's stamp:
        # `_noop_ops_state_write` re-reads this object under `_OPS_STATE_LOCK`,
        # and a peer that wrote under THIS definition in the window must win —
        # otherwise the re-seed lowers a legitimate peak to 0, which is the
        # last-writer-wins shape the under-lock re-read exists to close (and it
        # fails toward SILENCE, the wrong direction).
        prior_stamp = prev.get(_CENSUS_PEAK_SOURCE_KEY)
        if not (isinstance(prior_stamp, str) and prior_stamp == census_source):
            out[_CENSUS_PEAK_KEY] = 0
            if census_source is not None:
                out[_CENSUS_PEAK_SOURCE_KEY] = census_source
    elif census_floor is not None and _census_peak(prev) == 0:
        # ⛔ The gate is what the value READS AS, not whether the key is present:
        # `_census_peak` coerces an unusable value (non-numeric, `null`,
        # negative) to 0, so `{"census_peak": "112abc"}` is "no peak" to every
        # reader while key-presence calls it a peak. Gating on presence preserved
        # the garbage, this write zeroed `last_team_count`, and the next run's
        # floor `max(0, 0)` = 0 then re-baselined the watermark to the COLLAPSED
        # population — the same silent disarm the floor exists to prevent, and
        # silent end-to-end (the object parses, so `_read_ops_state_probed`
        # reports `unparsable=False` and neither the warning nor
        # `census_baseline_unparsable` fires). `_census_peak(prev) == 0` also
        # covers a genuine `0` on a fresh state, where seeding the count is
        # still the right answer.
        # ⛔ DEPLOY-DAY SEED, and it must NOT be dropped with the override: the
        # run's floor is `max(_census_peak(state), last_team_count)`, computed for
        # a state file that predates the watermark. This write also REWRITES
        # `last_team_count` (to 0, here), so a no-op that merely reads the floor
        # and does not persist it consumes the only copy — the next run then sees
        # a peak of 0, fails to fire, and `sweep_resolutions` clears a live
        # `ENUM_DELTA` while the fleet is still down by at least that much.
        # Seeding is safe
        # against the monotone invariant because a present, USABLE peak always
        # wins: nothing is seeded over the value a reader would honour (see the
        # gate below).
        out[_CENSUS_PEAK_KEY] = census_floor
        if census_source is not None:
            out[_CENSUS_PEAK_SOURCE_KEY] = census_source
    if source is not None:
        out["last_run_source"] = source
    elif "last_run_source" in prev:
        out["last_run_source"] = prev["last_run_source"]
    return out


def _drop_purged_graphs_from_ops_state(storage, org_id: str,
                                       graph_ids: set[str],
                                       *, now: datetime | None = None) -> None:
    """#2471: remove erased graphs from the ops-state roll-up
    (graph_failures entries + graph_error_streaks keys keyed
    "{org}:{gid}") so /status never references graphs the purge erased.
    Merge-preserving for every other field (mirror of _noop_ops_state).
    Best-effort under the purge's per-org lock; a racing real-run sweep
    converges on its own next pass (it only carries keys for graphs it
    attempted)."""
    if not graph_ids:
        return
    # #2560: the read→mutate→write runs under _OPS_STATE_LOCK so a no-op
    # sweep cannot interleave a stale merge-preserve write between the read
    # and the write (resurrecting the just-dropped keys).
    with _OPS_STATE_LOCK:
        try:
            prev = read_ops_state(storage)
        except Exception as e:
            logger.warning("purge ops-state read failed for %s: %s",
                           org_id, e)
            return
        if not isinstance(prev, dict) or not prev:
            # ⛔ `not prev` is not cosmetic (review R5-P2). `read_ops_state`
            # folds an UNPARSABLE object to `{}`, and the write below replaced
            # the whole object with its three graph fields — erasing
            # `census_peak`, `census_peak_source` and `last_team_count` and
            # leaving a VALID object behind. The next sweep's probe would then
            # see a well-formed roll-up, report NO corruption, read a peak of 0
            # and re-seed the watermark from that run's population: the silent
            # disarm this change exists to prevent, laundered through the purge
            # ride-along, which runs for every org that exists. There is nothing
            # to drop in an empty/absent object, so the only correct answer is
            # to write nothing and let the sweep's own loud corrupt arm report
            # the condition.
            return
        keys = {f"{org_id}:{gid}" for gid in graph_ids}
        failures = [
            f for f in (prev.get("graph_failures") or [])
            if not (isinstance(f, dict)
                    and f.get("org_id") == org_id
                    and str(f.get("graph_id") or "") in graph_ids)
        ]
        streaks = {
            k: v
            for k, v in (prev.get("graph_error_streaks") or {}).items()
            if k not in keys
        }
        try:
            prev["graph_failures"] = failures
            prev["graph_error_streaks"] = streaks
            prev["updated_at"] = (
                now or datetime.now(UTC)).isoformat()
            _write_json(storage, OPS_STATE_KEY, prev)
        except Exception as e:
            logger.warning("purge ops-state write failed for %s: %s",
                           org_id, e)


def run_backup_sweep(
    *,
    db,
    registry,
    storage,
    config: BackupConfig,
    org_ids: list[str] | None = None,
    lock_for: Callable[[str], Any] | None = None,
    now: datetime | None = None,
    mirror=None,
) -> dict[str, Any]:
    """Back up every org's knowledge graphs (default + custom, #2313).
    Returns the run result.

    ``lock_for`` is an optional per-org lock factory (the endpoint supplies
    the asyncio-lock seam); the sweep serializes each org's dump under it.

    ``mirror`` (#2319): optional second-store BackupStorage. When provided,
    every ACCEPTED archive is mirrored (copy + sha256 read-back verify) right
    after its guards pass; a mirror failure is reported per-graph as an error
    (loud — never silent) while the primary backup stays durable. Built by
    the endpoint from BACKUP_MIRROR_ENABLED + R2_MIRROR_* env; None keeps the
    sweep byte-for-byte mirror-free.

    When ``config.org_sweep_enabled`` is True, only Builder orgs (tier != 'free'
    AND backup_enabled) are enumerated (#655). A 0-eligible-orgs result files
    a deduplicated NO_ELIGIBLE_ORGS incident — the chronic-no-op alarm.
    """
    now = now or datetime.now(timezone.utc)  # noqa: UP017
    # #2823: record WHICH control plane this run enumerated. A wrong-dialect
    # read is otherwise indistinguishable from an empty deployment in every
    # run result — the reason this defect looked healthy for 31 days.
    resolved_source = source_dialect(registry)

    if org_ids is None:
        if config.org_sweep_enabled:
            try:
                org_ids = enumerate_eligible_orgs(registry)
            except RuntimeError as e:
                return {"status": "enum_failed", "error": str(e),
                        "teams_backed_up": 0, "source": resolved_source}
        else:
            try:
                org_ids = enumerate_orgs(registry)
            except RuntimeError as e:
                return {"status": "enum_failed", "error": str(e),
                        "teams_backed_up": 0, "source": resolved_source}

    incidents: list[dict[str, Any]] = []
    ops_state, ops_state_corrupt = _read_ops_state_probed(storage)
    # ⛔ PRESENT-but-UNUSABLE is a fourth condition, distinct from both absent and
    # unparsable, and it was the silent one: the object parses, so no flag fired,
    # yet the coercion below re-seeds the mark from today's population. See
    # `_int_field_usable`.
    # ⛔ Blindness is decided by the BASIS, never by a single field:
    # `census_peak = max(_census_peak(state), prev_team_count)` falls back to
    # `last_team_count`, so an unusable PEAK beside a usable count still compares
    # against real history (the previous run's count) — and an unusable
    # `last_team_count` beside a usable peak re-seeds nothing, because the peak
    # governs. Either way the run DID judge the census, so flagging it blind
    # would suppress `ENUM_DELTA` resolution under a warning naming a re-seed
    # that never happened (R7-P3, and its mirror). Only when BOTH fields are
    # unusable does this run re-seed the mark from today's population and lose
    # the collapse window.
    peak_field = ops_state.get(_CENSUS_PEAK_KEY)
    count_field = ops_state.get("last_team_count")
    peak_field_unusable = not _int_field_usable(peak_field)
    count_unusable = not _int_field_usable(count_field)
    peak_unusable = peak_field_unusable and count_unusable
    if peak_unusable:
        logger.warning(
            "ops state %s carries a non-numeric %s=%r and no usable "
            "last_team_count=%r — the census high-water mark is re-seeded from "
            "this run's population, so a collapse that happened while the field "
            "was unusable cannot be reported and the mark is not comparable to "
            "the one it replaces",
            OPS_STATE_KEY, _CENSUS_PEAK_KEY, peak_field, count_field)
    elif peak_field_unusable:
        # The mark itself is unreadable, but the FLOOR below rebuilds a real
        # baseline from the previous run's count. That is weaker than the
        # high-water mark (a collapse that predates that count is invisible
        # until the mark is restored), so it is a warning — but it is not
        # blindness, and the resolver must keep counting this run's evidence.
        logger.warning(
            "ops state %s carries a non-numeric %s=%r — the collapse guard "
            "falls back to last_team_count=%r for this run, so a collapse older "
            "than that count cannot be reported while the mark is unusable; the "
            "run still judged the census and is not blind",
            OPS_STATE_KEY, _CENSUS_PEAK_KEY, peak_field, count_field)
    elif count_unusable:
        # Same field class, different consequence: nothing is re-seeded, but the
        # zero-form edge test and the `last_run_count`/`basis` detail read 0, so
        # the operator is told what actually degraded — and the run is NOT marked
        # blind, because it did compare the peak.
        logger.warning(
            "ops state %s carries a non-numeric last_team_count=%r — it reads as "
            "0 for this run's baseline floor and for the incident detail's "
            "last_run_count, while %s=%r still governs the collapse guard",
            OPS_STATE_KEY, count_field, _CENSUS_PEAK_KEY, peak_field)
    # The blind-run flags, attached to EVERY return path: each names a different
    # operator action, so they are separate keys rather than one `_unparsable`
    # that would misdescribe two of the three.
    census_flags: dict[str, bool] = {}
    if ops_state_corrupt:
        census_flags["census_baseline_unparsable"] = True
    if peak_unusable:
        census_flags["census_baseline_unusable"] = True
    try:
        # Review R4-P3: a roll-up that PARSES but carries a non-numeric count is
        # not corruption (`_object_is_unparsable` is False for a valid object),
        # so it lands here — and `int("112abc")` would raise out of the sweep,
        # past the endpoint's `RuntimeError`-only catch, into a 500 on EVERY
        # hourly run: zero backups instead of a degraded guard. Same shape (and
        # the same fail-toward-silence direction) as `_census_peak`, which
        # already coerces for exactly this reason — and without it the
        # "safe against a corrupt roll-up" comment just below would be untrue.
        prev_team_count = max(0, int(ops_state.get("last_team_count") or 0))
    except (TypeError, ValueError, OverflowError):
        prev_team_count = 0
    # #8040: the collapse guard reads the HIGH-WATERMARK, not the previous run's
    # count (see `_enumeration_collapse` — the count is rewritten by every run,
    # so an edge test against it would clear itself one run after it fired).
    # `last_team_count` is kept as a FLOOR for the first run on a state file that
    # predates the watermark, or one written by a pre-#8040 `_noop_ops_state`
    # (which did not preserve the key).
    census_peak = max(_census_peak(ops_state), prev_team_count)
    if ops_state_corrupt:
        # ⛔ LOUD, because the read above collapsed a corrupt roll-up to `{}` and
        # this run is about to WRITE the peak it computed — which re-seeds the
        # watermark from today's population and disarms the collapse guard for
        # every run after it (measured: a truncated object carrying
        # `last_team_count: 112` read back and persisted as `census_peak: 1`).
        #
        # Reported through the module's reliable channel (WARNING reaches
        # stderr; INFO does not, #8253) and on the run result — deliberately NOT
        # as an incident: `AlertStore` keys incidents per (kind, subject), and
        # this is subject-less like a real collapse, so filing it as
        # `ENUM_DELTA` would make the two conditions share ONE dedup record and
        # whichever body landed first would mask the other. The operator action
        # it implies ("inspect ops/state.json") is stated in the log line.
        logger.warning(
            "ops state %s is present but does not parse as a JSON object — the "
            "census high-water mark read back as %s (from last_team_count=%s); "
            "a population collapse that happened while the object was corrupt "
            "cannot be reported this run, and the watermark is re-seeded from "
            "this run's count",
            OPS_STATE_KEY, census_peak, prev_team_count)
    # A DIFFERENT population definition is not a collapse (see the key's
    # comment): re-seed instead of comparing across definitions.
    peak_source = ops_state.get(_CENSUS_PEAK_SOURCE_KEY)
    this_source = _census_source(config, resolved_source)
    definition_reseeded = False
    if isinstance(peak_source, str) and peak_source and peak_source != this_source:
        logger.warning(
            "census high-water mark %s was recorded under the %r population "
            "definition and this run enumerates %r — re-seeding the watermark "
            "instead of comparing across definitions",
            census_peak, peak_source, this_source)
        census_peak = 0
        # ⛔ Published, because this run did NOT judge the census: it declined to
        # compare across definitions. `sweep_resolutions` must not read it as
        # recovery evidence for an open ENUM_DELTA (see the blind predicate
        # there) — that would close a live collapse on a run that could not have
        # seen it.
        definition_reseeded = True

    # ── ACCEPTANCE, for BOTH forms (#8040) ──
    # The operator lever is an acceptance, not only a silence: the flagged
    # population becomes the new reference. Without this the first run after the
    # flag is unset re-fires the same collapse, and the incident has no supported
    # close at all (a level-triggered red on a monotone baseline can never reach
    # "recovered" on its own; this lever is the only exit `_enumeration_collapse`
    # documents).
    #
    # ⛔ It sits BEFORE the zero/non-zero split, because the ZERO form is the
    # lever's oldest use (#669 flip window): a 0-org run never reaches the
    # collapse arm below, and `_noop_ops_state` merge-PRESERVES the watermark —
    # so an acceptance there would otherwise leave the old peak on disk and fire
    # a false collapse on the first unflagged run after the flip.
    # ⛔ The lever must NOT be left set: while it is set a genuine wipe is
    # suppressed AND the `>0 → 0` arm below is blinded too (its own docstring
    # says so). Accepting one run's population is the narrow reading of the flag;
    # disabling the guard is not.
    #
    # ⛔ `accepted_peak` is the ONLY thing the no-op write may override the
    # merge-preserved watermark with (see `_noop_ops_state_write`): passing the
    # start-of-run `census_peak` on EVERY no-op return would make that write
    # last-writer-wins for the peak, so a concurrent sweep that finished between
    # this run's start-of-run read and its under-the-lock write would have its
    # HIGHER peak silently lowered back — breaking the monotone invariant the
    # whole guard rests on.
    #
    # A definition RE-SEED is the other permissible lowering, and it must be
    # PERSISTED here too or a 0-org run reports an action it did not take: the
    # merge-preserve would keep the OLD peak and the OLD stamp, so every
    # subsequent 0-org run re-detects the same "change", re-logs the warning, and
    # re-sets `census_definition_reseeded` (which keeps suppressing resolution)
    # until a run with >=1 org corrects it. The re-seed has nothing comparable to
    # keep, so lowering it is the point.
    accepted_peak: int | None = None
    if (_enum_delta_suppressed()
            and census_peak >= _ENUM_COLLAPSE_MIN_PEAK
            and len(org_ids) <= census_peak * _ENUM_COLLAPSE_RATIO):
        logger.warning(
            "accepting census %s -> %s as the new high-water mark "
            "(TORTOISE_SUPPRESS_ENUM_DELTA=1) — not filing ENUM_DELTA; unset "
            "the flag: while it is set a real wipe is suppressed",
            census_peak, len(org_ids))
        accepted_peak = len(org_ids)
        census_peak = accepted_peak

    # What a no-op return writes as the OVERRIDE: an acceptance, or a persisted
    # definition re-seed (`census_peak` was zeroed above). They are passed as
    # SEPARATE signals because they are not the same permission: an acceptance
    # may lower the mark unconditionally, while a re-seed may only lower it
    # while the on-disk value is still the foreign definition's (see
    # `_noop_ops_state`, which decides that against the under-lock re-read).

    if org_ids:
        collapse = _enumeration_collapse(census_peak, len(org_ids))
        if collapse is not None:
            # ⛔ `previous` is the HIGH-WATER MARK, not the previous run's count
            # (`_enumeration_collapse`'s docstring) — while the sibling zero arm
            # fills that same key from `prev_team_count`. So a triager reading
            # "previous: 112, now: 50" reads a 62-org one-run loss that may in
            # fact be months of attrition. Both baselines are carried here and
            # `basis` names which one `previous` is, so the reading cannot be
            # the wrong one.
            collapse["last_run_count"] = prev_team_count
            collapse["basis"] = (
                "previous is census_peak (the monotone high-water mark), not "
                "the previous run's count — see last_run_count for that")
            incidents.append(
                {"kind": KIND_ENUM_DELTA, "org_id": "", "detail": collapse})
        census_peak = max(census_peak, len(org_ids))

    if not org_ids:
        # ── Org-sweep no-op alarm (#655): enabled but 0 Builder orgs ──
        if config.org_sweep_enabled:
            incidents.append(
                {
                    "kind": KIND_NO_ELIGIBLE_TEAMS,
                    "org_id": "",
                    "detail": {"message": "team sweep enabled but 0 eligible (Builder) teams found"},
                }
            )
            _noop_ops_state_write(
                storage, now, source=resolved_source,
                census_peak=accepted_peak,
                census_reseed=definition_reseeded,
                census_floor=census_peak,
                census_source=this_source)
            out: dict[str, Any] = {
                "status": "no_eligible_teams",
                "teams_backed_up": 0,
                "source": resolved_source,
                "results": {},
                "incidents": incidents,
            }
            # #8040: the collapse guard ran blind this run — see the warning
            # above. Carried on EVERY return path, because an unusable roll-up
            # is exactly what makes a run a no-op.
            out.update(census_flags)
            if definition_reseeded:
                out["census_definition_reseeded"] = True
            return out
        # ── Legacy path: 0 ALL orgs ──
        if (prev_team_count > 0 and not _enum_delta_suppressed()
                # #8040: a DIFFERENT population definition is not a wipe
                # either — the same contract the ratio arm honours by
                # re-seeding. `prev_team_count` came from `last_team_count`,
                # which the PREVIOUS run wrote under the OTHER definition,
                # so comparing it is exactly the cross-definition compare
                # the stamp exists to prevent (measured: the Builder filter
                # enabled on a fleet with 0 eligible orgs paged
                # "previous: 112, now: 0"). The re-seed is published on the
                # result, so the run is not silent.
                and not definition_reseeded):
                # A wiped enumeration source must not degrade silently to the
                # chronic NO_ORGS state — this is an incident, not a signal.
                # (#669 flip window P3-4: suppressed while the operator sets
                # TORTOISE_SUPPRESS_ENUM_DELTA=1 — the registry delete makes the
                # 0→0 drop legitimate; the pre-deploy gate guarantees both stores
                # are empty before the flip.)
            incidents.append(
                {
                    "kind": KIND_ENUM_DELTA,
                    "org_id": "",
                    "detail": {"previous": prev_team_count, "now": 0},
                }
            )
        _noop_ops_state_write(
            storage, now, source=resolved_source,
            census_peak=accepted_peak,
            census_reseed=definition_reseeded,
            census_floor=census_peak,
            census_source=this_source)
        out = {
            "status": "no_teams",
            "teams_backed_up": 0,
            "source": resolved_source,
            "results": {},
            "incidents": incidents,
        }
        out.update(census_flags)
        if definition_reseeded:
            out["census_definition_reseeded"] = True
        return out
    results: dict[str, Any] = {}
    resolution_failures = 0
    for org_id in sorted(org_ids):
        ctx, acquired = _org_lock_ctx(lock_for, org_id)
        if not acquired:
            # #2562: a stuck holder must not wedge the pass — skip the org
            # with a loud error (next run retries it).
            results[org_id] = {
                "status": "error", "org_id": org_id,
                "error": "team lock busy past the timeout "
                         "(a restore or purge holds it)",
            }
            continue
        with ctx:
            try:
                res = _sweep_org(
                    db=db, registry=registry, storage=storage, config=config,
                    org_id=org_id, now=now, incidents=incidents,
                    mirror=mirror,
                )
            except Exception as e:  # per-org isolation: one bad org never
                # aborts the sweep for the others (review P3-2)
                logger.exception("sweep of %s failed: %s", org_id, e)
                res = {"status": "error", "org_id": org_id, "error": str(e)}
                # #6977, the same rule as `_sweep_org`'s graph-list arm: a
                # raised teardown IS the transport class, and the org arm's
                # `error_kind` pass-through exists to publish it (#12136).
                if is_instance_unavailable(e):
                    res["error_kind"] = "transport"
            results[org_id] = res
            if res.get("resolution"):
                # Graph-list resolution failure (vanished org, missing
                # graph_name, seam query error) — the flap guard counts it.
                resolution_failures += 1

    # ── Control-plane flapping alarm (#669): every enumerated org failing
    # graph-name resolution means the control plane died between enumeration
    # and the per-org phase. Without this, the sweep would return a clean
    # ``no_work`` with a fresh ops heartbeat — a chronic no-op that looks
    # healthy to the #596 watcher (the same silent-degradation class the
    # ENUM_DELTA / NO_ELIGIBLE_ORGS guards exist to prevent). ──
    if resolution_failures and resolution_failures == len(org_ids):
        incidents.append(
            {
                "kind": KIND_GRAPH_NAME_RESOLUTION_FAIL,
                "org_id": "",
                "detail": {
                    "message": (
                        "control-plane graph-name resolution failed for every "
                        "enumerated team — sweep degraded to no_work"
                    ),
                    "total": len(org_ids),
                    "failed": resolution_failures,
                },
            }
        )

    # ── #2372: per-graph run roll-up — a green headline must never mask
    # custom-graph failures. Aggregate every active graph's outcome (the
    # org surface only reflects the DEFAULT graph); graph errors ride the
    # error-streak map across runs so an operator can distinguish "healthy"
    # from "graph X errored N consecutive runs" without duplicating the
    # watcher's STALE/NEVER path (they fire on ARCHIVE AGE, these on RUN
    # outcome).
    prev_state = ops_state if isinstance(ops_state, dict) else {}
    prev_streaks = prev_state.get("graph_error_streaks") or {}
    try:
        prev_streaks = {str(k): int(v) for k, v in prev_streaks.items()}
    except (TypeError, ValueError):
        prev_streaks = {}
    graphs_attempted = 0
    graphs_backed_up = 0
    graph_errors = 0
    org_errors = 0
    graph_failures: list[dict[str, Any]] = []
    streaks: dict[str, int] = {}
    for org_id, res in results.items():
        org_graphs = res.get("graphs") if isinstance(res, dict) else None
        if not isinstance(org_graphs, dict):
            # ⛔ AN ORG-LEVEL RESULT CARRIES NO GRAPH MAP, SO IT MUST BE COUNTED
            # HERE (#12136). A failed graph-list resolution, a busy per-org lock
            # and a raised per-org sweep ALL return `{"status": "error", …}`
            # with no `graphs` key — this loop `continue`d on exactly that shape,
            # so none of them ever reached the roll-up, and the published
            # `graph_totals.errors` / `graph_failures` described only the orgs
            # whose graphs had resolved. MEASURED (drive run 46300489223, sweep
            # of 2026-11-29T19:25:29Z): the driver logged `error=68` beside
            # `(graph_totals: attempted 47, backed up 10)` while the `last_sweep`
            # every later run reads back carried `"errors": 0` and
            # `"graph_failures": []` — 68 of the 112 orgs THAT RUN enumerated
            # (`last_team_count` 112 on its own roll-up; the concurrent census
            # read 116) had failed and
            # the one persisted surface an operator reads said the run was
            # clean. `errors` is that surface; a partial control-plane failure
            # must not read as zero.
            #
            # The partial case is the one that went silent: the EVERY-org-failed
            # case already has its own alarm (KIND_GRAPH_NAME_RESOLUTION_FAIL).
            if isinstance(res, dict) and res.get("status") == "error":
                org_errors += 1
                org_failure: dict[str, Any] = {
                    "org_id": org_id,
                    "scope": "org",
                    "error": str(res.get("error") or "")[:300],
                }
                # Same rule as the per-graph arm below: carry the cause class
                # only when the result named one, and never invent a `graph_id`
                # for a failure that never reached a graph — `scope` is what
                # tells a reader which unit failed.
                if res.get("error_kind"):
                    org_failure["error_kind"] = res["error_kind"]
                if res.get("resolution"):
                    org_failure["resolution"] = True
                # NO `streak`, deliberately (#12136 review P3): streaks are
                # keyed `org:graph` and an org-level failure never reached a
                # graph. Minting a synthetic graph id to give it one would put
                # a unit that cannot fail that way into the per-graph map.
                # `org_error_count` is the COMPLETE per-scope count; this entry is a
                # capped 20-slot SAMPLE (see the ordering note below), so a
                # per-org cause is identifiable only while the sample has room —
                # it can never carry a recurrence count, and must not be read
                # as one.
                graph_failures.append(org_failure)
            continue  # resolution/error results carry no graph map
        graphs_attempted += len(org_graphs)
        for gid, gr in org_graphs.items():
            st = gr.get("status") if isinstance(gr, dict) else None
            if st == "backed_up":
                graphs_backed_up += 1
                streaks.pop(f"{org_id}:{gid}", None)
            elif st == "error":
                graph_errors += 1
                key = f"{org_id}:{gid}"
                streak = int(prev_streaks.get(key) or 0) + 1
                streaks[key] = streak
                failure = {
                    "org_id": org_id, "graph_id": gid,
                    "error": str(gr.get("error") or "")[:300],
                    "streak": streak,
                }
                # #6977: carry the CAUSE CLASS through, so a transport teardown
                # is not read as a data finding. Only set when the per-graph
                # result named one — the fixture shape stays byte-identical for
                # every failure that has no class. Named `error_kind`, not
                # `kind`: on this body `kind` is an INCIDENT kind
                # (tortoise/incident_kinds.py), and one word for two
                # vocabularies is how a consumer picks the wrong one.
                if gr.get("error_kind"):
                    failure["error_kind"] = gr["error_kind"]
                graph_failures.append(failure)
    if len(streaks) > 500:  # bounded — drop oldest under pathological churn
        for _ in range(len(streaks) - 500):
            streaks.pop(next(iter(streaks)), None)
    graph_totals = {"attempted": graphs_attempted,
                    "backed_up": graphs_backed_up,
                    # `errors` is FAILED UNITS, graph OR org: an org-level
                    # failure is a graph set that produced no backup, so it
                    # belongs in the field an operator reads as "did this run
                    # work". The two scopes stay separable through
                    # `org_error_count` + `graph_failures[].scope`.
                    "errors": graph_errors + org_errors}
    # Provenance of the split, present ONLY when an org-level failure
    # contributed — every historical fixture shape (and the meaning of
    # `errors`) stays byte-identical on a clean run.
    if org_errors:
        # ⛔ Named `org_error_count`, NOT `org_errors`: `tortoise/
        # activation_scorecard.py` already publishes an `org_errors` and it is a
        # LIST of `{"org_id", "reason"}` records (its docstring says so at
        # :1541, and `docs/runbook/b7-activation-scorecard.md` documents that
        # shape), never a count. The key paths differ, so this is a naming
        # defect rather than a correctness one — but one word for two shapes is
        # how a consumer picks the wrong one, which is the rule this file already
        # states for `error_kind` vs `kind` below.
        graph_totals["org_error_count"] = org_errors
        # `attempted` counts GRAPHS while `errors` counts graph+org UNITS, so a
        # run with an org-level failure has two denominators and
        # `errors / attempted` can read above 100%. ⚠️ NO persisted roll-up has
        # ever carried that shape — say what was MEASURED, or this reads as
        # production evidence it is not (#14996 review round 5): the persisted
        # one carried `errors: 0` BESIDE 68 org failures, which is the defect.
        # The 68 comes from the DRIVER's log line, not from `graph_totals`
        # (measured, run 46300489223: `error=68 (graph_totals: attempted 47,
        # backed_up 10)`), and the 47 graph units are fully accounted for
        # (backed_up 10 + data_loss_candidate 27 + empty_skipped 9 +
        # aborted_size_guard 1), so the post-fix summation WOULD publish
        # `errors: 68` against `attempted: 47` — a derivation from two measured
        # numbers, never an observed roll-up. Nothing here is published for the
        # ratio (see the two bullets below); this comment is the only place it
        # is stated, and it must not claim a reading it does not have.
        # ⛔ `orgs_enumerated`, NOT a "denominator": it counts EVERY enumerated
        # org, resolved ones included, and a resolved org's graphs are already
        # inside `attempted`. So `attempted + orgs_enumerated` OVER-counts the
        # units attempted (this run's own measured shape: 47 + 112 = 159 —
        # `orgs_enumerated` is 112, the run's `last_team_count` — against
        # 47 + 68 = 115, the two unit classes actually attempted).
        # The unit denominator is `attempted + org_error_count` — the sum of the
        # two unit classes actually attempted — and it is derivable, so nothing
        # here is published for the ratio. This field answers a different and
        # still useful question ("how many orgs were looked at") and is equal to
        # the sibling `last_team_count` in this same object.
        graph_totals["orgs_enumerated"] = len(results)
    # ⛔ SCOPE-AWARE ORDER (#12136 review P2): an org-level entry is
    # high-cardinality — one per failed org — so in result order a partial
    # control-plane failure fills all 20 persisted slots and pushes EVERY
    # per-graph cause out. That is the one place a per-graph error survives —
    # the `_backup_graph` arms that return `_graph_read_error` WITHOUT logging
    # (the mirror leg and a raised per-graph sweep are already logged, so those
    # causes survive elsewhere) — so losing it loses the cause at its only home.
    # Pinned by
    # `test_org_scope_failures_never_displace_a_graph_cause_from_the_cap`, which
    # composes 24 org failures + 1 graph failure and asserts the graph cause is
    # INSIDE the real 20-slot cap (`len(persisted) == 20` is asserted, not
    # implied). ⛔ The counterfactual — 24 org entries + 1 graph failure
    # persisting 20 org entries and no graph cause UNDER RESULT ORDER — is NOT an
    # assertion of that test, and must not be described as one (#14996 review
    # round 5, item 3): the test asserts the FIXED order and never executes
    # result order. That counterfactual was measured by REVERTING the ordering
    # on a copy of the tree (mutation provenance), which is a different claim
    # from a pinned one. Graph causes now sort first, so a graph failure can
    # never be displaced by org failures. The clean-run shape is untouched (both
    # lists empty).
    #
    # ⚠️ THE BOUND THIS RANKS AGAINST (#12136 review P3): `graph_failures` is a
    # capped 20-entry SAMPLE, not a ledger. With 20+ GRAPH causes no org entry is
    # persisted at all; with 20+ org failures only 20 of them are. The COMPLETE
    # counts are `graph_totals.errors` and `graph_totals.org_error_count` — the list
    # identifies a cause, it never counts recurrence.
    #
    # ONE order for both copies (#12136 review P3): the cap is a PERSISTENCE
    # bound (`[:20]` below), not part of the order, so the returned list is the
    # same sequence uncapped — one run never publishes two orders of the same
    # entries.
    ordered_failures = (
        [f for f in graph_failures if f.get("scope") != "org"]
        + [f for f in graph_failures if f.get("scope") == "org"]
    )
    with _OPS_STATE_LOCK:  # #2560: serialize the real-run roll-up write
        # #8040: the monotone max is taken AGAINST A RE-READ **INSIDE** THIS
        # LOCK, because `census_peak` above comes from a START-OF-RUN read.
        # ⛔ Reading it before the lock (the shape this deliberately is not)
        # narrows the last-writer-wins window to one storage GET but does not
        # close it: a peer that finishes between that read and this write still
        # has its HIGHER peak overwritten by our stale one, and the guard then
        # measures a later collapse against a lower bar — failing toward silence.
        # Only an ACCEPTANCE or a definition re-seed may lower the mark, and both
        # are decided above, so they skip the max.
        # ⛔ A re-read FAULT is NOT swallowed: `read_ops_state` lets a storage
        # fault through (`_read_json` catches `(KeyError, ValueError)` only) and
        # it must stay that way, or the fault silently degrades into "use the
        # stale value and write it" — the exact lowering this max exists to
        # prevent, and the rule the start-of-run read already enforces. Nothing
        # has been written at this point, so the run answers 503 and retries.
        if accepted_peak is None:
            # ⛔ A RE-SEED may only lower the mark while the on-disk value is
            # still the OTHER definition's — the same rule `_noop_ops_state`
            # applies to its own re-seed. Skipping the max outright on a re-seed
            # would let a peer that already re-seeded and finished first (writing
            # a peak stamped with THIS definition) have it lowered to our own
            # `len(org_ids)` with no comparison at all, in the SILENT direction.
            on_disk = read_ops_state(storage)
            disk_stamp = (on_disk.get(_CENSUS_PEAK_SOURCE_KEY)
                          if isinstance(on_disk, dict) else None)
            if not definition_reseeded or disk_stamp == this_source:
                census_peak = max(census_peak, _census_peak(on_disk))
        _write_json(
            storage, OPS_STATE_KEY,
            {
                "last_team_count": len(org_ids),
                # #8040: monotone census high-watermark, so the collapse guard
                # survives the `last_team_count` rewrite this write performs,
                # plus WHICH definition produced it (see the key's comment: a
                # peak recorded under another enumerator is not comparable).
                _CENSUS_PEAK_KEY: census_peak,
                _CENSUS_PEAK_SOURCE_KEY: this_source,
                "last_sweep_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "source": resolved_source,  # #2823: which control plane
                "last_run_source": resolved_source,  # the same run, by definition
                "graph_totals": graph_totals,
                "graph_failures": ordered_failures[:20],
                "graph_error_streaks": streaks,
            },
        )

    backed_up = sum(
        1 for r in results.values() if r.get("status") == "backed_up"
    )
    # #2372 headline truthfulness: orgs whose DEFAULT backed up are green,
    # but a run where any ACTIVE graph errored is degraded — never a bare
    # "backed_up". (Custom-only failures with a failing default already
    # read no_work via the org surface; graph_totals carries the detail.)
    #
    # #12136 (review P2 — the decision, stated where the gate is): this
    # headline is a GRAPH-health signal, and it is deliberately NOT moved by an
    # ORG-level failure. Org scope is surfaced where an operator reads counts —
    # `graph_totals.errors` (failed units, graph OR org), `graph_totals.
    # org_error_count`, and `graph_failures[].scope == "org"` — not by re-labelling
    # a run whose graphs backed up. Pinned by
    # tests/test_backup_sweep.py::test_org_level_errors_reach_the_persisted_rollup.
    status = "backed_up" if backed_up else "no_work"
    if graph_errors and backed_up:
        status = "degraded"
    out = {
        "status": status,
        "teams_backed_up": backed_up,
        "source": resolved_source,
        "graph_totals": graph_totals,
        "graph_failures": ordered_failures,
        "graph_error_streaks": streaks,
        "results": results,
        "incidents": incidents,
    }
    # #8040: the collapse guard ran blind this run (see the warning above).
    out.update(census_flags)
    if definition_reseeded:
        # #8040: this run declined to compare across population definitions, so
        # it did not judge the census either (see `sweep_resolutions`).
        out["census_definition_reseeded"] = True
    return out


#: #3030: sweep-emitted guard kinds that a CONCLUSIVE clear run resolves. The
#: sweep is the authority on its own guards — a run that completed and did not
#: emit a kind IS the "condition cleared" evidence (delete-to-resolve).
SWEEP_RESOLVABLE_GLOBAL_KINDS = (
    KIND_ENUM_DELTA,
    KIND_NO_ELIGIBLE_TEAMS,
    KIND_GRAPH_NAME_RESOLUTION_FAIL,
)


def graph_subject(org_id: str, graph_id: str = "") -> str:
    """The alert-store subject for one graph (#2313): the bare org for the
    default graph, ``"{org}:{gid}"`` otherwise — the SAME key the watcher and
    re-baseline use, so open/resolve stay coherent across surfaces."""
    if not graph_id or graph_id == "default":
        return org_id
    return f"{org_id}:{graph_id}"


def incident_subject(inc: dict[str, Any]) -> str:
    """#2313: alert-store subject for a sweep incident.

    Default-graph and org-level incidents keep the bare org subject (the
    pre-#2313 alert surface). Custom-graph incidents use the per-graph
    subject ``"{org}:{gid}"`` — the SAME key the watcher uses — so re-baseline
    and the watcher can open/resolve coherently.
    """
    return graph_subject(inc.get("org_id", ""), inc.get("graph_id") or "")


def sweep_resolutions(result: dict[str, Any]) -> list[tuple[str, str]]:
    """The (kind, subject) incidents a CONCLUSIVE sweep run proves CLEARED (#3030).

    Four kinds are emitted by the sweep but had NO resolver on any surface, so
    once filed they stayed open forever — alert rot, the exact failure mode this
    channel exists to avoid (live instance: #2821 ``[DR] ENUM_DELTA``, whose own
    cause #2823 was fixed while the alert could not close).

    Clearing requires POSITIVE EVIDENCE, never the mere absence of an emission
    (review P0 — the first cut of this function closed live alerts):

    * **Global guards** (`ENUM_DELTA`, `NO_ELIGIBLE_TEAMS`,
      `GRAPH_NAME_RESOLUTION_FAIL`) need a run that actually LOOKED: at least one
      team result carrying a graph map. A 0-team/lock-busy run is exactly what
      ENUM_DELTA reports — resolving it there would silence the #2823
      silent-degradation class, and an EDGE-triggered guard could never
      re-fire (it would be reset by the same run's ops-state write). Since
      #8040 the collapse half is LEVEL-triggered against the persisted
      high-water mark, so it re-emits until the population recovers or an
      operator accepts the smaller one. ⛔ A conclusive run that does not emit it
      is recovery evidence only because the kind now carries
      `DR_RECOVERY_STREAK` (`incident_kinds`): the reading hovers at its
      boundary, so ONE such run must not clear an incident that still has most
      of the fleet missing.
    * **`P0_GUARD_FAIL`** is per-graph and cleared only for graphs whose dump
      demonstrably RAN the guard and passed it (``p0_checked`` — the flag is set
      only by the post-guard returns). A result that returned earlier —
      ``aborted_size_guard``, a pre-dump ``error`` — carries no ``p0_checked``,
      so its P0 incident must stay open. Note the predicate is the FLAG, not the
      status name: a post-guard mirror failure returns ``status="error"`` *with*
      ``p0_checked``, and that graph's incident IS cleared.
    * A **blind** run (``enum_failed``/``error``/``already_running``)
      resolves nothing: it cannot distinguish "no teams" from "could not look".

    The caller intersects this with the currently OPEN incidents (#3030 review:
    one list per kind, never an R2 read per graph).
    """
    if result.get("status") in ("enum_failed", "error", "already_running"):
        return []
    results = result.get("results") or {}
    # Positive enumeration evidence: the sweep looked and got per-team graph
    # maps (an empty result set means it had nothing to look at).
    looked = any(
        isinstance(res, dict) and isinstance(res.get("graphs"), dict)
        for res in results.values()
    )
    emitted = {
        (inc.get("kind"), incident_subject(inc))
        for inc in result.get("incidents", [])
    }
    # ⛔ A run whose OWN result says the census guard was blind did not judge the
    # census, so it is not recovery evidence for an open `ENUM_DELTA`. Two such
    # runs are reachable and both are the run's own admission:
    #
    # * `census_baseline_unusable` — the number was there but unreadable (a
    #   string, a null we could not int), so the same re-seed happened with even
    #   less excuse for silence;
    # * `census_baseline_unparsable` — a corrupt roll-up: the peak read as 0 and
    #   the run is about to WRITE its own count as the new watermark, so the
    #   collapse it could not report becomes permanently invisible;
    # * `census_definition_reseeded` — the watermark was recorded under another
    #   population definition (enumerator/dialect), so there is nothing to
    #   compare against.
    #
    # Counting either as "healthy" would be a FALSE RECOVERY: since #8040 the
    # kind carries `DR_RECOVERY_STREAK`, so ONE blind hour plus ONE healthy run
    # would clear a live collapse alarm (half or more of the peak GONE, i.e. half
    # or less REMAINING — INCLUSIVE at exactly half) while the fleet is still down
    # by that much or more — the exact silent-loss class this guard exists to end.
    # (Not "while most of the fleet is still missing": at exactly half remaining,
    # half is missing, so "most" over-claims at the very boundary spelled out.) The
    # bound is written out rather than abbreviated because `<1/2` reads as
    # EXCLUSIVE, the opposite side from `_enumeration_collapse`'s
    # `current <= peak * _ENUM_COLLAPSE_RATIO`.
    census_blind = (bool(result.get("census_baseline_unparsable"))
                    or bool(result.get("census_baseline_unusable"))
                    or bool(result.get("census_definition_reseeded")))
    cleared: list[tuple[str, str]] = []
    if looked:
        cleared.extend(
            (kind, "")
            for kind in SWEEP_RESOLVABLE_GLOBAL_KINDS
            if (kind, "") not in emitted
            and not (census_blind and kind == KIND_ENUM_DELTA)
        )
    for org_id, team_res in results.items():
        graphs = team_res.get("graphs") if isinstance(team_res, dict) else None
        if not isinstance(graphs, dict):
            continue
        for gid, gres in graphs.items():
            if not (isinstance(gres, dict) and gres.get("p0_checked")):
                continue
            subject = graph_subject(org_id, gid)
            if (KIND_P0_GUARD_FAIL, subject) not in emitted:
                cleared.append((KIND_P0_GUARD_FAIL, subject))
    return cleared


# ── #2304 trash purge (delete = quarantine → _GRAPH_PURGE_GRACE_DAYS grace → erasure) ──
# Owner Option C: tombstoned custom graphs are recoverable (trash restore) for
# a disclosed grace window, then PHYSICALLY erased: the data-plane namespace
# (GRAPH.DELETE), every backup artifact (nested pool + per-graph ops state +
# legacy flat archives via the #2370 classification index), and the tombstone
# row stamped ``purged_at`` (the ROW is kept — audit tombstone; purge is a
# data erasure, never a row deletion).
#
# Lane contract mirrors run_backup_sweep: ``registry`` is the control-plane
# source (registry graph handle OR SupabaseControlPlane — dialect
# auto-detected), ``db`` the data-plane FalkorDB handle (GRAPH.DELETE target),
# ``storage`` the R2/artifact seam.

# #4179: derived from the ONE authority (tortoise/retention.py) so the graph,
# team, and user-account windows cannot drift — docs/retention-and-deletion.md.
_GRAPH_PURGE_GRACE_DAYS = RESTORE_WINDOW_DAYS  # the #2304 recovery window

logger = logging.getLogger(__name__)


def enumerate_org_tombstones(source, org_id: str) -> list[dict[str, Any]]:
    """Per-org trash (tombstone) list — the purge + trash-list seam (#2304).

    Returns registry-shaped rows ``[{graph_id, name, namespace,
    deleted_at, purged_at}]`` for kind='custom', status='deleted' graphs
    that are NOT yet purged (purged rows are done — never re-purged; the
    caller filters past-grace from ``deleted_at``). ``deleted_at`` absent =
    legacy tombstone (predates the #2304 column; the caller treats it as
    past-grace, ownership-guard-gated). Supabase mode queries the ``graphs``
    table; registry mode reads the Graph nodes. The default graph can never
    appear (delete refuses it). Fail-closed on query failure (RuntimeError
    — the purge never guesses an empty trash list)."""
    if _is_supabase_source(source):
        try:
            rows = source.query(
                "graphs",
                select=["id", "name", "namespace", "deleted_at", "purged_at"],
                filters=[("org_id", "eq", org_id), ("status", "eq", "deleted"),
                         ("kind", "eq", "custom"), ("purged_at", "is", None)],
            )
        except Exception as e:
            raise RuntimeError(
                f"tombstone enumeration failed for {org_id}: {e}") from e
        return [
            {"graph_id": r["id"], "name": r.get("name"),
             "namespace": r.get("namespace"), "deleted_at": r.get("deleted_at"),
             "purged_at": r.get("purged_at")}
            for r in rows
        ]
    try:
        rows = source.query(
            "MATCH (g:Graph {org_id:$tid, status:'deleted'}) "
            "WHERE coalesce(g.kind, 'custom') <> 'default' "
            "AND g.purged_at IS NULL "
            "RETURN g.id, g.name, g.namespace, g.deleted_at, g.purged_at",
            params={"tid": org_id},
        ).result_set
    except Exception as e:
        raise RuntimeError(
            f"tombstone enumeration failed for {org_id}: {e}") from e
    return [
        {"graph_id": r[0], "name": r[1], "namespace": r[2],
         "deleted_at": r[3], "purged_at": r[4]}
        for r in rows
    ]


def _graph_purged_at_expired(deleted_at: Any, cutoff: str) -> bool:
    """Grace check: deleted_at absent (legacy tombstone — past-grace by
    definition) OR <= cutoff (ISO-8601 string compare; both lanes stamp
    UTC +00:00 isoformat). A malformed stamp counts as expired — it can
    never be younger than the grace window."""
    if not deleted_at:
        return True
    try:
        return str(deleted_at) <= cutoff
    except Exception:
        return True


def _drop_graph_namespace(db, namespace: str) -> None:
    """GRAPH.DELETE of a tombstoned custom data-plane namespace. Mirror of
    hosted_api._drop_org_graph_impl (#2163): select_graph(ns).delete() on
    every lane; an ABSENT graph (never minted / dropped earlier) raises the
    FalkorDB "empty key" family — treat that as success so the purge
    converges. Any other failure propagates: the tombstone row stays the
    retry anchor (a purged stamp must never race a skipped drop)."""
    try:
        db.select_graph(namespace).delete()
    except Exception as e:
        msg = str(e).lower()
        if "empty key" in msg or "invalid graph operation" in msg:
            return  # absent graph = desired end state (idempotent re-run)
        raise


def _purge_graph_storage(storage, org_id: str, graph_id: str,
                         namespace: str | None = None) -> dict[str, Any]:
    """Delete every backup artifact of one purged graph, best-effort per
    family (failures are collected in the returned ``errors`` and never abort
    the purge of the namespace — the row is stamped regardless, so a residual
    artifact is NOT retried by the sweep; the artifact families are:
      - nested per-graph pool   backups/{org}/{gid}/  (#2313)
      - per-graph ops state     ops/teams/{org}/graphs/{gid}/ (#2313)
      - legacy FLAT archives of this graph, resolved through the #2370
        classification index (ops/legacy-flat-index/{org}.json) — only the
        listing-derived backup_id objects are deleted (#2414 parity).

    ``namespace`` is the tombstone's data-plane namespace (org_{tid}_{gid},
    gid-keyed and never reused): flat index entries keep the manifest's
    graph_name (= the namespace) even after the sweep re-attributed the
    entry to graph_id "" (the classify step maps ACTIVE rows only, so a
    deleted graph's flats lose their gid on the first sweep after delete —
    #2462 P1). Matching graph_name == namespace recovers those entries —
    but ONLY when that namespace provably belongs to THIS graph (it derives
    from the gid under the new layout); matching the bare NAME is
    deliberately NOT done (name reuse would misattribute a new graph's
    flats), and a namespace that does not derive from the gid may host a
    LIVE graph, so its flats are preserved + reported (see
    ``ambiguous_flats``)."""
    out: dict[str, Any] = {"pool_keys": 0, "state_keys": 0,
                           "flat_keys": 0, "ambiguous_flats": [],
                           "errors": []}
    for prefix in (f"backups/{org_id}/{graph_id}/",
                   f"ops/teams/{org_id}/graphs/{graph_id}/"):
        try:
            keys = list(storage.list(prefix))
        except Exception as e:
            out["errors"].append(f"list {prefix}: {e}")
            continue
        for k in keys:
            try:
                storage.delete(k)
                out["pool_keys" if prefix.startswith("backups/")
                    else "state_keys"] += 1
            except Exception as e:
                out["errors"].append(f"delete {k}: {e}")
    # Legacy flat archives via the classification index.
    index = {}
    try:
        index = read_legacy_flat_index(storage, org_id) or {}
    except Exception as e:
        logger.warning("purge %s %s: legacy index unreadable: %s",
                       org_id, graph_id, e)
    # MUST NEVER HAPPEN: a purge for graph X must never delete an archive
    # that is not provably X's. The `graph_name == namespace` fallback is
    # sound ONLY when the namespace provably derives from THIS graph's id
    # (the new gid-keyed layout). Under the ownership guard (residual) the
    # namespace does NOT derive from the gid — which is exactly why the
    # guard refuses to drop it: a LIVE graph may occupy it (name-based reuse
    # / drift; the default graph's own name included). Deleting a flat
    # matched only by that name would erase the live occupant's archive, so
    # ownership is AMBIGUOUS: preserve and report it, never delete. Mirrors
    # the namespace guard.
    gid_namespaces = {f"org_{org_id}_{graph_id}",
                      f"team_{org_id}_{graph_id}"}
    ns_trusted = bool(namespace) and namespace in gid_namespaces
    flat_bids: list[str] = []
    ambiguous_flats: list[str] = []
    for bid, ent in (index or {}).items():
        if not isinstance(ent, dict):
            continue
        # An absent/empty gid proves nothing — never match on it (a
        # tombstone row without an id must not inherit the whole
        # unresolved population).
        if graph_id and str(ent.get("graph_id") or "") == graph_id:
            # The index attributes this archive to THIS gid (gids are never
            # reused) — provably the purged graph's, whatever its namespace.
            flat_bids.append(str(bid))
        elif namespace and str(ent.get("graph_name") or "") == namespace:
            if ns_trusted:
                # #2462: entries re-attributed to "" by the sweep (the
                # classify step sees ACTIVE rows only) still carry the
                # manifest's graph_name — the tombstone's gid-keyed
                # namespace.
                flat_bids.append(str(bid))
            else:
                ambiguous_flats.append(str(bid))
    out["ambiguous_flats"] = ambiguous_flats
    if ambiguous_flats:
        logger.warning(
            "purge %s %s: %d legacy flat archive(s) match namespace %r but "
            "ownership is ambiguous (the namespace does not derive from "
            "this graph id) — PRESERVED for operator review: %s",
            org_id, graph_id, len(ambiguous_flats), namespace,
            ", ".join(ambiguous_flats[:5]))
    if flat_bids:
        for bid in flat_bids:
            try:
                # Index bids are FULL keys ("{org}/{key}" — the #2370
                # producer composes parts[1]/parts[2]) — the objects live at
                # backups/{org}/{key}/..., so list/delete under the full bid.
                for k in storage.list(f"backups/{bid}/"):
                    try:
                        storage.delete(k)
                        out["flat_keys"] += 1
                    except Exception as e:
                        out["errors"].append(f"delete {k}: {e}")
            except Exception as e:
                out["errors"].append(f"list backups/{bid}/: {e}")
        # #2561 (re-audit): rewrite the index + record the ghosts even when
        # some deletes errored — the previous `if not out["errors"]` gate
        # left the index carrying bids whose objects were already erased
        # whenever a partial R2 failure hit (the tombstone is stamped
        # regardless, so the row is never re-enumerated to correct the
        # index). A stale index entry then over-counted Inspect and could
        # be resurrected by the next sweep's reclassification.
        try:
            _write_json(
                storage, _legacy_flat_index_key(org_id),
                {bid: ent for bid, ent in (index or {}).items()
                 if bid not in flat_bids},
            )
            # #2466: record the erased bids so a concurrent/stale sweep
            # reclassification can never resurrect these index entries
            # (R2 last-writer-wins — the sweep rewrites the whole index).
            _record_purged_flat_bids(
                storage, org_id, flat_bids,
                datetime.now(timezone.utc).isoformat())  # noqa: UP017
        except Exception as e:
            out["errors"].append(f"index rewrite: {e}")
    return out


def _purge_tombstone(source, db, storage, org_id: str, tomb: dict[str, Any],
                     now_iso: str) -> dict[str, Any]:
    """Physically erase ONE expired tombstone. Order:
      1. Re-verify the row is STILL an unpurged tombstone (VGATE race fix:
         the purge is per-org-locked, but a restore can flip the row
         between enumeration and this call when the sweep runs without the
         lock seam) — a restored graph is LIVE: never drop its namespace.
      2. Ownership guard — only drop the namespace when it still maps to
         THIS graph id and org id; a mismatch means the namespace
         was re-occupied by a live graph (name-based reuse / drift) — the
         guard trips and the namespace is RETAINED (residual: operator
         review — the live occupant owns it now). Two prefixes are accepted:
         `org_{tid}_{gid}` (current) and `team_{tid}_{gid}` (namespaces
         written before the #3543 rename, which no data migration rewrites).
      3. GRAPH.DELETE the namespace (absent-tolerant; real failures raise
         → the row stays the retry anchor).
      4. Delete the backup artifacts (best-effort per family).
      5. Stamp purged_at (+ purged_residual) — the row is KEPT.
    Returns {status: purged|residual|skipped|error, ...}."""
    gid = tomb.get("graph_id")
    ns = str(tomb.get("namespace") or "")
    if not _row_still_tombstoned(source, org_id, gid):
        return {"status": "skipped", "graph_id": gid,
                "reason": "row_restored_or_gone"}
    expected = f"org_{org_id}_{gid}"
    # #3543: the derivation uses the 4-char `org_` prefix, but stored
    # namespaces written before the rename still carry `team_` and no data
    # migration rewrites them. Accept both so a legacy tombstone's namespace
    # is still droppable — the ownership property the guard protects ("the
    # namespace derives from THIS graph id") holds either way.
    legacy = f"team_{org_id}_{gid}"
    residual = (not ns) or ns not in (expected, legacy)
    if residual:
        # Ownership guard tripped (verifier P1): never GRAPH.DELETE a
        # namespace that does not derive from this graph id — it may host a
        # live graph. The tombstone's OWN artifacts (nested pool under the
        # gid + flats whose graph_name is THIS namespace — gid-keyed, never
        # reused) are still the deleted graph's and ARE purged; only the
        # namespace drop is skipped. The row is stamped residual for
        # operator review and the trash list stops offering a restore.
        logger.warning(
            "purge ownership guard: team=%s graph=%s namespace=%r "
            "(expected %r) — namespace RETAINED, artifacts purged",
            org_id, gid, ns, expected)
    else:
        _drop_graph_namespace(db, ns)
    artifacts = _purge_graph_storage(storage, org_id, gid, namespace=ns)
    # Post-artifact re-verify (#2464): a cross-process restore could have
    # flipped the row to ACTIVE while the drop + artifact purge ran (the
    # per-org lock is process-local). Never stamp a live row — report the
    # race loudly instead of silently succeeding.
    if not _row_still_tombstoned(source, org_id, gid):
        logger.error(
            "purge race: team=%s graph=%s restored while purge ran — "
            "purged_at NOT stamped (row is live); namespace/artifacts were "
            "already dropped", org_id, gid)
        return {"status": "race_restored", "graph_id": gid,
                "namespace": ns, "artifacts": artifacts}
    _stamp_purged(source, org_id, gid, now_iso, residual=residual)
    if residual:
        return {"status": "residual", "graph_id": gid,
                "namespace": ns, "reason": "namespace_ownership_guard",
                "artifacts": artifacts}
    return {"status": "purged", "graph_id": gid, "namespace": ns,
            "artifacts": artifacts}


def _row_still_tombstoned(source, org_id: str, graph_id: str) -> bool:
    """Re-verify a graph row is STILL an unpurged tombstone (the purge's
    pre-drop guard — a restore may have flipped it between enumeration and
    the drop). Supabase lane: query the row. Registry lane: MATCH the node.
    Fail-closed: a read failure returns False (the purge skips the drop —
    never erase a namespace on an uncertain row state)."""
    try:
        if _is_supabase_source(source):
            rows = source.query(
                "graphs", select=["id"],
                filters=[("id", "eq", graph_id),
                         ("org_id", "eq", org_id),
                         ("status", "eq", "deleted"),
                         ("purged_at", "is", None)],
            )
            return bool(rows)
        rows = source.query(
            "MATCH (g:Graph {id:$gid, org_id:$tid}) "
            "WHERE g.status = 'deleted' AND g.purged_at IS NULL RETURN g.id",
            params={"gid": graph_id, "tid": org_id},
        ).result_set
        return bool(rows)
    except Exception:  # never erase on an uncertain read — fail closed
        return False


def _stamp_purged(source, org_id: str, graph_id: str, now_iso: str,
                  *, residual: bool) -> None:
    """Stamp a tombstone row purged_at on the control-plane lane. A failure
    RAISES (the retry anchor: the data is already dropped — never let a
    stamp failure masquerade as done). The supabase seam's stamp is
    CONDITIONED on status=deleted and returns False when a cross-process
    restore flipped the row mid-purge (#2464) — that also RAISES here so
    the caller records the race instead of silently succeeding."""
    if _is_supabase_source(source):
        from .supabase_control import purge_graph_row
        stamped = purge_graph_row(source, org_id, graph_id, now=now_iso,
                                  residual=residual)
        if not stamped:
            raise RuntimeError(
                f"purge stamp refused for {org_id}/{graph_id}: row is "
                "no longer a deleted tombstone (restored concurrently?)")
        return
    rows = source.query(
        "MATCH (g:Graph {id:$gid, org_id:$tid, status:'deleted'}) "
        "SET g.purged_at = $ts, g.purged_residual = $r RETURN count(g)",
        params={"gid": graph_id, "tid": org_id, "ts": now_iso,
                "r": bool(residual)},
    ).result_set
    # #2559 (re-audit P2): the registry stamp must OBSERVE whether its
    # conditional MATCH matched — a 0-row MATCH…SET silently succeeds, so a
    # cross-process restore that flipped the row to ACTIVE between the
    # pre-drop verify and the stamp would report `purged` on a live,
    # unstamped, already-erased row. Mirror the supabase lane (#2464):
    # refuse loudly so the caller records the race instead of silently
    # succeeding.
    matched = bool(rows and rows[0] and rows[0][0])
    if not matched:
        raise RuntimeError(
            f"purge stamp refused for {org_id}/{graph_id}: row is "
            "no longer a deleted tombstone (restored concurrently?)")


def run_graph_purge(
    *,
    db,
    registry,
    storage,
    org_ids: list[str] | None = None,
    grace_days: int = _GRAPH_PURGE_GRACE_DAYS,
    lock_for: Callable[[str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """#2304: purge every org's expired trash (custom graphs tombstoned
    longer than ``grace_days`` ago, plus legacy tombstones) — physical
    erasure. Returns the run result.

    Ownership-guarded namespace drops; idempotent (purged rows are never
    re-enumerated; absent namespaces converge). Per-org isolation: one
    bad org never aborts the purge of the others. Default graph can never
    be purged (delete refuses it — tombstones are custom-only).
    """
    now = now or datetime.now(timezone.utc)  # noqa: UP017
    now_iso = now.isoformat()
    cutoff = (now - timedelta(days=max(1, grace_days))).isoformat()
    if org_ids is None:
        try:
            org_ids = enumerate_orgs(registry)
        except RuntimeError as e:
            return {"status": "enum_failed", "error": str(e),
                    "teams_purged": 0}
    purged: list[dict[str, Any]] = []
    residuals: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    teams_purged = 0
    for org_id in sorted(org_ids or []):
        ctx, acquired = _org_lock_ctx(lock_for, org_id)
        if not acquired:
            # #2562: a stuck holder must not wedge the purge pass — record
            # the org as an error (next run retries it).
            errors.append({"org_id": org_id,
                           "error": "team lock busy past the timeout "
                                    "(a restore or purge holds it)"})
            continue
        with ctx:
            try:
                tombs = enumerate_org_tombstones(registry, org_id)
            except Exception as e:  # per-org isolation
                logger.exception("purge tombstone enumeration of %s failed",
                                 org_id)
                errors.append({"org_id": org_id, "error": str(e)})
                continue
            org_done = 0
            erased_gids: set[str] = set()
            for tomb in tombs:
                if not _graph_purged_at_expired(
                        tomb.get("deleted_at"), cutoff):
                    continue  # inside the grace window — still recoverable
                try:
                    res = _purge_tombstone(
                        registry, db, storage, org_id, tomb, now_iso)
                except Exception as e:  # per-graph isolation: the row is
                    # the retry anchor (unpurged) — never abort the pass
                    logger.exception("purge of team=%s graph=%s failed",
                                     org_id, tomb.get("graph_id"))
                    errors.append({"org_id": org_id,
                                   "graph_id": tomb.get("graph_id"),
                                   "error": str(e)})
                    continue
                if res.get("status") == "purged":
                    purged.append(res)
                    erased_gids.add(str(tomb.get("graph_id") or ""))
                    org_done += 1
                elif res.get("status") == "residual":
                    residuals.append(res)
                    erased_gids.add(str(tomb.get("graph_id") or ""))
                    org_done += 1
                elif res.get("status") == "race_restored":
                    # #2464: a cross-process restore won mid-purge — the
                    # row is LIVE and unpurged; surface loudly (data loss
                    # already occurred; the row is re-deletable).
                    errors.append({"org_id": org_id,
                                   "graph_id": tomb.get("graph_id"),
                                   "error": "restore raced the purge "
                                            "(row live; not stamped)"})
            if org_done:
                teams_purged += 1
                # #2471: erased graphs must stop ghosting in the ops-state
                # roll-up (/status graph_failures + graph_error_streaks
                # reference {org}:{gid} — a real sweep drops them on its
                # next pass, but NO-OP runs (#2412) merge-preserve them, so
                # a purged graph could linger indefinitely). Runs under the
                # same per-org lock as the sweep's writes; a racing real-
                # run sweep converges on its own next pass.
                _drop_purged_graphs_from_ops_state(
                    storage, org_id, erased_gids, now=now)
    return {"status": "ok" if not errors else "errors",
            "purged_at": now_iso, "grace_days": grace_days,
            "teams_purged": teams_purged,
            "purged": purged, "residuals": residuals, "errors": errors}
