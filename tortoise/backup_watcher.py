"""Backup watcher — the driver-disabled leg of the dual-watcher design.

A read-only, in-process daemon (spawned in the app lifespan, Task 7) that
computes PER-ORG backup staleness and drives the alert store directly (files
GitHub issues + pushes Telegram itself — it does not depend on any R2 marker
being read by someone else, so the driver-disabled case is covered by
construction).

Read-only w.r.t. the graphs: the watcher takes an injected org provider
(default: the registry seam) and NEVER writes to any graph — asserted by the
absence of any graph handle in the class.

R2-outage semantics (neither fabricate NOR silence):
- Fresh boot + R2 down + empty last-known-good cache ⇒ UNKNOWN → no alerts
  (silence is honest when nothing was read; NEVER requires a confirmed listing).
- Degraded-from-known-good ⇒ evaluate from the cached last-known-good state
  and file via the alert store's GH-search fallback.
- DRIVER_DOWN is gated on last-known-good R2 state and suppressed while the
  kill-switch is off.

The daemon loop is crash-safe (per-poll try/except) and self-healing: a
watchdog thread restarts it if it exits; every HTTP call carries explicit
timeouts (in the clients); process RSS growth is trend-checked per poll.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
import time  # noqa: F401
from collections.abc import Mapping, MappingView
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable  # noqa: UP035

from .alert_store import AlertStore, CloseCooldown, ResolveOutcome
from .hosted_coordination import CoordinationUnavailable, check_lease
from .incident_kinds import (
    KIND_BACKUP_SET_MISSING,
    KIND_DRIVER_DOWN,
    KIND_METADATA_LOST,
    KIND_NEVER_BACKED_UP,
    KIND_R2_DOWN,
    KIND_R2_UNLISTABLE,
    KIND_STALE,
    resolve_streak_for,
)

logger = logging.getLogger(__name__)
_PROCESS_STATUS = Path("/proc/self/status")

HEARTBEAT_KEY = "ops/watcher-heartbeat.json"
SIMULATE_PREFIX = "ops/simulate/"


def _read_json(storage, key: str) -> dict[str, Any]:
    try:
        parsed = json.loads(storage.download(key))
        return parsed if isinstance(parsed, dict) else {}
    except (KeyError, ValueError):
        return {}


def _org_prefixes(storage) -> list[str]:
    """Top-level org directories under ``backups/`` — app-down-independent."""
    orgs: set[str] = set()
    for k in storage.list("backups/"):
        parts = k.split("/")
        if len(parts) >= 2 and parts[0] == "backups" and parts[1]:
            orgs.add(parts[1])
    return sorted(orgs)


def _r2_bucket_reachable(storage) -> bool:
    """Did R2 ANSWER a bucket-scoped probe? (#8422)

    The watcher's own R2 read is ``list()`` (``list-objects-v2``), which fails
    for BOTH of the DR vocabulary's tiers (#3147): the substrate does not answer
    (``R2_DOWN``) and the substrate answers but this credential/prefix cannot be
    listed (``R2_UNLISTABLE``). Filing the first for the second is a
    reachability-labelled incident for a permission fault, and the two tiers
    need different recovery evidence, so the label decides who can clear it.

    ``head_bucket`` is the discriminator: a bucket-scoped HEAD is answered by the
    bucket endpoint before any prefix or key is consulted, so it returns ONLY
    when the substrate actually answered. It is the SAME probe the DR driver
    uses for the same question (``aws s3api head-bucket`` in
    ``.github/scripts/registry-cron.sh``), so the two surfaces cannot disagree
    about which tier a given failure belongs to.

    Returns ``True`` ONLY on that positive evidence. Absence of the method (an
    older/custom store) and any raise both return ``False`` — the conservative
    direction: we have no evidence the substrate answered, so the filing stays
    on the reachability tier, i.e. exactly the pre-#8422 behaviour. The change
    can therefore only ever RELABEL a failure it has positive evidence about.

    Note the boundary this probe cannot cross: a store that refuses the HEAD for
    a *permission* reason is indistinguishable from one that does not answer —
    that ambiguity IS the reachability tier's definition ("no probe reaches the
    substrate"), not a gap in this call.
    """
    probe = getattr(storage, "head_bucket", None)
    if probe is None:
        # No probe to run: keep the tier we can defend on the evidence we have.
        logger.warning(
            "R2 reachability probe unavailable (store has no head_bucket) — "
            "filing the failure at the reachability tier"
        )
        return False
    try:
        probe()
        return True
    except CoordinationUnavailable:
        raise
    except Exception as e:  # any failure means "no positive evidence"
        logger.warning("R2 reachability probe failed: %s", e)
        return False


def _parse_backup_ts(token: str) -> datetime | None:
    """Parse a manifest-key timestamp token (``{ts}_{rnd}``) into UTC."""
    ts = token.split("_", 1)[0]  # strip the {rnd} suffix (review P1-1)
    for fmt in ("%Y%m%dT%H%M%S%fZ", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)  # noqa: UP017
        except ValueError:
            continue
    return None


def _default_graph_name(storage, org_id: str) -> str | None:
    """The DEFAULT graph's dump name, from its per-graph state if present.

    Post-#2313 the per-graph sweep writes graph_name into each graph's state
    (ops/teams/{t}/graphs/{gid}/state.json). Legacy flat manifests carry the
    graph they dumped — pre-#2313 C5-era graph-bound ON-DEMAND dumps of
    CUSTOM graphs also wrote flat keys with the custom namespace as
    graph_name. Reading the default's expected name lets the flat-freshness
    scan exclude those custom-era artifacts.
    """
    try:
        state = json.loads(storage.download(
            f"ops/teams/{org_id}/graphs/default/state.json"))
    except CoordinationUnavailable:
        raise
    except Exception:
        return None
    name = state.get("graph_name") if isinstance(state, dict) else None
    return str(name) if name else None


def _default_graph_newest(storage, org_id: str, newest: datetime | None) -> datetime | None:
    """Merge the DEFAULT graph's archive freshness into ``newest``.

    Post-#2313 the default graph's dumps live under the literal ``default``
    key segment (``backups/{org}/default/{ts}_{rnd}/…``); pre-#2313 sweep
    dumps are flat (``backups/{org}/{ts}_{rnd}/…``). Both shapes are the
    default graph — org-level freshness is the max over the two (#2313 Task
    4). Custom nested keys (``backups/{org}/{g_..}/…``) are NOT org-level;
    the per-graph surface handles them.

    Legacy flat manifests are disambiguated by their manifest ``graph_name``
    when the default's expected name is known (post-#2313 state): a flat
    manifest naming a CUSTOM namespace is a pre-#2313 C5-era on-demand dump
    — it is NOT the default graph and does not gate org freshness. Before
    any per-graph state exists (first post-#2313 sweep not yet run) every
    flat manifest is treated as the default (pre-#2313 parity, ≤1h window).

    #2370: classification is read from the sweep-written legacy-flat index
    (ops/legacy-flat-index/{org}.json) — ONE object read per org per poll
    replaces downloading every flat manifest. The index is authoritative
    while present: flats it marks custom (graph_id set, ≠ default) never
    gate org freshness; default/unresolvable flats count. Index absent
    (pre-first-sweep) falls back to the per-manifest read. Transient read
    failures NEVER exclude an archive: an unreadable manifest/index counts
    as default for the cycle (pre-#2313 key-derived parity) — excluding it
    fabricated spurious STALE on a one-off read error.
    """
    default_name = _default_graph_name(storage, org_id)
    from tortoise.backup_sweep import read_legacy_flat_index
    try:
        index = read_legacy_flat_index(storage, org_id)
    except CoordinationUnavailable:
        raise
    except Exception:
        index = {}  # index read failure → per-manifest fallback below
    for k in storage.list(f"backups/{org_id}/"):
        if not k.endswith("/manifest.json"):
            continue
        parts = k.split("/")
        if len(parts) == 4:
            # legacy flat — default unless classified custom
            meta = index.get(f"{parts[1]}/{parts[2]}")
            if index and meta is not None:
                gid = str(meta.get("graph_id") or "")
                if gid and gid != "default":
                    continue  # C5-era custom on-demand artifact (index)
            elif default_name is not None:
                # Pre-index fallback: per-manifest read (round-1
                # disambiguation). An unreadable manifest is counted as the
                # default — NEVER excluded (#2370: exclusion fabricated
                # spurious STALE on a transient read failure; a manifest
                # that lists exists, and counting it is the pre-#2313
                # key-derived parity).
                try:
                    m = json.loads(storage.download(k))
                    if isinstance(m, dict) and m.get("graph_name") != default_name:
                        continue  # C5-era custom on-demand artifact
                except CoordinationUnavailable:
                    raise
                except Exception:
                    pass  # unreadable → count as default this cycle
            parsed = _parse_backup_ts(parts[2])
        elif len(parts) == 5 and parts[2] == "default":
            parsed = _parse_backup_ts(parts[3])  # default nested
        else:
            continue  # custom nested — per-graph surface
        if parsed is not None and (newest is None or parsed > newest):
            newest = parsed
    return newest


def _newest_backup_ts(storage, org_id: str) -> datetime | None:
    """Newest archive timestamp for an org's DEFAULT graph from R2 manifest
    keys (key-derived, restore-surviving) — legacy flat + ``default`` nested."""
    return _default_graph_newest(storage, org_id, None)


def _newest_graph_backup_ts(storage, org_id: str, graph_id: str) -> datetime | None:
    """Newest archive timestamp for ONE graph (#2313 Task 4)."""
    newest: datetime | None = None
    for k in storage.list(f"backups/{org_id}/{graph_id}/"):
        if not k.endswith("/manifest.json"):
            continue
        parts = k.split("/")
        if len(parts) != 5:
            continue
        parsed = _parse_backup_ts(parts[3])
        if parsed is not None and (newest is None or parsed > newest):
            newest = parsed
    return newest


def compute_status(
    *,
    now: datetime,
    orgs: list[str],
    r2_orgs: list[str],
    state_orgs: list[str],
    newest_ts_by_org: dict[str, datetime],
    simulate_age: datetime | None,
    driver_heartbeat_ts: datetime | None,
    r2_ok: bool,
    known_good: bool,
    stale_threshold_min: int,
    driver_down_threshold_min: int,
    in_grace: bool,
    kill_switch_off: bool,
    eligible_orgs: set[str] | None = None,
    census_certified: bool = False,
    prior_census: set[str] | None = None,
    carried_departed: set[str] | None = None,
) -> dict[str, Any]:
    """Pure staleness computation. Returns the watcher's decision surface.

    Per-org statuses: ``never`` (seam org with no R2 archive), ``stale`` — which
    is THREE different readings, and the count is scoped by MEASUREMENT, not by
    poll confirmation: (a) and (b) are BOTH an age claim — (b)'s is an UPPER
    BOUND — and only (c) is not an age at all (#5047/#9937):
    (a) the newest archive is older than the threshold on a CONFIRMED poll (a
    non-expired simulate object carries an OLD age and forces this too);
    (b) a DEGRADED poll with a CACHED reading — the listing did not answer and
    the last CONFIRMED measurement is old, so the age is published as an UPPER
    BOUND (a newer archive may have landed unobserved) and STALE IS filed
    (#3658); (c) a DEGRADED poll with NO cached reading at all — the cache-miss
    label: no age claim, and NO STALE is filed for it (the shipped #9937
    guard). ``ok``, ``stamp_missing`` (archives exist but no state object),
    ``backup_set_missing`` (team state exists, the R2 prefix exists, and a
    CONFIRMED listing found no default manifest — an absence, never an age;
    #2374/#9938), ``not_eligible`` (org the sweep will not back up — #3658),
    ``departed`` (the R2 prefix survives, but the org has NO row in a CERTIFIED
    census — #15104; a COUNTED, DISCLOSED class that is never asserted stale).
    ``unknown`` when R2 is unreachable with no last-known-good (fresh boot —
    honest silence).

    THE CLASS SET, side by side with the per-graph twin (#9938). The two tables
    are computed independently (this one here, ``per_graph`` in
    ``_poll_inner``); keeping them ONE-to-ONE is the contract, so the next
    divergence is visible instead of incidental:

    ==========================  =========================  ================
    condition                   per-org class              per-graph class
    ==========================  =========================  ================
    degraded, CACHED reading    ``stale`` (the age is an   ``stale``
      over threshold (the       UPPER BOUND; OPENS)        (opens STALE)
      listing did not answer),
      state PRESENT
    degraded, cache MISS        ``stale`` (cache-miss;      ``stale``
      (no cached reading)       no age claim, no open)     (same: no age
                                                           claim, no open)
    confirmed, no state,        ``never``                  ``never``
      no archive
    confirmed, state PRESENT,   ``backup_set_missing``     ``backup_set_missing``
      no manifest                                          (#2374)
    confirmed, state PRESENT,   ``never`` — and in the     ``backup_set_missing``
      no R2 prefix at all AND   KIND's census, so that     (#2374: state exists,
      org still in the org      kind is filed too (the     so not ``never``)
      census                    double-file in #14769);
                                NO per-org key once it
                                leaves the ORG census
    measured age ANY, no state  ``stamp_missing``          ``stamp_missing``
      AND org still in census
    measured age ANY, no state  ``ok`` / ``stale``         ``ok`` / ``stale``
      NOT in census             (``stamp_missing`` needs   (``stamp_missing``
                                ``org in orgs``)            needs ``t in orgs``)
    measured age > threshold,   ``stale`` (on ANY poll —   ``stale``
      state PRESENT             row 1 is its degraded
                                case)
    measured age <= threshold,  ``ok``                     ``ok``
      state PRESENT
    org the sweep skips         ``not_eligible``           (key omitted)
    R2 prefix present, org      ``departed`` — counted     (key omitted: the
      absent from a CERTIFIED     and disclosed, NEVER       org's row is
      census (#15104)             asserted stale             gone)
    ==========================  =========================  ================

    ``eligible_orgs`` is the sweep's eligibility set
    (``backup_sweep.enumerate_eligible_orgs``: ``tier != 'free' AND
    backup_enabled``). When it is provided, an org outside it is
    ``not_eligible`` — not ``never``. ``never`` is a GAP (a backup was owed
    and never happened) and only means that for an org the sweep targets;
    outside the eligible set the two states are the same string and a
    genuine missing backup is un-triageable (#3658). ``None`` means the
    gate is off (legacy all-org sweep, or an unconfirmed read) — the
    pre-#3658 behaviour, byte-for-byte.

    ``census_certified`` says the ``orgs`` list is a CERTIFIED-COMPLETE census
    (#14984: ``_certified_org_rows`` certifies or raises; ``_poll_inner`` passes
    ``True`` only when the provider ANSWERED this poll). It gates the
    ``departed`` class, and it ALSO re-scopes the ``not_eligible`` arm for ids the
    census does not name (the ``not (census_certified and org not in orgs_set)``
    clause below) — so a caller that opts in loses ``not_eligible`` for R2-only
    ids and their ``eligible_orgs`` gate no longer scopes them. It defaults to
    ``False`` so every caller that does not vouch for its census keeps the
    pre-#15104 behaviour
    byte-for-byte: an UNCERTIFIED census must never be able to declare an org
    departed, because the one outcome #15104 forbids is a truncated census
    silencing a live org's DR alarm (fail open toward ALERTING).

    ``prior_census`` is the PREVIOUS certified census, and it is the second half
    of that same guarantee: ``None`` (fresh boot — no certified read yet), an
    EMPTY census, or a census that still CONTAINS the org means the absence is
    ONE reading, so the org keeps today's asserted label and only a SECOND
    consecutive certified absence produces ``departed``. ⚠️ Like
    ``carried_departed`` this is CALLER-SUPPLIED: the function refuses an empty
    register (``None`` and ``set()`` are treated identically) but it cannot know
    whether a NON-EMPTY register was ever certified, so a second caller must pass
    one it can vouch for. That is what preserves
    ``test_watcher_universe_shrink_keeps_an_org_that_still_has_archives``: a
    single short census read (the documented PostgREST ``db-max-rows``
    fail-open class, i.e. exactly the residual #14984 does not certify away)
    cannot resolve a real incident for an org whose data is present. Same
    reasoning as `ALERT_RECOVERY_STREAKS=2`: one reading never closes a DR
    alarm. The cost is one extra asserted poll after a departure, and it is paid
    in the fail-OPEN direction.

    ⚠️ THE RESTART COST, stated with its dependency rather than left to be
    discovered: the memory (`_last_departed`) is IN-PROCESS, so a restart
    re-asserts the cohort until two certified polls have run.

    WHAT THE GRACE WINDOW DOES COVER — the WATCHER's own filings only.
    `_drive_alerts` is skipped while the watcher is `in_grace`, and
    `watcher_grace_min` (default 120) exceeds two `watcher_poll_seconds`
    (default 600), so the watcher re-files nothing inside that window. That is a
    CONFIGURATION invariant, not a guarantee — but ⚠️ the lever is NOT "two poll
    intervals", and picking that number reproduces nothing. The class is CERTIFIED
    on the SECOND poll, so on a healthy census only the FIRST poll (which lands
    60 s after boot — `WatcherThread._loop`'s wait) ever publishes the cohort
    `stale`. The comparison is `elapsed < grace_min * 60`, and `_start_time` is set
    in `__init__` BEFORE that 60 s wait, so `elapsed` at the first poll is >= 60 s
    and never below it: `0` and `1` both leave the poll outside the window and
    `>= 2` covers it (measured: 0 files, 1 files, 2 does not). Keep the default
    (120) well above that. During a census OUTAGE the cohort stays asserted for the
    whole outage, so there any grace shorter than the outage files it once (the
    sentinel is deleted on resolve, so the re-file is a new issue set).

    ⛔ WHAT IT DOES NOT COVER (#15104 review P2): the DR DRIVER. `registry-cron.sh`
    is a SEPARATE hourly process whose `POOL_STALE` leg is app-independent and
    MEASURES every prefix's archive age itself — it consults the labels this
    watcher PUBLISHES only as EXCLUSIONS (`org_departed` removes an org from the
    stale count, `org_in_scope` from the eligible one), never as assertions, and
    it does not read the watcher's grace state. And it could not consult
    `in_grace` even if it tried: `compute_status`
    keeps it in its return dict, but `hosted_api.backups_status` does not forward
    it to `/v1/internal/backups/status` and the `ops/watcher-heartbeat.json` upload
    omits it, so it never reaches a reader.

    ⛔ THE GRACE WINDOW IS THEREFORE NEITHER THE CAUSE NOR THE BOUND. The label the
    driver acts on is `departed`, which the two-reading hysteresis (`prior_census`
    / `_prev_poll_census`) produces on the SECOND certified poll, independently of
    `in_grace`. `_last_status` is assigned outside the grace gate, so the watcher
    keeps publishing during grace — and for the first post-restart poll the label
    it publishes is `stale`. THAT is the exposure: about one poll interval
    (default 600 s) per restart, out of a 3600 s driver period. A driver run
    landing in it asserts the whole departed cohort, files a `POOL_STALE` incident
    and reds the job — the outcome this change exists to de-assert — and clears
    only after `BACKUP_POOL_RESOLVE_STREAK` consecutive fresh runs. Raising the
    grace window does NOT remove this arm: the `org_departed` EXCLUSION is ABSENT
    until the hysteresis flips, and a missing label is indistinguishable from
    "not departed" to a leg that measures ages rather than trusting labels.

    ⚠️ THE EXACT RULE, stated once so no reader over-reads ``census_certified``:

    * a degraded / unconfirmed / empty / foreign read never CREATES a departure —
      ``departures_credible`` is false, so no new ``departed`` key appears and the
      prefix is asserted;
    * a degraded read DOES CARRY a departure forward — ``carried_departed`` is the
      last set certified on a credible poll, and a member of it stays ``departed``.
      That is the deliberate asymmetry: a departure is a CONTROL-PLANE fact, so an
      unreadable read is not evidence that revokes it, while re-deriving an AGE
      claim for the cohort would file a per-tenant STALE for each member and close
      them again on the next certified poll (~63 filed issues and 63 closes per
      blip in the production default configuration — exactly the churn #15104
      exists to remove).
      ⚠️ The window this buys: an org that RETURNS to the census during a long
      census outage keeps ``departed`` (and is therefore not asserted) only until
      a **certified census NAMES it** — a poll does NOT have to be fully credible
      to revoke the carry (``not (census_certified and org in orgs_set)``), so a
      returning org re-asserts on the first poll that reads AND certifies the
      census, not on the first fully credible one — and the revocation is DURABLE:
      ``_poll_inner`` subtracts it from ``_last_departed`` on that poll, so a later
      blind read cannot re-depart it. An earlier version bound this to
      ``prior_census`` instead, and that was measured to be ONE POLL too weak (the
      register is overwritten by any answered census that merely omits the org).
      Bounded by the outage, and disclosed — the class is counted on the driver's
      verdict line and named in its own log line — so it is visible, not silent.

    The carry covers BOTH degraded shapes, and that must stay true: an
    unconfirmed CENSUS leaves an R2-only id in ``orgs`` (the last-known surface),
    while an unreadable R2 READ substitutes the census for ``r2_orgs`` and would
    drop an R2-only id from the walk entirely — so this function adds
    ``carried_departed`` back into the walk on that shape (#15104 review F2). A
    runbook that promised the carry without it was promising a label the code
    could not render, on the routine fault (#8422) most likely to co-occur.

    ``carried_departed`` is that carried set; ``None``/empty on a fresh boot, when
    nothing has ever been certified. ``_poll_inner`` advances it ONLY from a poll
    whose ``departed_credible`` came back true — so the memory cannot be advanced
    by a read that could not support a claim — and SUBTRACTS any org a certified
    census names, which is what makes the revocation durable rather than a
    one-poll suppression of the label.

    ⚠️ That durability is CALLER-SUPPLIED, not self-enforcing: this function
    enforces only the in-poll yield, and it trusts the ``carried_departed`` it is
    handed. A direct caller that passes a memory containing an org the same poll's
    certified census names would publish that org ``departed``. There is exactly
    one caller (``_poll_inner``, which prunes); a second one would have to prune
    too, and must not read this docstring as a guarantee it gets for free.
    """
    result: dict[str, Any] = {
        "per_team": {},
        "no_teams": False,
        "unknown": False,
        "driver_down": False,
        "backup_set_missing": [],
        "in_grace": in_grace,
    }
    if not r2_ok and not known_good:
        # Fresh boot + R2 down + empty cache — honest silence (NEVER requires
        # a confirmed listing or a prior successful poll).
        result["unknown"] = True
        return result
    if not r2_ok:
        # Degraded from known-good: evaluate from the cached surface. For an
        # R2-ONLY id the only surface this process holds is the CERTIFIED departed
        # memory, so the substitution carries it forward here (#15104 review F2).
        # Without it the whole departed cohort is not WALKED at all, so the carry
        # below can never render: `departed` reads empty, `departed_carried` reads
        # False, and the driver re-asserts every departed prefix — the
        # unsatisfiable alarm this class exists to remove — on each watcher-side
        # R2 blip (#8422's routine fault), with no `CARRIED` line to explain it.
        # ⚠️ This supplies the POPULATION only. `departures_credible` already
        # requires `r2_ok`, so nothing here can CREATE a departure off a memory.
        r2_orgs = list(orgs) + sorted(set(carried_departed or ()) - set(orgs))

    # Materialised ONCE: the census is also the membership test for the #15104
    # departed class below, and `orgs` arrives as a list.
    orgs_set = set(orgs)
    # #15104: a departure claim needs a census this poll can actually VOUCH for,
    # and "certified" alone does not say that. Two shapes certify and still
    # describe nothing this pool can be compared against, and BOTH must fall
    # back to today's asserted labels (fail open toward ALERTING):
    #   * an EMPTY census — a fresh deployment and a permission/filter fault that
    #     returns no rows are INDISTINGUISHABLE, and treating it as "every org
    #     departed" would resolve the whole DR surface off one broken read;
    #   * a census sharing NO id with the pool — it describes some other
    #     population (a foreign/wrong-dialect read), so "absent from it" is not
    #     evidence about these prefixes.
    # This is `_eligible_set`'s credibility test applied to the same decision.
    # ⚠️ RESIDUAL it carries, stated as MEASURED rather than as the direction it
    # points: a pool in which EVERY prefix belongs to a departed org (live orgs
    # exist but own no prefix) has no census∩pool overlap, so no departure is ever
    # CERTIFIED. On a COLD process that means no departure is declared at all and
    # the pool reads permanently stale (red — the fail-open side the runbook
    # names). On a WARM process that certified the cohort earlier the carry path
    # keeps it `departed` — a non-comparable read is not evidence that revokes a
    # control-plane fact, and re-deriving ages across one is the churn this memory
    # exists to prevent — so an all-departed pool CAN read measured-fresh. What
    # catches a fleet disappearing is `ENUM_DELTA`, still the mass-deletion alarm:
    # a documented dependency, not a side note.
    r2_orgs_set = set(r2_orgs)
    # `r2_ok` is part of the certificate for a different reason than the census
    # one: on a DEGRADED poll this function substitutes the census for `r2_orgs`
    # (see the substitution above), so the pool is not the listing being read and
    # an absence here is not evidence that anything departed. Without this clause
    # a degraded poll would certify an EMPTY departed set and wipe the memory
    # `_poll_inner` carries. (That substitution now also re-adds
    # `carried_departed`, so an R2-only id IS walked on that poll — which is why
    # the justification is "cannot certify a POPULATION", not "cannot be seen".)
    # NOTE: the overlap test SUBSUMES the empty-census case for the CURRENT
    # census (an empty census cannot intersect a pool), so there is deliberately
    # no separate `orgs_set` conjunct — one guard, one thing to test, and a
    # reviewer cannot mistake a dead clause for a second line of defence.
    # ⛔ `prior_census` is the OTHER register and the overlap test does NOT cover
    # it: this test is TESTED for truthiness, never for `is not None`. An empty
    # previous census carries no id, so `org not in prior_census` below is true
    # for EVERY org and a departure would be declared on the FIRST absence —
    # exactly the one-reading resolution the two-absence rule at the top of this
    # docstring forbids. `None` and `set()` must mean the same thing here, because
    # an empty read is indistinguishable from a broken one (the same reason the
    # current census is refused above).
    departures_credible = bool(
        census_certified and r2_ok and prior_census
        and (orgs_set & r2_orgs_set)
    )
    departed_ids: set[str] = set()
    for org in sorted(set(orgs + r2_orgs)):
        # #15104 (Decision 1B): the DEPARTED class. An id with an R2 prefix that
        # no certified census row names is not a freshness reading at all: the
        # sweep only ever archives orgs it enumerates, so nothing will write that
        # prefix again and its age grows for ever BY CONSTRUCTION. Asserting it
        # stale files an alarm that can never resolve (measured 2026-12-04: 63 of
        # 94 prefixes — 82% of the 77 asserted-stale set).
        #
        # Checked BEFORE the eligibility gate on purpose: a departed org is
        # absent from the eligible census too (a filtered read of the SAME rows),
        # so the #3658 arm would otherwise claim it as ``not_eligible`` and hide
        # the real cause. This is DISCLOSURE, not reclamation — the archives are
        # still there, nothing is deleted, and the erasure obligation Decision
        # 1(A) asks for stays visibly owed (``docs/retention-and-deletion.md``).
        # ``census_certified`` is what makes "absent" mean ABSENT: on an
        # unconfirmed read ``orgs`` is the last-known surface, not a census, and
        # the label would be a fabricated departure (#14984). ``prior_census``
        # adds the SECOND reading: a departure seen the very first time we look
        # is a short read until proven otherwise, and resolving a live org's DR
        # alarm off one reading is the single outcome #15104 forbids. So the
        # class needs TWO consecutive certified absences — the same "one reading
        # never closes a DR alarm" rule `ALERT_RECOVERY_STREAKS` enforces on the
        # consumer side.
        # #15104 review P1: NOT revoking a certified departure off an
        # uncertifiable read. Without the carry, every census blip re-derives an
        # AGE claim for the whole departed cohort (they are still `per_team`
        # keys, so they arrive here as `orgs`), the watcher OPENS a per-tenant
        # STALE for each of them, and a certified poll two later closes them
        # again — with the production default (`BACKUP_TEAM_SWEEP_ENABLED=false`,
        # no eligibility gate) one blip is ~63 filed issues plus 63 closes. That
        # is the churn #15104 exists to remove, reintroduced by the fix itself.
        # A departure is a CONTROL-PLANE fact: an unreadable read is not evidence
        # that revokes it, so the last certified classification stands until a
        # credible census contradicts it.
        # ⛔ THE CARRY MUST YIELD TO A CERTIFIED CENSUS THAT NAMES THE ORG.
        # On a degraded R2 poll this function substitutes the census for
        # `r2_orgs`, so `org in r2_orgs_set` is true for EVERY census org and
        # `departures_credible` is false (`r2_ok`) — without the last clause a
        # LIVE org the census explicitly names would be labelled `departed` off a
        # carried memory for as long as the R2 read kept failing, silently
        # resolving its per-tenant kinds AND dropping its per-graph keys. That is
        # the silencing direction #15104 forbids, and the revocation evidence was
        # in hand: the census was read, certified, and says the org is alive.
        # ⛔ AND THE REVOCATION MUST OUTLIVE THIS POLL. The naming clause above
        # only yields the carry for THAT poll; if the memory kept the org, the
        # next unreadable poll re-departs a live org off a blind read.
        # `_poll_inner` therefore SUBTRACTS any org a certified census names — the
        # memory owns the durable record, and it is the only thing that can: an
        # earlier `prior_census` conjunct was measured to be insufficient, because
        # that register is overwritten by ANY answered overlapping census
        # (including a non-credible one), so a single later census that merely
        # OMITS the org erases the naming evidence and the blip after it re-departs
        # the org on less evidence than the poll before it. See the sequence in
        # `_poll_inner`'s memory comment. One owner, tested by
        # `test_watcher_a_certified_census_revokes_the_carry_permanently`.
        is_departed = org in r2_orgs_set and (
            (departures_credible
             and org not in orgs_set and org not in prior_census)
            or (not departures_credible
                and carried_departed is not None
                and org in carried_departed
                and not (census_certified and org in orgs_set))
        )
        if is_departed:
            result["per_team"][org] = "departed"
            departed_ids.add(org)
            continue
        if (eligible_orgs is not None and org not in eligible_orgs
                # #15104 review P1: with the #3658 gate WIRED, an org absent from
                # the census is absent from the eligible set too (a filtered read
                # of the SAME rows), so this arm would claim it as `not_eligible`
                # and resolve its alarm on the FIRST absence — defeating the
                # two-reading rule above. An R2-only id under a CERTIFIED census
                # is not out of scope; it falls through to the age classification
                # and stays asserted until the departure is certified.
                and not (census_certified and org not in orgs_set)):
            # #3658: the sweep never archives a non-eligible org, so it can
            # never be a "never backed up" GAP. Classify it separately and
            # open no DR incident for it — otherwise `never` (and the whole
            # NEVER_BACKED_UP census) is guaranteed by construction for the
            # free-tier / backup_enabled=false tail, which both floods
            # incidents and hides a genuine eligible-and-never-backed-up org.
            result["per_team"][org] = "not_eligible"
            continue
        newest = newest_ts_by_org.get(org)
        if org not in r2_orgs:
            result["per_team"][org] = "never"
            continue
        if newest is None:
            # NO default archive timestamp was measured for an org whose R2
            # prefix EXISTS. What that absence MEANS depends on what else we
            # know, and the three cases must not share a label — the per-graph
            # twin below already splits exactly these three (#2313, #2374).
            #
            # 1. UNCONFIRMED poll (R2 degraded): the prefix list is the
            #    census/cache, so a cache miss is not a measurement. Keep the
            #    long-standing ``stale`` label — asserting ``never`` off it
            #    would fabricate NEVER_BACKED_UP (#3658, and its pinned test
            #    ``test_watcher_degraded_poll_does_not_resolve_a_real_never_incident``).
            #
            # 2. CONFIRMED poll, NO team state: nothing was ever dumped, so
            #    ``never`` is the measured truth. This is the class that churned.
            #    ``create_backup`` uploads ``dump.enc`` FIRST and
            #    ``manifest.json`` after it (the ledger object follows) (#5062 review F3), and
            #    ``_default_graph_newest`` only reads manifests — so between a
            #    dump starting and its manifest landing the prefix is non-empty
            #    with no manifest. That window used to read ``stale`` (an AGE
            #    claim about an archive nobody measured an age for) while the
            #    next poll, after the sweep's rollback/delete emptied the
            #    prefix, read ``never``. Each side of the flip resolves the
            #    other kind and FILES A NEW ISSUE (resolving deletes the dedup
            #    sentinel, so a recurrence is a new incident — alert_store's own
            #    contract), which is how one org accumulated 11 issues over 27
            #    days (#6014…#9911) for a condition that never changed.
            #
            # 3. CONFIRMED poll, team state PRESENT: a dump SUCCEEDED once
            #    (state is written only after one), so ``never`` would be a
            #    false claim — the archive SET is what is missing (#2374's
            #    case, and the per-graph twin already names it
            #    ``backup_set_missing``). Since #9938 this table names it too,
            #    instead of keeping ``stale`` (a false age claim about an
            #    archive nobody measured an age for): the class is what the
            #    operator needs, and BACKUP_SET_MISSING is the kind that names
            #    the actual condition.
            #
            #    The org is added to ``backup_set_missing`` (the kind's own
            #    census, below) so that the ONE block which opens and
            #    reconciles BACKUP_SET_MISSING owns its open AND its resolve.
            #    Two universes reach that census and they are DISJOINT — this
            #    arm (prefix present, no manifest) and the state-only loop
            #    (state present, no prefix at all) — because this arm only runs
            #    for an org that IS in ``r2_orgs``.
            if not r2_ok:
                # Case 1 — an UNMEASURED cache miss keeps the legacy label.
                result["per_team"][org] = "stale"
            elif org in state_orgs:
                # Case 3 — a dump succeeded once; the archive SET is missing.
                result["per_team"][org] = "backup_set_missing"
                result["backup_set_missing"].append(org)
            else:
                # Case 2 — a CONFIRMED absence with no state: never dumped.
                result["per_team"][org] = "never"
            continue
        if simulate_age is not None and simulate_age < newest:
            newest = simulate_age  # simulate object wins newest-primary selection
        age_min = (now - newest).total_seconds() / 60.0
        result["per_team"][org] = "stale" if age_min > stale_threshold_min else "ok"
        if org not in state_orgs and org in orgs:
            result["per_team"][org] = "stamp_missing"

    if not orgs and not r2_orgs:
        result["no_teams"] = True

    # #15104: the departed population, published so the per-graph surface can
    # skip it exactly as it skips `not_eligible` (no key ⇒ the universe-shrink
    # resolves its custom-graph incidents, which for a deleted org is correct).
    result["departed"] = sorted(departed_ids)
    # Provenance, published rather than inferred: `departures_credible` says this
    # poll CERTIFIED the population (so it may become the carried memory), and
    # `departed_carried` says these keys were carried from an earlier certified
    # poll because this read could not support a claim. A driver/operator can
    # therefore tell "measured gone" from "known gone, this read was blind".
    result["departed_credible"] = departures_credible
    result["departed_carried"] = bool(departed_ids) and not departures_credible

    for org in state_orgs:
        if org not in r2_orgs:
            if eligible_orgs is not None and org not in eligible_orgs:
                continue  # #3658: no archive is owed → not a missing set
            result["backup_set_missing"].append(org)

    if driver_heartbeat_ts is not None and not kill_switch_off:
        age_min = (now - driver_heartbeat_ts).total_seconds() / 60.0
        result["driver_down"] = age_min > driver_down_threshold_min

    return result


class BackupWatcher:
    """Read-only staleness daemon. ``poll()`` is one check cycle; the lifespan
    spawn (Task 7) calls it every ``interval_seconds``."""

    def __init__(
        self,
        storage,
        alert_store: AlertStore,
        *,
        org_provider: Callable[[], list[str] | None],
        state_reader: Callable[[str], dict[str, Any]],
        driver_heartbeat_reader: Callable[[], dict[str, Any]],
        graph_provider: Callable[[str], list[str] | None] | None = None,
        eligible_provider: Callable[[], list[str] | None] | None = None,
        stale_threshold_min: int = 90,
        driver_down_threshold_min: int = 240,
        grace_min: int = 120,
        simulate_enabled: bool = False,
        kill_switch_off: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._storage = storage
        self._alerts = alert_store
        self._orgs = org_provider
        self._state_reader = state_reader
        # #2313: per-org CUSTOM-graph seam (org_id -> active sweep-eligible
        # custom graph ids, or None when the control plane could not be read —
        # an UNCONFIRMED surface). The DEFAULT graph rides the org-level
        # surface (legacy back-compat). None/empty -> no per-graph surface
        # (the pre-#2313 watcher behavior, byte-for-byte).
        self._graphs_for = graph_provider or (lambda org_id: [])
        # #3658: the sweep's eligibility seam (eligible org ids, or None when
        # the control plane could not be read). None/absent -> no gate (the
        # pre-#3658 watcher behavior, byte-for-byte).
        self._eligible = eligible_provider
        self._heartbeat_reader = driver_heartbeat_reader
        self._stale_min = stale_threshold_min
        self._driver_down_min = driver_down_threshold_min
        self._grace_min = grace_min
        self._simulate_enabled = simulate_enabled
        self._kill_switch_off = kill_switch_off or (lambda: False)
        self._now = now or (lambda: datetime.now(timezone.utc))  # noqa: UP017
        self._known_good: bool = False
        self._known_newest: dict[str, datetime] = {}
        self._known_state_orgs: list[str] = []
        self._known_graph_newest: dict[str, datetime] = {}
        self._known_graph_state: set[str] = set()
        self._last_graph_keys: set[str] = set()
        # #3658: last CONFIRMED eligibility set — degraded evaluation uses it
        # when a control-plane blip leaves eligibility unconfirmed (mirror of
        # the R2 last-known-good cache).
        self._known_eligible: set[str] | None = None
        # True while a poll evaluates eligibility from the last-known set
        # because the current read was unconfirmed — exposed on the status +
        # heartbeat so a stale-cache classification is OBSERVABLE and not
        # mistaken for a confirmed one (#3658 review).
        self._eligible_degraded: bool = False
        # Subjects of the previous BACKUP_SET_MISSING census, so a subject that
        # leaves the set resolves. The census has TWO disjoint arms (#9938): an
        # org with state and NO prefix — it is NOT outside ``per_team`` (it
        # carries the class ``never`` for as long as it stays in the census, the
        # double-file #14769) but it is inside ``cur_bsm``, so the per_team scan
        # can only close it once its state is gone, and cannot see it at all if
        # it also left the census — and an org with state + a prefix but no
        # default manifest (a ``per_team`` key whose class IS the kind).
        # The two arms are disjoint because arm (ii) requires ``org in
        # r2_orgs`` and arm (i) requires ``org not in r2_orgs``, NOT because
        # arm (i) is missing from ``per_team``.
        self._last_backup_set_missing: set[str] = set()
        # #3658 review (cycle 7): the universe-shrink reference, re-baselined
        # ONLY on a CONFIRMED poll — the mirror of `_last_graph_keys`. A
        # degraded poll's `per_team` is the census (see `compute_status`), so
        # persisting it would forget an org that left the census, and once the
        # poll recovered the shrink set would no longer contain that org —
        # stranding its incidents open forever.
        self._last_confirmed_per_team: set[str] = set()
        # #15104: the PREVIOUS poll's certified census, the reference that makes
        # ``departed`` a TWO-READING claim (see `compute_status`'s
        # ``prior_census``). ``None`` until a certified census has actually been
        # read — a fresh boot is not evidence that anything departed, so the
        # class does not appear at all on the first poll and every prefix keeps
        # today's asserted label for that one poll. Named for the POLL, not for
        # `_last_confirmed_census` (same word, different poll — that one is THIS
        # poll's census).
        self._prev_poll_census: set[str] | None = None
        # #15104: the DEPARTED population, held in its own field rather than
        # round-tripped through `_last_status["per_team"]`. That surface is a
        # PUBLICATION, not a memory: every poll rebuilds it, and a fresh-boot
        # degraded read short-circuits it to `{"unknown": True}` BEFORE any class
        # is computed — so a class keyed only there would be lost exactly when the
        # carry is needed. Advanced ONLY by a poll that certified the population
        # (`departed_credible`), and REVOKED by the pruning pass below on any
        # certified census that names an org — the memory is the single owner of
        # the durable revocation. (An earlier cut bound it to `prior_census`
        # instead and had no pruning pass; that was measured ONE POLL too weak,
        # because the register is overwritten by any answered census that merely
        # omits the org. The sequence is in the pruning pass's comment.)
        self._last_departed: set[str] = set()
        # #3658 review (cycle 8): the eligibility CREDIBILITY reference — the
        # last CONFIRMED PURE CENSUS. Not `per_team` (which is `census ∪
        # r2_orgs`): on an unconfirmed census the fallback `orgs` IS the previous
        # `per_team`, so reusing it would let an R2-only id (a departed org whose
        # prefix outlives it) credential a foreign eligibility read — silencing
        # the whole census and poisoning `_known_eligible`, which never clears
        # by itself.
        self._last_confirmed_census: set[str] = set()
        self._last_status: dict[str, Any] = {}
        self._rss_baseline: int | None = None
        self._start_time: datetime = self._now()

    # ── helpers ─────────────────────────────────────────────────────────────
    def _eligible_set(self, census_orgs: set[str]) -> set[str] | None:
        """The sweep's eligibility set, or None when the gate must be OFF.

        ``census_orgs`` is the org census this poll watches. It is the
        CREDIBILITY reference: a non-empty eligibility set that shares no id
        with it is not usable evidence and is treated as unconfirmed (see the
        check below). Deliberately the CENSUS and not the union with the R2
        listing — a ``backups/<id>/`` prefix outlives a departed or foreign
        org until lifecycle purge, so an R2-only id must not be able to make an
        otherwise-foreign eligibility read look healthy.

        ``None`` means "every org is a backup target": no provider is wired
        (the legacy all-org sweep), or eligibility is unconfirmed AND there is
        no last-known-good set. The gate is deliberately fail-OPEN toward
        ALERTING — an unconfirmed eligibility read must never silence a
        genuine NEVER_BACKED_UP, and the census provider already degrades to
        ``[]`` (no alerts) on its own failure.

        An unconfirmed read (a raise, a non-id-set value, the provider
        returning ``None``, or an EMPTY result) does NOT re-open the whole
        non-eligible census: it falls back to the last CONFIRMED set, exactly
        as a degraded R2 poll evaluates from the last-known-good cache, and
        reports ``eligible_degraded``. An empty result is treated as
        unconfirmed rather than as "no org is eligible" because the two are
        indistinguishable here and the confirmed reading would resolve the
        entire DR surface while claiming eligibility was healthy. Only a
        first-contact failure — no confirmed set yet — leaves the gate off
        (pre-#3658 parity, the fail-open-toward-alerting direction); that case
        is reported by ``eligible_degraded`` as well.

        Known residual (bounded, documented in `docs/ops/registry-backup-dr.md`):
        while eligibility reads keep failing, an org that BECOMES eligible
        after the last confirmed read is classified ``not_eligible`` and its
        NEVER_BACKED_UP is withheld until a read succeeds — the mirror of the
        fail-open first-contact case. ``eligible_degraded`` surfaces it.
        """
        if self._eligible is None:
            self._eligible_degraded = False
            return None
        try:
            value = self._eligible()
            if value is None:
                resolved = None
            else:
                # str/bytes and Mapping are iterable in ways that yield
                # NON-ids (characters; keys). So is a mapping VIEW —
                # `dict.keys()` is a MappingView, NOT a Mapping, and would slip
                # past a Mapping-only check. Reject them explicitly rather than
                # leaving it to the credibility check below, so the failure is
                # named for what it is.
                if isinstance(value, (str, bytes, Mapping, MappingView)):
                    raise TypeError(
                        f"eligibility provider returned {type(value).__name__}, not a str id set")
                # Materialise ONCE: validating a one-shot iterator would
                # exhaust it and cache an EMPTY confirmed set.
                seq = list(value)
                if not all(isinstance(v, str) for v in seq):
                    raise TypeError("eligibility provider returned non-str ids")
                resolved = set(seq)
                # CREDIBILITY, not shape (review cycles 3-5). The harmful
                # reading of an eligibility set is a NON-EMPTY set that names
                # no org we actually watch: every census org then reads
                # `not_eligible` and the whole DR surface is resolved — total
                # alerting silence, the one outcome this gate must never
                # produce. No shape rule closes that class: `array('u',
                # "team_a")`, `iter("team_a")`, a generator over a string, a
                # Mapping's keys, a padded id and a foreign id ALL form a
                # plausible-looking set while matching nothing. Requiring the
                # set to overlap the CENSUS does close it, and it is the honest
                # test — a set naming no org we are actually tracking is not
                # usable evidence. (The census, not `census ∪ r2_orgs`: an R2
                # prefix outlives a departed org, so an R2-only id must not be
                # able to make a foreign read look healthy.) It degrades like
                # any other unconfirmed read: last-known-good if there is one,
                # else the gate stays OFF (fail open toward ALERTING). The cost
                # is the mirror case — an all-free deployment, or a census read
                # that misses the eligible orgs, keeps the gate off and
                # re-alerts the non-eligible tail until a usable read arrives,
                # which is the SAFE direction.
                if not resolved or not (resolved & census_orgs):
                    raise ValueError(
                        "eligibility set is empty or names no known org "
                        f"({len(resolved)} id(s), 0 matching the census)")
        except CoordinationUnavailable:
            raise
        except Exception as exc:  # never let the gate kill a poll
            logger.warning("eligibility enumeration failed (using last-known-good if any): %s", exc)
            resolved = None
        if resolved is None:
            # `eligible_degraded` means THIS poll's eligibility is not
            # confirmed — set it for a first-contact failure too, not only for
            # a fallback: otherwise an operator cannot tell "no provider
            # wired" from "the eligibility read is failing", and the second
            # is the one that needs attention.
            self._eligible_degraded = True
            cached = self._known_eligible
            # The CACHED set must also stay credible against the CURRENT census
            # (review cycle 10): after a census turnover a stale cached set
            # names none of the orgs we now watch, and returning it as the gate
            # would `not_eligible` every one of them — the total-silence class
            # the credibility check above exists to close. Fail OPEN instead
            # (gate off ⇒ over-alerting).
            if cached and not (cached & census_orgs):
                return None
            return cached
        self._known_eligible = resolved
        self._eligible_degraded = False
        return resolved

    def _simulate_age(self, now: datetime) -> datetime | None:
        """Newest non-expired simulate-stale object (forces stale evaluation)."""
        if not self._simulate_enabled:
            return None
        newest: datetime | None = None
        for k in self._storage.list(SIMULATE_PREFIX):
            state = _read_json(self._storage, k)
            expires = state.get("expires_at")
            age_ts = state.get("age_ts")
            if not expires or not age_ts:
                continue
            try:
                if now >= datetime.fromisoformat(expires):
                    continue  # expired — ignore
                age = datetime.fromisoformat(age_ts)
            except ValueError:
                continue
            if newest is None or age < newest:
                newest = age
        return newest

    def poll(self) -> dict[str, Any]:
        """Run one check cycle, propagating coordination loss to the caller."""
        now = self._now()
        try:
            return self._poll_inner(now)
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.exception("watcher poll failed: %s", e)
            # #14981 review P3 (round 11): a RAISED poll is "no classification",
            # not "classified and nothing is unknown". Without this flag the
            # status serves `per_team: {}` beside the default `unknown: false`,
            # and a reader gating on that flag publishes a VERIFIED
            # "0 org(s), the whole pool is a DR target" about a poll that never
            # completed. Assigned on one line with the flag beside it, so the
            # failed-poll shape cannot diverge from the status it describes.
            # ⛔ The round-12 review asked for the previous wording ("Same line …
            # so the file's line-numbered cites do not shift") to be DELETED, and
            # it was right to: the assurance was false on its own commit, whose
            # +7-line comment block above this assignment moved
            # `interval_seconds` from `:1763` to `:1770` and red-rotted the
            # cite in registry-cron.sh's WATCHER_STALE_MIN note (#14981 review F8).
            # ⛔ CITED BY SYMBOL, NOT BY LINE — the first version of this very
            # sentence said `registry-cron.sh:66` and ONE rewrap of its own
            # paragraph moved the token it named to `:67`, red-rotting the cite
            # inside the fix for a rotted cite (#14981 review round 16, R2). A
            # comment asserting a property of another file's line numbers is a
            # claim that cannot survive that file's next edit, so it is not made.
            self._last_status = {"poll_error": str(e), "unknown": True}
            return self._last_status

    def _poll_inner(self, now: datetime) -> dict[str, Any]:
        # ── R2 read (the only external read the daemon makes). ──
        # #8422: `r2_reachable` is the REACHABILITY tier's own evidence, measured
        # per poll: a completed read proves it on the healthy path, the
        # bucket-level HEAD proves it on the failed one (see
        # `_r2_bucket_reachable`). Pre-bound so the alert legs below can never
        # read an unbound name on a path this method does not anticipate.
        r2_reachable: bool | None = None
        try:
            r2_orgs = _org_prefixes(self._storage)
            # (The `ops/state.json` read that used to sit here was dead — the
            # name was never read, and only escaped ruff because the alert
            # loops below rebound it. #3031 moved those loops into
            # `_drive_alerts`, which is what exposed it.)
            heartbeat = self._heartbeat_reader()
            driver_ts: datetime | None = None
            try:
                driver_ts = datetime.fromisoformat(heartbeat.get("ran_at", ""))
            except (ValueError, TypeError):
                driver_ts = None
            newest_by_org = {t: _newest_backup_ts(self._storage, t) for t in r2_orgs}
            state_orgs = [
                k.split("/")[2]
                for k in self._storage.list("ops/teams/")
                # ONLY the 4-segment org mirror (ops/teams/{org}/state.json)
                # is the org surface. The #2313 per-graph states
                # (ops/teams/{org}/graphs/{gid}/state.json — 6 segments) ride
                # the per-graph surface and must not suppress the default
                # graph's METADATA_LOST when its mirror is missing (#2367).
                if k.endswith("/state.json") and len(k.split("/")) == 4
            ]
            r2_ok = True
            # A completed read IS a reachability observation (the read itself
            # reached the substrate), so the tier leg below can clear R2_DOWN on
            # it without needing the bucket probe.
            r2_reachable = True
            # Cache the last-known-good surface for degraded polls.
            self._known_newest = newest_by_org
            self._known_state_orgs = state_orgs
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("R2 read failed (r2_ok=false): %s", e)
            r2_orgs, state_orgs, newest_by_org, driver_ts, r2_ok = [], [], {}, None, False
            if not self._known_good:
                self._last_status = {"unknown": True, "r2_ok": False}
                return self._last_status
            # #8422: a FAILED read is ambiguous between the two R2 tiers, so ask
            # the bucket-level probe which one this is BEFORE evaluating the
            # cached surface. Measured here (not in the alert leg) because it is
            # a property of THIS poll's failure: the read failed, and the probe
            # says whether the substrate answered anyway. `_r2_bucket_reachable`
            # is False when there is no evidence, which keeps the reachability
            # tier — the pre-#8422 label — so nothing is relabelled without
            # evidence.
            r2_reachable = _r2_bucket_reachable(self._storage)
            # Degraded from known-good: evaluate from the CACHED surface (review
            # P1-2 — never reclassify from an empty cache; that fabricates stale).
            r2_orgs = list(self._last_status.get("per_team", {}).keys())
            newest_by_org = dict(getattr(self, "_known_newest", {}) or {})
            state_orgs = list(getattr(self, "_known_state_orgs", []) or [])

        # ── org census (the per-team denominator) ──
        # A None/raise is an UNCONFIRMED census, NOT an empty universe: the
        # control plane can fail while R2 stays healthy, and a fabricated-empty
        # census would resolve real incidents (the per-graph surface guards
        # this with `graph_surface_confirmed`; the org surface needs the same).
        # Evaluate from the last-known surface instead, exactly like a
        # degraded R2 poll.
        try:
            raw_orgs = self._orgs()
        except CoordinationUnavailable:
            raise
        except Exception as exc:  # never let a census failure kill the poll
            logger.warning("team enumeration failed (using last-known census): %s", exc)
            raw_orgs = None
        census_confirmed = raw_orgs is not None
        # #15104: the reference for the DEPARTED class — the PREVIOUS certified
        # census, captured BEFORE this poll's read replaces it. `None` means no
        # certified census has been seen yet (fresh boot, or every read so far
        # failed), which is NOT evidence that anything departed: the class then
        # does not appear at all and every prefix keeps today's asserted label.
        # Combined with `census_certified` this makes "departed" a TWO-READING
        # claim, so one short census read can never resolve a live org's alarm.
        prior_census = self._prev_poll_census
        # #15104 review P1: the DEPARTED memory, so an uncertifiable read carries
        # a certified departure forward instead of re-deriving an age claim for it
        # (and re-filing a per-tenant STALE per org, per blip).
        carried_departed = set(self._last_departed)
        if raw_orgs is None:
            orgs = list(self._last_status.get("per_team", {}).keys())
        else:
            orgs = list(raw_orgs)
            # #15104 review P1: advance the hysteresis reference ONLY from a
            # census that could support a departure claim at all — non-empty and
            # sharing an id with the pool. Otherwise a single answered-but-empty
            # (or foreign) read would become the reference, and the NEXT poll
            # would read a normal census as "absent twice" and depart a live org
            # on its first real absence.
            if orgs and (set(orgs) & set(r2_orgs)):
                self._prev_poll_census = set(orgs)
            # Derived from the MATERIALISED list the classifier uses, not from
            # `raw_orgs`: `str()`-coercing a separate view of it made the
            # reference and `compute_status` disagree (a stringified reference
            # credentialed an eligibility read while every raw id still read
            # `not_eligible` — silence reported as healthy), and re-iterating a
            # one-shot iterator left the reference EMPTY, permanently rejecting
            # every later correct read (#3658 review, cycle 9).
            self._last_confirmed_census = set(orgs)
        eligible_orgs = self._eligible_set(self._last_confirmed_census)

        # ── #2313 per-graph surface (custom graphs; the default rides the
        # org surface). Scans R2 per seam graph; on R2 failure falls back to
        # the last-known-good cache (degraded polls keep the custom surface
        # honest — same policy as the org surface). ──
        graph_r2_ok = r2_ok
        graph_surface_confirmed = graph_r2_ok
        # The enumeration used for the STATUS table is cached from the surface
        # scan (cycle-2 review P1): the two loops used to call `_graphs_for(t)`
        # independently, so a control-plane failure on only the SECOND read left
        # `graph_surface_confirmed` True while `per_graph` was missing that team —
        # a live graph then looked VANISHED, its incidents were closed, and it was
        # re-opened on the next poll (fabricated false recovery + ✅/🚨 flap).
        # `per_graph` is therefore built from THIS cached read, so the resolved
        # surface is exactly the surface the gate judged. The second read is not
        # gone, though: it is restored in the build loop as a CONFIRMATION read
        # that gates the shrink DECISION only (#3405 review P2), so one silently
        # TRUNCATED enumeration cannot resolve a live graph's incidents — the
        # confirmation read disagrees with the cache and clears
        # `graph_surface_confirmed`, while `per_graph` itself stays on the CACHED
        # list (an inconsistent read never drops keys either).
        gids_by_team: dict[str, list[str] | None] = {}
        try:
            graph_newest: dict[str, datetime] = {}
            graph_state: set[str] = set()
            if graph_r2_ok:
                for t in sorted(set(r2_orgs + orgs)):
                    if eligible_orgs is not None and t not in eligible_orgs:
                        # #3658: the sweep only archives ELIGIBLE orgs, so a
                        # non-eligible org's custom graphs are not
                        # un-backed-up gaps either. Skip them on this surface
                        # too (their keys fall out of per_graph → resolved by
                        # the universe-shrink below).
                        continue
                    gids = self._graphs_for(t)
                    gids_by_team[t] = gids
                    if gids is None:
                        # Control-plane read failed — the custom surface is
                        # UNCONFIRMED this poll. Never open or resolve custom
                        # incidents off a fabricated-empty surface (mirror of
                        # the never-requires-confirmed-listing invariant; a
                        # CP blip at sweep time is exactly when customs age).
                        graph_surface_confirmed = False
                        continue
                    for gid in gids:
                        n = _newest_graph_backup_ts(self._storage, t, gid)
                        if n is not None:
                            graph_newest[f"{t}:{gid}"] = n
                for k in self._storage.list("ops/teams/"):
                    parts = k.split("/")
                    # ops/teams/{org}/graphs/{gid}/state.json → "{org}:{gid}"
                    if (k.endswith("/state.json") and len(parts) == 6
                            and parts[3] == "graphs"):
                        graph_state.add(f"{parts[2]}:{parts[4]}")
                self._known_graph_newest = graph_newest
                self._known_graph_state = graph_state
            else:
                graph_newest = dict(getattr(self, "_known_graph_newest", {}) or {})
                graph_state = set(getattr(self, "_known_graph_state", set()) or set())
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("per-graph R2 read failed (using cache): %s", e)
            graph_r2_ok = False  # scan failure = unconfirmed surface (F1)
            graph_surface_confirmed = False
            graph_newest = dict(getattr(self, "_known_graph_newest", {}) or {})
            graph_state = set(getattr(self, "_known_graph_state", set()) or set())

        try:
            simulate_age = self._simulate_age(now)
        except CoordinationUnavailable:
            raise
        except Exception as e:  # R2 read — fail soft during degraded polls
            logger.warning("simulate read failed: %s", e)
            simulate_age = None
        in_grace = (now - self._start_time).total_seconds() < (self._grace_min * 60)
        status = compute_status(
            now=now,
            orgs=orgs,
            r2_orgs=r2_orgs,
            state_orgs=state_orgs,
            newest_ts_by_org=newest_by_org,
            simulate_age=simulate_age,
            driver_heartbeat_ts=driver_ts,
            r2_ok=r2_ok,
            known_good=self._known_good,
            stale_threshold_min=self._stale_min,
            driver_down_threshold_min=self._driver_down_min,
            in_grace=in_grace,
            kill_switch_off=self._kill_switch_off(),
            eligible_orgs=eligible_orgs,
            # #15104: a CERTIFIED census is what lets an R2-only id mean
            # "departed" instead of "stale". `census_confirmed` is False when
            # the provider raised or returned None, in which case `orgs` is the
            # last-known surface and every prefix keeps today's fail-open label.
            census_certified=census_confirmed,
            prior_census=prior_census,
            carried_departed=carried_departed,
        )
        # #15104: advance the DEPARTED memory ONLY from a poll that certified the
        # population. A read that could not support a claim neither adds nor
        # clears a member in that direction.
        # ⛔ BUT THE REVOCATION MUST BE RECORDED, NOT JUST APPLIED TO ONE LABEL.
        # #15104 review round 2, measured: `prior_census` is a SINGLE-POLL register
        # — any answered census that overlaps the pool overwrites it, whatever its
        # credibility — so it cannot express "a certified census has since NAMED
        # this org". Sequence that broke it:
        #   P2 census absence #2          -> departed, memory={team_a}
        #   P3 census NAMES it, R2 down    -> asserted (yield), memory={team_a}
        #   P3b census OMITS it, R2 down   -> asserted (ONE absence), and
        #                                     `prior_census` is overwritten WITHOUT
        #                                     team_a — the naming evidence is gone
        #   P3c census blip, R2 restored   -> departed  ❌ a LIVE org, on less
        #                                     evidence than the poll before it
        # The memory CAN express it, so the memory owns it: a certified census that
        # names an org SUBTRACTS it here. That is the yield clause's own test
        # (`census_certified and org in orgs_set`), applied to the memory instead of
        # to one poll's label.
        if status.get("departed_credible"):
            self._last_departed = set(status.get("departed") or ())
        elif census_confirmed:
            self._last_departed -= set(orgs)
        self._known_good = r2_ok or self._known_good

        # ── #2313 per-graph status table (custom graphs; the default rides
        # the org surface). Mirrors the per-org table's classes. ──
        per_graph: dict[str, str] = {}
        departed_orgs_on_poll = set(status.get("departed") or ())
        for t in sorted(set(r2_orgs + orgs)):
            if eligible_orgs is not None and t not in eligible_orgs:
                continue  # #3658: no backup is owed to a non-eligible org
            if t in departed_orgs_on_poll:
                # #15104: the org's control-plane row is gone, so there is no
                # "active custom graph" of it to back up — the same shape as
                # `not_eligible`, one class over. Skipping the read also keeps
                # the docstring's table honest ("key omitted"): its graph rows
                # are cascaded with the org, so it normally yields no keys anyway,
                # and if a row lingers a per-graph STALE for a deleted org would
                # be another alarm that can never resolve.
                continue
            # Healthy poll → the cached enumeration from the surface scan (see the
            # gids_by_team comment: a second read could disagree with the gate).
            # Degraded poll → read now, and never classify "never" off it below.
            gids = gids_by_team.get(t) if graph_r2_ok else self._graphs_for(t)
            if gids is None:
                # Control-plane read failed — the custom surface is
                # UNCONFIRMED for this org: never open/resolve custom
                # incidents off a fabricated-empty surface, and never crash
                # the poll (the org-level default surface is the never-
                # silent core and must keep evaluating). This arm must ALSO
                # clear the confirmed flag: the scan above is a SEPARATE
                # `_graphs_for` call, so a provider that answered there and
                # not here would otherwise let this org's keys drop out of
                # per_graph and be resolved by the universe-shrink below — a
                # fabricated recovery off an unconfirmed surface.
                graph_surface_confirmed = False
                continue
            if graph_r2_ok:
                # CONFIRMATION read — main's second read, restored for the SHRINK
                # DECISION only (#3405 review P2). The cache above is the single
                # source for `per_graph`, but it also removed the redundancy that
                # caught a single silently-TRUNCATED enumeration (the documented
                # PostgREST `db-max-rows` fail-open class): a short scan read would
                # drop a live graph's key out of `per_graph`, and the
                # universe-shrink would then resolve its still-active incidents —
                # a fabricated false recovery, re-opened when the full read returns
                # (✅/🚨 flap). So re-read here and clear the flag when the re-read
                # is UNCONFIRMED (None) or DISAGREES with the cached set. `per_graph`
                # below still uses the CACHED list, so an inconsistent read can
                # never drop keys: the worst case is a one-poll DEFERRAL of a
                # legitimate vanish — a deliberate trade, because a deferred
                # resolve is honest while a fabricated one pages an operator about
                # a recovery that did not happen.
                confirm = self._graphs_for(t)
                if confirm is None or set(confirm) != set(gids):
                    graph_surface_confirmed = False
            for gid in gids:
                key = f"{t}:{gid}"
                newest = graph_newest.get(key)
                if newest is None:
                    # "never" REQUIRES a confirmed listing (module docstring
                    # invariant). On a HEALTHY scan, absence from R2 IS the
                    # confirmed listing → never. On a DEGRADED surface (R2
                    # down OR the graph scan failed), a cache-miss graph is
                    # UNCONFIRMED — never fabricate NEVER_BACKED_UP; classify
                    # stale (same as the org table's cache-miss handling) so
                    # an unseen graph at worst reads as "can't confirm a
                    # fresh archive".
                    if not graph_r2_ok:
                        per_graph[key] = "stale"
                    elif key in graph_state:
                        # #2374: per-graph state EXISTS but no archives —
                        # mirror the org surface's backup-set-missing class
                        # (archives lost/pruned), NOT "never" (never backed
                        # up is impossible once state exists: state is
                        # written only after a successful dump). Bulk-deleted
                        # archives must triage as a missing set, not as a
                        # graph that never produced a backup.
                        per_graph[key] = "backup_set_missing"
                    else:
                        per_graph[key] = "never"
                    continue
                age_min = (now - newest).total_seconds() / 60.0
                per_graph[key] = "stale" if age_min > self._stale_min else "ok"
                if key not in graph_state and t in orgs:
                    per_graph[key] = "stamp_missing"
        # Universe shrink: graphs no longer on the seam surface (deleted /
        # ineligible) resolve their incidents — but ONLY on a CONFIRMED surface.
        # A degraded R2 or a failed control-plane read must never resolve real
        # incidents (a CP blip at sweep time is exactly when customs age into
        # staleness; delete-to-resolve would close the issue and re-file a fresh
        # one on recovery — fabricated false recovery).
        # #3031 (review): this was ON the poll's critical path OUTSIDE any
        # containment — a raise here escaped before the heartbeat and fabricated
        # the very WATCHER_DOWN this change removes. Same gate, contained.
        if graph_surface_confirmed:
            self._resolve_vanished_graphs(per_graph)
        prev_per_team = set(self._last_confirmed_per_team)
        status = dict(status)
        status["per_graph"] = per_graph
        status["eligible_degraded"] = self._eligible_degraded
        check_lease()
        self._last_status = status

        # ── Drive the alert store (no graph writes anywhere here). ──
        # Hoisted out of the grace/unknown gate: the shrink reference below is
        # re-baselined even while in grace (review cycle 10).
        r2_confirmed = r2_ok is True
        if not status.get("unknown") and not status.get("in_grace"):
            # #3031: the (fail-soft) alert drive, extraction of the inline loops
            # below. #3658's gating is carried in: `census_confirmed` gates the
            # org universe-shrink and `r2_ok` gates every archive-derived resolve.
            self._drive_alerts(
                status, r2_ok,
                r2_reachable=r2_reachable,
                prev_per_team=prev_per_team,
                census_confirmed=census_confirmed,
                newest_ts_by_org=newest_by_org,
                newest_ts_by_graph=graph_newest,
                graph_r2_ok=graph_r2_ok,
                now=now,
                simulate_age=simulate_age,
            )

        # Re-baseline the universe-shrink reference ONLY on a confirmed poll (the
        # `_last_graph_keys` convention) — and OUTSIDE the grace/unknown gate.
        # Inside it, the reference would stay EMPTY for the whole grace window
        # (120 min by default, restarted on every process boot), so an org that
        # left the census across the grace boundary would never be shrunk out
        # and its incidents would strand open forever — a regression against
        # HEAD, whose `_last_status` was assigned before that gate (review
        # cycle 10).
        if census_confirmed and r2_confirmed:
            self._last_confirmed_per_team = set(status["per_team"])

        # ── Heartbeat + pending-push retries (R2 writes — safe to skip when down). ──
        check_lease()
        try:
            self._storage.upload(
                HEARTBEAT_KEY,
                json.dumps(
                    {
                        "last_poll_at": now.isoformat(),
                        "r2_ok": r2_ok,
                        "eligible_degraded": self._eligible_degraded,
                        "status": status.get("per_team", {}),
                        "no_teams": status["no_teams"],
                        "unknown": status["unknown"],
                        "departed_carried": status["departed_carried"],
                    }
                ).encode(),
                content_type="application/json",
            )
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("heartbeat write failed: %s", e)
        check_lease()
        try:
            self._alerts.retry_pending()
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("pending-push retry failed: %s", e)

        self._check_memory()
        return status

    def _resolve_vanished_graphs(self, per_graph: dict[str, Any]) -> None:
        """Close the incidents of graphs no longer on the seam surface.

        Only ever called on a CONFIRMED surface (a degraded R2 or a failed
        control-plane read must never resolve real incidents — a CP blip at sweep
        time is exactly when customs age into staleness, and delete-to-resolve
        would close the issue and re-file a fresh one on recovery: fabricated
        false recovery).

        #3031 (review): contained like every other alert leg. The extraction also
        # fixed the retry semantics for the new raise-on-close-failure contract
        # (cycle-2 review P1): `resolve_incident` RAISES when the close fails (a
        # `False` return only ever means "nothing was open"), so a key whose close
        # failed is kept in `_last_graph_keys` and the `prev - cur` diff still
        # contains it next poll. Retiring it would have documented a retry that
        # never happened and orphaned the incident forever — the graph is gone, so
        # no other surface ever revisits it.

        #5191: the leg goes through the SAME shared `_alert_leg` the alert drive
        # uses, so containment is single-sourced rather than duplicated here. The
        # contract is identical (a raising close never escapes the poll; a failed
        # leg is re-evaluated next poll), and it fixes a divergence this path had:
        # `CloseCooldown` — "still open, backing off", a NORMAL state — was logged
        # with a full exception traceback as though it were a crash. `_alert_leg`
        # logs it at INFO. Deferral (not in-cycle retry) is deliberate: ADR-011's
        # "the driver's next healthy run closes it".
        """
        pending: set[str] = set()
        try:
            prev_graph_keys = set(getattr(self, "_last_graph_keys", set()))
            cur_graph_keys = set(per_graph)
            for key in sorted(prev_graph_keys - cur_graph_keys):
                for kind in (KIND_STALE, KIND_NEVER_BACKED_UP, KIND_METADATA_LOST,
                             KIND_BACKUP_SET_MISSING):
                    # False covers BOTH "close failed" and "cooling down" — the
                    # key is kept pending either way, which is exactly the retry
                    # semantics this path had before.
                    if not self._alert_leg("resolve_incident", kind, key):
                        pending.add(key)
            # A pending key is no longer in `cur`, so keeping it in the set makes
            # the next poll's diff re-include it.
            self._last_graph_keys = cur_graph_keys | pending
        except CoordinationUnavailable:
            raise
        except Exception:
            logger.exception(
                "vanished-graph resolution failed — heartbeat unaffected "
                "(retried next poll)"
            )

    def _alert_leg(self, op: str, kind: str, subject: str = "",
                   detail: dict[str, Any] | None = None) -> bool:
        """One alert-store leg, contained AND attributed (#3031 cycle-2 review P2).

        Contained per leg rather than per block, for two reasons:
        * attribution — `logger.exception` prints a traceback into alert_store
          internals but no locals, so a block-level log left the operator unable
          to tell WHICH team/graph/incident leg died;
        * isolation — a single broken incident (or a GitHub outage on one close)
          no longer starves every remaining leg until the next poll. Retry is
          unchanged: the next poll re-evaluates every leg, and the lifecycle is
          dedup-backed and idempotent.

        Returns True when the leg SUCCEEDED. Callers that iterate a shrunken
        universe need that signal to keep a failed subject pending instead of
        retiring it (a swallowed failure + a retired subject is a permanent
        orphan — the defect the graph path had and the team path shared).
        `CloseCooldown` is logged at INFO without a traceback: it means "still
        open, backing off" rather than "something broke".

        #3146: for a resolve leg "SUCCEEDED" means the incident is no longer
        owed — a resolve left ON RECORD by the recovery window
        (``SKIPPED_WINDOW``) or by the authority/freshness refusal is reported as
        NOT successful, so the shrunken-universe callers keep the subject
        pending rather than retiring it while the incident is still open.

        The heartbeat written just after this block is the watcher's own liveness
        evidence, so no leg may ever escape into `poll()` — an escaped exception
        is what fabricated the false WATCHER_DOWN this change removes.
        """
        if op not in ("open_incident", "resolve_incident"):
            # A typo'd op would raise AttributeError into the catch-all below and
            # silently disable EVERY leg while the heartbeat stayed healthy
            # (final-cycle review P2). Fail loudly instead — the bot/daemon
            # watchdogs surface a crash, a green-but-deaf alerter does not.
            raise ValueError(f"unknown alert leg op: {op!r}")
        check_lease()
        try:
            if op == "resolve_incident":
                # #3146: a resolve that did NOT clear the incident must report
                # FAILURE, or a caller iterating a shrunken universe retires the
                # subject on it. The two ways a resolve leaves an incident ON
                # RECORD — the recovery window is unsatisfied
                # (SKIPPED_WINDOW) and the authority/freshness refusal
                # (SKIPPED_FRESH) — therefore return False, exactly like a
                # raising close: the subject stays PENDING and is retried next
                # poll. RESOLVED and ABSENT both mean "nothing is owed", so
                # they return True (ABSENT is the ordinary "was not open" case,
                # not a failure).
                outcome = self._alerts.resolve_incident_state(kind, subject)
                return outcome not in (
                    ResolveOutcome.SKIPPED_FRESH, ResolveOutcome.SKIPPED_WINDOW)
            # The RESOLVE arm returned above, and `op` is validated on entry, so
            # from here on this is always the OPEN. #5047: the filing carries the
            # MEASUREMENT that justified it — `open_incident(kind, subject)` with
            # no detail files a body whose payload is literally `Detail: {}`, an
            # incident nobody reading the tracker can triage, and it is what the
            # watcher-filed per-org `[DR] STALE` issues carry (the older ones were
            # the DRIVER's per-tenant filings, which did carry a measured age and
            # were pooled by #4994).
            # ⚠️ ``detail`` is passed as a third positional argument ONLY where a
            # payload exists (the STALE arms, per-org and per-graph), so an alert store must
            # accept it on ``open_incident``; a 2-argument double raises into the
            # ``except Exception`` below and silently drops that leg.
            if detail is None:
                # Keep every leg WITHOUT a payload on its pre-#5047 call shape: a
                # 3-positional-argument call would fail against any 2-argument
                # store, and the failure is contained per leg (logged, heartbeat
                # healthy) — i.e. silent, and across all kinds at once.
                getattr(self._alerts, op)(kind, subject)
            else:
                getattr(self._alerts, op)(kind, subject, detail)
            return True
        except CloseCooldown as cool:
            logger.info(
                "alert leg cooling down: %s(%s, %r) — %s", op, kind, subject, cool,
            )
            return False
        except CoordinationUnavailable:
            raise
        except Exception:
            logger.exception(
                "alert leg failed: %s(%s, %r) — heartbeat unaffected, "
                "re-evaluated next poll", op, kind, subject,
            )
            return False

    def _stale_evidence(self, org: str, newest: datetime | None,
                        now: datetime | None,
                        simulate_age: datetime | None = None,
                        r2_confirmed: bool = False, *,
                        graph: bool = False) -> dict[str, Any]:
        """The diagnostic payload for a STALE filing (#5047).

        STALE's close condition is an AGE claim, so the measured age and the
        archive it came from are the data a triager needs. Before this the
        watcher passed no detail at all, so every watcher-filed per-org STALE
        issue carried ``Detail: {}`` — no age, no archive, no close condition —
        which is why they could accumulate to 678 filings without a single one
        being assessable (#5047 lists this as its diagnostic-payload symptom).

        The payload states ONLY what was measured, because a payload is exactly
        the wrong place to be approximate — a triager acts on it:

        * ``newest`` is the newest archive the poll had (the org's default graph,
          or one custom graph for the per-graph arm) — measured now, or (on a
          degraded poll) the last CONFIRMED measurement it kept.
        * no ``newest is None`` filing is produced any more. Since #9938 the
          CONFIRMED "state present, no default archive" absence is its OWN class
          (``backup_set_missing``) with its own payload
          (``_backup_set_missing_evidence``), and an UNCONFIRMED cache miss
          opens nothing at all from ``_drive_alerts`` (#9937). The
          ``newest is None`` branch below is therefore kept as keys only and is
          unreachable: it publishes no ``measurement`` and no ``closes_when``.
          The two absences still send a triager to different places, so they do
          not share a string.
        * an ``ops/simulate`` DRILL forces the class without changing the
          archive, so the simulated timestamp is reported as ``simulated_age``
          and NEVER as ``newest_default_archive`` — publishing a key that does
          not exist is the same defect as publishing an age nobody measured.
        """
        try:
            return self._stale_evidence_inner(
                org, newest, now, simulate_age, r2_confirmed, graph=graph)
        except CoordinationUnavailable:
            raise
        except Exception:  # a payload must never abort the alert drive
            logger.exception("could not build STALE evidence for %r", org)
            return {"subject": org, "stale_threshold_min": self._stale_min}

    def _stale_closes_when(self, lead: str, *, graph: bool = False) -> str:
        """``lead`` is the branch-specific recovery, then EVERY shipped arm.

        Composed in ONE place on purpose: the previous shape let a branch assign
        ``closes_when`` itself, and the confirmed-absence branch then silently
        dropped ``not_eligible`` and the universe-shrink leg — a payload that
        lists some closers reads as exhaustive, so a triager whose issue closed
        for an unlisted reason concludes the watcher lies (#9940 review).

        The arms below are the SHIPPED ones, not an aspiration:
          * ``_drive_alerts`` ``never`` / ``stamp_missing`` / ``backup_set_missing``
            -> class change, which closes this one AND opens the matching kind
            (#3294 org exclusivity). ⚠️ For ``stamp_missing`` the close is
            conditional: that class OVERRIDES the age (#9938), so it closes this
            one only when the same poll MEASURED a fresh archive — a class change
            is not a freshness reading;
          * ``_drive_alerts`` ``not_eligible`` -> closes, opens NOTHING (the org
            left the DR surface);
          * ``_drive_alerts`` ``departed`` -> closes, opens NOTHING (the org's
            control-plane row is gone while its archive survives, #15104; like
            ``not_eligible`` it needs no confirmed archive read — this arm is
            SHIPPED, so it belongs in this list, or the list reads exhaustive and
            a triager whose issue closed for it concludes the watcher lies
            (#9940));
          * the universe-shrink leg (``left_per_team``: an org that LEFT
            ``per_team`` entirely — NOT the ``departed`` CLASS, which STAYS in
            ``per_team``) -> the subject is gone;
          * the ``ok`` arm -> a measured-fresh reading.
        Every one goes through ``resolve_incident_state``, so each is held for
        the same recovery window — at the declared default (2) a single poll
        never clears an incident; ``ALERT_RECOVERY_STREAK=1`` is the documented
        "clear now" lever, and then one poll does.
        """
        window = resolve_streak_for(KIND_STALE)
        if graph:
            return (
                f"{lead} ALSO: the graph leaves the control-plane surface "
                "(universe-shrink: the subject is gone). Each is held for "
                f"{window} consecutive confirming poll(s) before it is applied"
                + (", so a single poll never clears this."
                   if window > 1 else "."))
        return (
            f"{lead} ALSO: the org's class changes to NEVER_BACKED_UP / "
            "METADATA_LOST / BACKUP_SET_MISSING — that arm closes this one AND "
            "opens the matching "
            "kind (#3294: exactly the incidents matching the current "
            "classification are open), except that a change to METADATA_LOST "
            "closes this one only when the same poll MEASURED an archive fresh "
            "(#9938: that class overrides the age, so the class change alone is "
            "not a freshness reading); or the class changes to not_eligible "
            "(the org left the DR surface: this closes and NOTHING is opened) or "
            "to departed (the org's control-plane row is gone while its archive "
            "survives, #15104: this closes and NOTHING is opened, and no "
            "confirmed archive read is needed); "
            "or the org leaves the census and its archive listing entirely "
            "(universe-shrink: the subject is gone). Each is held for "
            f"{window} consecutive confirming poll(s) before it is applied"
            # ⚠️ Only when the window actually exceeds one: ALERT_RECOVERY_STREAK=1
            # is the documented "clear now" lever, and interpolating the window
            # into a fixed "a single poll never clears this" produced a body that
            # contradicts itself ("held for 1 poll … never clears on one poll").
            + (", so a single poll never clears this." if window > 1 else "."))

    def _stale_evidence_inner(self, org: str, newest: datetime | None,
                              now: datetime | None,
                              simulate_age: datetime | None,
                              r2_confirmed: bool, *,
                              graph: bool = False) -> dict[str, Any]:
        evidence: dict[str, Any] = {
            "subject": org,
            "stale_threshold_min": self._stale_min,
        }
        fresh_arm = (
            ("a backup manifest for this graph is MEASURED no older than "
             f"{self._stale_min}m under this graph's R2 prefix (the `ok` arm — a "
             "manifest that merely REAPPEARS does not close it: the reading "
             "must be fresh)")
            if graph else
            ("a default-graph archive is MEASURED no older than "
             f"{self._stale_min}m under this org's R2 prefix (the `ok` arm — an "
             "archive that merely REAPPEARS does not close it: the reading must "
             "be fresh)"))
        if newest is not None:
            evidence["newest_default_archive"] = newest.isoformat()
            if now is not None:
                # ``compute_status`` compares the FLOAT age (``age > thr``), so
                # the reported number must not floor down to the threshold and
                # make the body read as a false positive — an age of 90m30s is
                # OVER a 90m threshold and must not print "90".
                age_min = max(0, math.ceil((now - newest).total_seconds() / 60.0))
                # ⚠️ The keys are ``age_min`` / ``age_human``, NOT ``age`` /
                # ``age_minutes``, ON PURPOSE: ``alert_store._title`` renders
                # either of those two into the title as ``— last backup <age>``,
                # and the title SHAPE is the adoption contract
                # (``github_issue.incident_title_matches`` — a subject segment
                # must be exact before any `` — `` prose). The payload belongs in
                # the body; the title stays byte-identical so the
                # search-before-file adoption path cannot be changed by a
                # diagnostic field.
                # ``test_stale_payload_does_not_change_the_title_shape`` pins it.
                evidence["age_min"] = age_min
                evidence["age_human"] = (
                    f"{age_min}m" if age_min < 120 else f"{age_min / 60:.1f}h")
            # A degraded poll's kept measurement is a STALE CACHED one, so the age
            # it yields may OVERSTATE the staleness (a newer archive can have
            # landed unobserved: the true newest is >= this one, so the true age
            # is <= this age) — an UPPER bound, not a lower one. It is still
            # reported, because it is real evidence; it just says what it is.
            # Independent of the trigger: the drill branch used to be an `elif`, so
            # an unconfirmed poll carrying a live simulate object also published
            # the cached age as an exact one.
            # One writer for this key: the qualifier is a property of the READING,
            # not of the branch that happened to be taken.
            upper_bound = not r2_confirmed
            if upper_bound:
                evidence["age_is_upper_bound"] = True
            if simulate_age is not None and (
                    now is None or simulate_age < newest):
                # Same newest-primary rule ``compute_status`` applies. Reported
                # as its OWN field: the archive above is the real one.
                evidence["simulated"] = True
                evidence["simulated_age"] = simulate_age.isoformat()
                if now is not None:
                    evidence["simulated_age_min"] = max(
                        0, math.ceil((now - simulate_age).total_seconds() / 60.0))
                evidence["measurement"] = (
                    "this staleness is FORCED BY AN ops/simulate DRILL object, "
                    "not by the archive: `newest_default_archive` above is the "
                    "real newest (age "
                    + str(evidence.get("age_human", "n/a"))
                    + "), and the simulated age is the incident's trigger. Do "
                    "not hunt for a `backups/` key dated `simulated_age`."
                    + (" The archive listing did NOT answer this poll, so the "
                       "age above is the last CONFIRMED reading and may "
                       "OVERSTATE the staleness: a newer archive may have landed "
                       "unobserved." if upper_bound
                       and evidence.get("age_min") is not None else ""))
                evidence["closes_when"] = self._stale_closes_when(
                    "the drill ends (the `ops/simulate` object is deleted, "
                    "refreshed or expires) AND the real archive above is itself "
                    f"measured no older than {self._stale_min}m — if that "
                    "archive is stale too, this stays open FOR THAT REASON:",
                    graph=graph)
            elif not r2_confirmed:
                # A degraded poll keeps the last CONFIRMED measurement, so this
                # timestamp is real but is not necessarily the newest: a newer
                # archive may have landed while the listing was not answering, so
                # the reported age may OVERSTATE the staleness (an UPPER bound on
                # the true newest's age). Saying so is the whole point — an
                # exact-looking age off a blind poll is the same "presented as
                # measured" defect this change removes.
                evidence["measurement"] = (
                    "the archive listing did NOT answer this poll: "
                    "`newest_default_archive` is the last CONFIRMED listing's "
                    "newest, so `age_min` may OVERSTATE the staleness — a newer "
                    "archive may exist unobserved (#3658: a degraded read is not "
                    "a fresh one).")
                evidence["closes_when"] = self._stale_closes_when(
                    f"{fresh_arm}:", graph=graph)
            else:
                evidence["measurement"] = (
                    ("a CONFIRMED listing found this graph's newest archive "
                     "older than the staleness threshold — a MEASURED age, not "
                     "a cache miss.")
                    if graph else
                    ("a CONFIRMED listing found this org's newest default-graph "
                     "archive older than the staleness threshold — a MEASURED "
                     "age, not a cache miss."))
                evidence["closes_when"] = self._stale_closes_when(
                    f"{fresh_arm}:", graph=graph)
        else:
            # ``newest is None`` — unreachable from ``_drive_alerts`` TWO ways,
            # and both are load-bearing:
            #
            # (a) ``r2_confirmed`` — a CONFIRMED absence with team state is its
            #     OWN class since #9938 (``backup_set_missing``, whose payload
            #     is ``_backup_set_missing_evidence``), and with no state the
            #     class is ``never``. So the confirmed path never files a STALE.
            # (b) ``not r2_confirmed`` — an UNMEASURED cache miss must not file
            #     a STALE per org per R2 blip, and that is NOT argument (a)'s:
            #     it holds solely because the ``stale`` arm's open gate blocks
            #     ``newest is None`` (``tortoise/backup_watcher.py``, the
            #     ``if r2_confirmed or (newest_ts_by_org or {}).get(org) is not
            #     None:`` predicate — the shipped #9937 guard).
            #
            # ⛔ Do NOT delete that gate on the strength of (a): the confirmed
            # class explains only the confirmed half, and removing the gate
            # re-opens the per-org flood across every R2 blip (#9937).
            #
            # Kept as keys only: a payload that TELLS a reader the filing was
            # not made is a claim that can only mislead if ever published.
            evidence["newest_default_archive"] = None
        return evidence

    def _backup_set_missing_evidence(self, org: str) -> dict[str, Any]:
        """Payload for the #9938 arm of BACKUP_SET_MISSING — state present, R2
        prefix present, no default manifest.

        This condition was filed as ``stale`` until #9938, and this diagnosis is
        carried onto the kind that NAMES it rather than dropped with the
        relabel: the absence has not changed, only the class. It states ONLY
        what was measured — no age exists here, and R2 connectivity is not the
        suspect.

        The in-flight cause comes FIRST: it is both the most common and the
        benign one, and sending a triager to "bulk delete" on a routine
        in-progress backup is worse than saying nothing. ``create_backup``
        uploads ``dump.enc`` then ``manifest.json``, and this watcher reads the
        manifest key only — so a run between the two uploads is invisible here.
        """
        return {
            "subject": org,
            "newest_default_archive": None,
            "measurement": (
                "a CONFIRMED listing found no default-graph archive (manifest "
                "key) under this org's R2 prefix, while team state EXISTS. MOST "
                "LIKELY a backup is IN FLIGHT: `create_backup` uploads "
                "`dump.enc` before `manifest.json`, so the newest run is "
                "manifest-less for the duration of a dump — re-check in a few "
                "minutes before treating this as loss. If it persists: the "
                "archive SET is missing (bulk delete / prune) or a key's "
                "timestamp does not parse (#9938). R2 connectivity is NOT the "
                "suspect."),
            "closes_when": (
                "a default-graph archive is MEASURED under this org's R2 prefix "
                "— the class becomes `ok`, `stale` or `stamp_missing` — and the "
                "store holds this kind's resolve for the recovery window; an "
                "archive that merely REAPPEARS without a manifest is still not a "
                "measurement. ALSO: the team state disappears — the class is then "
                "`never` and NEVER_BACKED_UP is filed for an arm-(ii) org, or for "
                "an arm-(i) org still in the census (NOT arm (i) of this kind, "
                "which requires state PRESENT); an arm-(i) org ALREADY outside "
                "the census has no `per_team` key at all, so nothing is filed "
                "there and the cross-poll diff resolves this incident — and that "
                "diff is an IN-PROCESS register, so it closes only a subject THIS "
                "process saw on a previous CONFIRMED poll: after a watcher "
                "restart the subject is tracked nowhere and the incident needs a "
                "MANUAL close (the arm-(i) residual, `docs/ops/registry-backup-dr.md` "
                "§How incidents CLOSE). ALSO: the class becomes `not_eligible` "
                "(the org left the DR surface: this closes and "
                "NOTHING is opened) or `departed` (#15104: the org's control-plane "
                "row is gone while its archive survives — closes and opens "
                "nothing, and needs no confirmed archive read). ⛔ NOT a closer: the org leaving the "
                "`per_team` CENSUS while it remains ELIGIBLE and its state "
                "lingers — `compute_status` re-lists every ELIGIBLE state-only "
                "org from `state_orgs` regardless of census membership, and arm "
                "(ii) becomes arm (i) once its prefix goes, so the subject stays "
                "in this kind's set and the incident stays open. (Leaving the "
                "ELIGIBLE set is the exception that does close it, by one "
                "of two mechanisms, and WHICH one depends on where the org went: "
                "a subject the CENSUS still names but the eligible set does not "
                "reads `not_eligible` and is resolved by that branch; a subject "
                "with NO control-plane row whose R2 prefix survives reads "
                "`departed` (#15104) and is resolved by the `departed` branch "
                "(this change — an R2-only id under a CERTIFIED census no longer "
                "falls into `not_eligible`, because that label would send a "
                "triager to the tier filter for a deleted org). Both ARE "
                "`per_team` keys — `compute_status` walks the UNION of the census "
                "and the R2 listing — which is why the cross-poll diff excludes "
                "both (`not_eligible_orgs` and `departed_orgs`); only a "
                "subject absent from BOTH surfaces (the arm-(i) shape: state "
                "present, no prefix, gone from the census) has no key at all, "
                "and THAT is the one the cross-poll diff resolves — and only "
                "while the eligibility gate is ON and excludes it, since with "
                "the gate OFF the state-only loop re-lists it into this kind's "
                "census and the diff cannot see it, so it needs a manual "
                "close.)"),
        }

    def _measured_fresh(self, org: str,
                        newest_ts_by_org: dict[str, datetime] | None,
                        now: datetime | None,
                        simulate_age: datetime | None) -> bool:
        """True only when THIS poll MEASURED this org's newest default archive
        at or under the staleness threshold (#9938).

        The one thing a class change may not stand in for. ``compute_status``
        OVERRIDES the age classification with ``stamp_missing``, so a
        stale-AND-stateless org arrives in that arm carrying its OLD archive;
        resolving STALE off the class change would close an incident whose
        subject (an old archive) is still true, having measured nothing.

        Same newest-primary rule ``compute_status`` applies, so a non-expired
        ``ops/simulate`` drill object wins selection and can never be mistaken
        for freshness. A cache miss and an unparsed timestamp return ``False``.
        This helper does NOT know whether the poll answered: a DEGRADED poll
        hands it the last CONFIRMED measurement and can return ``True``, so
        every caller MUST gate it on ``r2_confirmed`` — absence of a measurement
        is not freshness (#9937/#9940).
        """
        newest = (newest_ts_by_org or {}).get(org)
        if newest is None or now is None:
            return False
        if simulate_age is not None and simulate_age < newest:
            newest = simulate_age
        return (now - newest).total_seconds() / 60.0 <= self._stale_min

    def _drive_alerts(self, status: dict[str, Any], r2_ok: bool | None,
                      *, r2_reachable: bool | None = None,
                      prev_per_team: set[str] | None = None,
                      census_confirmed: bool = False,
                      newest_ts_by_org: dict[str, datetime] | None = None,
                      newest_ts_by_graph: dict[str, datetime] | None = None,
                      graph_r2_ok: bool | None = None,
                      now: datetime | None = None,
                      simulate_age: datetime | None = None) -> None:
        """#3031: drive the alert store — fail-soft, never at the heartbeat's expense.

        The heartbeat written right after this call is the watcher's OWN
        liveness evidence: the DR driver files WATCHER_DOWN when it goes stale.
        The alerts share the same R2 store, so the degraded condition that
        the reachability tier (R2_DOWN) exists to report is exactly the one that
        makes
        ``open_incident``/``resolve_incident`` raise (``_read_json`` re-raises a
        read ``RuntimeError``; ``create_if_not_exists`` re-raises anything that
        is neither 412 nor an accepted fallback). Uncontained, that exception
        escaped ``_poll_inner``, was swallowed by ``poll()``, and skipped the
        heartbeat — so a broken alert path fabricated a *different*, false
        incident (WATCHER_DOWN) and masked the real R2 fault.

        The block is best-effort AND per-leg contained: a leg that fails is logged
        with its (op, kind, subject) and the remaining legs still run (see
        ``_alert_leg``). The outer guard below is therefore only reachable for a
        structural defect in the status dict, not for an ordinary store failure.
        If a leg fails, the next poll re-evaluates it — the lifecycle is
        dedup-backed and idempotent. That is the deliberate trade for never losing
        the heartbeat.

        #3658 semantics are carried through unchanged and only routed through
        ``_alert_leg``: ``r2_confirmed`` (``r2_ok is True``) gates every
        ARCHIVE-DERIVED resolve — a degraded poll does not MEASURE the archive
        surface, so resolving off it is a fabricated recovery — while the
        ``not_eligible`` arm's resolves stay UNGATED (eligibility is a
        control-plane fact, not an R2 measurement). The org universe-shrink
        additionally requires ``census_confirmed``.

        #8422 — ``r2_reachable`` is the REACHABILITY tier's own evidence, and it
        is what keeps the two R2 kinds (#3147) off each other's probe. It is
        ``True`` when a completed read proved the substrate answered, or when the
        bucket-level HEAD did on a failed read; ``False`` when the failure stands
        unanswered; ``None`` when the caller did not measure it (a direct caller
        that only knows ``r2_ok``), which reads as "not reachable" and therefore
        keeps the pre-#8422 filing. The two legs below use it as the ONLY
        discriminator between ``R2_DOWN`` and ``R2_UNLISTABLE``.
        """
        try:
            r2_confirmed = r2_ok is True
            for org, state in status["per_team"].items():
                # Each state resolves the kinds it is NOT the current truth for,
                # so a transition (e.g. `stamp_missing`→`stale`) cannot leave a
                # stale incident open beside the new one.
                if state == "never":
                    if r2_confirmed:
                        self._alert_leg("resolve_incident", KIND_STALE, org)
                        self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
                    self._alert_leg("open_incident", KIND_NEVER_BACKED_UP, org)
                elif state == "stale":
                    if r2_confirmed:
                        self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                        self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
                    # An UNMEASURED ``stale`` is not an age claim. On a DEGRADED
                    # poll a no-archive org lands in this arm from the census
                    # (``compute_status`` substitutes ``r2_orgs = orgs``), and
                    # opening STALE off it files a NEW issue for every no-archive
                    # org on every R2 blip — the same "one unchanged condition,
                    # repeated issues" defect this change removes from the
                    # healthy flip ON THIS SURFACE (the resolve side is already
                    # gated; the open side was not). The per-graph arm below
                    # still opens STALE off an unmeasured `newest is None`, so
                    # the twin surface's repeat-filing class is NOT closed here
                    # (documented in the runbook's STALE row and recorded on
                    # #9937 — NOT fixed here).
                    # Nothing is silenced by skipping it: the
                    # platform-scoped kinds R2_DOWN/R2_UNLISTABLE are the incidents for that
                    # poll, and they are opened/kept by the legs below.
                    if r2_confirmed or (newest_ts_by_org or {}).get(org) is not None:
                        self._alert_leg(
                            "open_incident", KIND_STALE, org,
                            detail=self._stale_evidence(
                                org, (newest_ts_by_org or {}).get(org), now,
                                simulate_age, r2_confirmed),
                        )
                elif state == "stamp_missing":
                    if r2_confirmed:
                        # #9938: ``stamp_missing`` is computed AFTER the age
                        # classification and OVERRIDES it (``compute_status``),
                        # so a stale-AND-stateless org lands here while its old
                        # archive is still the newest one. Resolving STALE off
                        # the CLASS CHANGE therefore closed a STALE nobody
                        # re-measured — a false recovery, and the same rule
                        # #9937/#9940 establish (`stale` may only be resolved
                        # from a measured age <= the threshold). A class change
                        # is not a freshness reading.
                        if self._measured_fresh(
                                org, newest_ts_by_org, now, simulate_age):
                            self._alert_leg("resolve_incident", KIND_STALE, org)
                        # NEVER_BACKED_UP needs no age: an archive EXISTS, which
                        # is positive evidence against "never backed up".
                        self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                    self._alert_leg("open_incident", KIND_METADATA_LOST, org)
                elif state == "backup_set_missing":
                    # #9938: a CONFIRMED listing found NO default manifest for an
                    # org whose team state EXISTS (state is written only after a
                    # successful dump), so the archive SET is what is missing.
                    # It is not an age and it is not ``never`` (#2374).
                    #
                    # The kind's OPEN and its reconciliation are NOT here: this
                    # org is in ``status["backup_set_missing"]``, and the ONE
                    # BACKUP_SET_MISSING block below owns both (open gated on a
                    # confirmed read; resolve by the census diff). This arm only
                    # closes the kinds this classification is not the truth for,
                    # so exactly the incidents matching the current class stay
                    # open (#3294) instead of the old "resolves STALE" habit that
                    # left an age incident open beside a missing-set one.
                    if r2_confirmed:
                        self._alert_leg("resolve_incident", KIND_STALE, org)
                        self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                        self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
                elif state == "not_eligible":
                    # #3658: an org the sweep does not target is not a DR
                    # gap. Open nothing — and close everything a previous
                    # (eligible) poll opened, so an org that is downgraded
                    # to free does not leave an incident behind forever.
                    # NOT gated on `r2_confirmed`: eligibility is a
                    # control-plane fact, not an R2 measurement.
                    self._alert_leg("resolve_incident", KIND_STALE, org)
                    self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                    self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
                    self._alert_leg("resolve_incident", KIND_BACKUP_SET_MISSING, org)
                elif state == "departed":
                    # #15104 (Decision 1B): the org's control-plane row is GONE
                    # (absent from a CERTIFIED census) while its R2 prefix — and
                    # possibly its archive AGE — survives. Nothing will ever
                    # write that pool again, so every archive-derived kind for
                    # this subject is unsatisfiable by construction: open
                    # nothing and close what a previous (present) census opened.
                    # This is the #14981/``not_eligible`` shape one step further
                    # out, and for the same reason: an alert that cannot resolve
                    # is not an alert, it is a permanently red surface.
                    #
                    # NOT gated on `r2_confirmed`, exactly like ``not_eligible``:
                    # a departure is a CONTROL-PLANE fact, not an R2 measurement.
                    # It is CREATED only by a certified census and CARRIED through
                    # a blind one (see `compute_status`), and a certified census
                    # that names the org revokes it either way.
                    # The population stays COUNTED and DISCLOSED — the driver's
                    # pool leg names it on its verdict line and in the pooled
                    # incident body — so this closes the per-tenant noise without
                    # silencing the fact that those archives exist.
                    self._alert_leg("resolve_incident", KIND_STALE, org)
                    self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                    self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
                    self._alert_leg("resolve_incident", KIND_BACKUP_SET_MISSING, org)
                else:
                    if r2_confirmed:
                        self._alert_leg("resolve_incident", KIND_STALE, org)
                        self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, org)
                        self._alert_leg("resolve_incident", KIND_METADATA_LOST, org)
            # Universe shrink: an org that LEFT the census (partial or full —
            # `no_teams` is the degenerate case) keeps no DR incident. The
            # per-org loop above only maintains orgs in THIS poll's census, so
            # without this an org that LEFT `per_team` (``left_per_team`` — not
            # the `departed` CLASS, which stays in `per_team` and is closed by its
            # own arm) keeps its incidents open forever (and drops out of
            # `_last_status`, making them un-closeable). Gated on a
            # CONFIRMED census AND a confirmed archive read: a control-plane
            # blip must never resolve a real incident, and on a degraded R2
            # poll `per_team` is the census, not a faithful archive surface
            # (mirror of the per-graph `graph_surface_confirmed`).
            #
            # SAFETY INVARIANT, relied on deliberately: `per_team` is
            # `census ∪ r2_orgs`, so an org can leave it only by leaving the
            # CENSUS *and* having no R2 archive listing. An org that still
            # holds archives therefore can never be shrunk here — which is what
            # keeps a silently SHORT census read (the documented PostgREST
            # `db-max-rows` fail-open class) from resolving a real incident for
            # an org whose data is present. Residual: a short read can still
            # close a NO-ARCHIVE org's NEVER_BACKED_UP, which the next complete
            # poll re-files (filed as a follow-up).
            #
            # NOTE: `BACKUP_SET_MISSING` is deliberately NOT in this tuple. It
            # is state/archive-derived, not census-derived: `compute_status`
            # re-lists a departed state-only org in `backup_set_missing`, so
            # resolving it here would be immediately undone by the BSM open
            # later in this same poll — emitting a false "resolved" push and
            # filing a fresh incident for a still-active condition (review
            # cycle 3). Its own block (open + positive scan + cross-poll diff)
            # fully reconciles it.
            #
            # An org whose resolve FAILED stays pending (our #3031 cycle P1):
            # `prev_per_team` is a one-shot snapshot, so without carrying the
            # failure forward the subject would never be retried and the
            # incident would be orphaned forever (the same defect the graph
            # path had, fixed the same way).
            if census_confirmed and r2_confirmed:
                cur_per_team = set(status.get("per_team", {}))
                pending = set(getattr(self, "_pending_team_resolves", set()))
                pending -= cur_per_team  # reappeared → resolved, drop from pending
                # ⚠️ NOT the `departed` CLASS below: this set is orgs that LEFT
                # `per_team` (no archive and no census row), while a `departed`
                # org STAYS in `per_team` carrying that label. Opposite
                # populations, so the locals must not share a word.
                left_per_team = (set(prev_per_team or set()) - cur_per_team) | pending
                for org in sorted(left_per_team):
                    ok = True
                    for kind in (KIND_STALE, KIND_NEVER_BACKED_UP, KIND_METADATA_LOST):
                        if not self._alert_leg("resolve_incident", kind, org):
                            ok = False
                    if ok:
                        pending.discard(org)
                    else:
                        pending.add(org)
                self._pending_team_resolves = pending
            if status.get("driver_down"):
                self._alert_leg("open_incident", KIND_DRIVER_DOWN)
            elif r2_ok is not False:
                # Resolving requires HAVING READ the heartbeat: on an R2 read
                # failure the heartbeat is never read (`driver_ts=None`), so
                # `driver_down` is False out of ignorance, not out of evidence.
                # Resolving there would clear a real DRIVER_DOWN and re-file it on
                # recovery (final-cycle review P2).
                self._alert_leg("resolve_incident", KIND_DRIVER_DOWN)
            graph_confirmed = (
                r2_confirmed if graph_r2_ok is None else bool(graph_r2_ok))
            for key, state in status.get("per_graph", {}).items():
                if state == "never":
                    self._alert_leg("open_incident", KIND_NEVER_BACKED_UP, key)
                elif state == "stale":
                    # #9937 per-graph twin: an UNMEASURED ``stale`` (a degraded
                    # cache miss) is not an age claim — opening STALE off it
                    # files a fresh issue per graph per R2 blip. Gate on the
                    # same measurement test as the per-org arm, and carry the
                    # measured payload on the filing.
                    newest = (newest_ts_by_graph or {}).get(key)
                    if graph_confirmed or newest is not None:
                        self._alert_leg(
                            "open_incident", KIND_STALE, key,
                            detail=self._stale_evidence(
                                key, newest, now, None, graph_confirmed,
                                graph=True),
                        )
                elif state == "stamp_missing":
                    self._alert_leg("open_incident", KIND_METADATA_LOST, key)
                elif state == "backup_set_missing":
                    self._alert_leg("open_incident", KIND_BACKUP_SET_MISSING, key)
                else:
                    self._alert_leg("resolve_incident", KIND_STALE, key)
                    self._alert_leg("resolve_incident", KIND_NEVER_BACKED_UP, key)
                    self._alert_leg("resolve_incident", KIND_METADATA_LOST, key)
                    self._alert_leg("resolve_incident", KIND_BACKUP_SET_MISSING, key)
            if r2_confirmed:
                # The BACKUP_SET_MISSING OPEN is an ABSENCE claim ("this org's
                # state exists and NO archive does"), so it needs a confirmed
                # archive read for the same reason the resolves do: on a
                # degraded poll `compute_status` substitutes the CENSUS for the
                # archive surface, so an org whose archives are intact but
                # which is absent from the live census would be paged as a
                # data-loss condition. Opening is normally the conservative
                # direction; this one is not, because the state it asserts was
                # never measured.
                #
                # #9938: this list is the kind's WHOLE census, and its two arms
                # are disjoint because arm (ii) requires `org in r2_orgs` and
                # arm (i) requires `org not in r2_orgs` — NOT because arm (i) is
                # missing from `per_team`: a state-only org that is still in the
                # census carries the class `never` there (the double-file #14769).
                # (i) is state present, NO R2 prefix at all; (ii) is state
                # present, prefix present, NO default manifest (`compute_status`'s
                # `backup_set_missing` class, always a `per_team` key). Arm (ii)
                # exists so the org's class and its incident are the SAME
                # condition: before it, such an org read `stale` (a false age
                # claim) and no BACKUP_SET_MISSING was filed for it.
                for org in status.get("backup_set_missing", []):
                    # Arm (ii) carries its own diagnosis (the absence is a
                    # missing manifest under a LIVE prefix, whose likeliest
                    # cause is an in-flight dump); arm (i) keeps the plain
                    # artifact it has always filed. `_title` renders neither
                    # an `age` nor an `age_minutes` key from this payload, so
                    # the title shape is unchanged.
                    detail = (
                        self._backup_set_missing_evidence(org)
                        if status["per_team"].get(org) == "backup_set_missing"
                        else None)
                    self._alert_leg("open_incident", KIND_BACKUP_SET_MISSING,
                                    org, detail=detail)
                # BACKUP_SET_MISSING resolves when the org's archives reappear
                # OR the org leaves the set. Gated on a confirmed archive read,
                # like every other resolve here.
                cur_bsm = set(status.get("backup_set_missing", []))
                # POSITIVE reconciliation — the pre-#3658 per_team scan,
                # restored (its removal was a regression): after a watcher
                # RESTART `_last_backup_set_missing` is empty, so the
                # cross-poll diff below alone can never close a
                # BACKUP_SET_MISSING whose archives recovered before the first
                # poll — the incident would stay open and its dedup state
                # could absorb the next genuine recurrence.
                # ...and a state-only org that LEFT the set (tracked across
                # polls — once its state is gone it drops out of `cur_bsm`, and
                # if it has also left the census it is in NO `per_team` key at
                # all, where the scan above cannot see it).
                #
                # #3146 (review P1): a state-only org is in NO other set, so
                # its cross-poll resolve gets a single attempt; a resolve left
                # ON RECORD (`SKIPPED_WINDOW`: the recovery window is not yet
                # satisfied) would retire the subject here and never revisit
                # it, leaving the incident open forever. So a failed resolve is
                # kept pending and the next poll's diff re-includes it.
                #
                # The two universes are UNIONED deliberately. An org can be in
                # BOTH (it is in the census AND carried state, so it appears in
                # `per_team` and was in `_last_backup_set_missing`), and the
                # store counts ONE healthy observation per resolve call — two
                # calls in one poll would credit two consecutive observations
                # and close on the FIRST healthy poll, defeating exactly the
                # hysteresis this window provides. One attempt per subject per
                # poll, and `_last_backup_set_missing` is carried as
                # `cur | pending` so a failure is retried next poll — the same
                # convention `_last_graph_keys` and `_pending_team_resolves`
                # use.
                # #3146 (review P2): the `not_eligible` branch above ALREADY
                # resolves this kind for an org downgraded out of the eligible
                # set, and such an org is a `per_team` key that is deliberately
                # ABSENT from `cur_bsm` (`compute_status`: an ineligible org
                # owes no archive), so it would otherwise appear in BOTH
                # universes below. Exclude it: the store counts one healthy
                # observation per resolve CALL, so the second call would close
                # on the FIRST healthy poll — the same self-defeat the union
                # fixes one subject over. The `not_eligible` branch owns the
                # subject for such an org: it is the ONLY closer on a DEGRADED
                # poll (this whole block is gated on `r2_confirmed`), and
                # eligibility is a control-plane fact, not an R2 measurement.
                not_eligible_orgs = {
                    org for org, state in status["per_team"].items()
                    if state == "not_eligible"
                }
                # #15104: same reason, one class over — the ``departed`` arm
                # above owns this subject's BACKUP_SET_MISSING, and it is the
                # only closer that runs on a DEGRADED poll (this block is gated
                # on `r2_confirmed`). Leaving it in the union would spend a
                # SECOND healthy observation on one subject in one poll, which is
                # how a recovery window of 2 closes on the first healthy reading.
                # ⚠️ DEFENSIVE, and honest about its evidence: the unit tests pin
                # `ALERT_RECOVERY_STREAK=1` (the autouse `_pre_3146_window`
                # fixture), where a double observation is a no-op, so NO test in
                # this module can observe the difference. It is kept because the
                # production default is 2, where it is exactly the self-defeat
                # `not_eligible` is excluded for.
                departed_orgs = {
                    org for org, state in status["per_team"].items()
                    if state == "departed"
                }
                to_resolve = (
                    (set(status["per_team"]) - cur_bsm)
                    | (self._last_backup_set_missing - cur_bsm)
                ) - not_eligible_orgs - departed_orgs
                pending_bsm: set[str] = set()
                for org in sorted(to_resolve):
                    if not self._alert_leg("resolve_incident", KIND_BACKUP_SET_MISSING, org):
                        pending_bsm.add(org)
                self._last_backup_set_missing = cur_bsm | pending_bsm
            # ── the two R2 tiers (#3147), filed from their OWN evidence (#8422) ──
            # Each kind maps to exactly one recovery condition and one evidence
            # tier, so each leg is driven by the probe that covers ITS condition:
            #
            #   R2_DOWN       (reachability, watcher-owned) — recovery = the
            #                 substrate ANSWERS a probe. `r2_reachable` is that
            #                 observation: a completed read proves it, and on a
            #                 FAILED read the bucket-level HEAD does. So this leg
            #                 clears on a positive HEAD even while the listing
            #                 still fails — that remaining failure is the OTHER
            #                 tier's, and leaving R2_DOWN open beside it would
            #                 strand a kind whose condition is satisfied.
            #   R2_UNLISTABLE (listing/measurement, DRIVER-owned) — the watcher
            #                 may FILE it (filing has never been owner-gated) on
            #                 the positive evidence that R2 answered while this
            #                 surface's pool read failed, but it must never CLEAR
            #                 it: the recovery evidence is the driver's whole-pool
            #                 measurement, which is the one thing the watcher does
            #                 not make. The store refuses the resolve on authority
            #                 (ADR-011); we do not even attempt it.
            #
            # Before #8422 the watcher had only the failing read, so it filed the
            # reachability tier for a listing/permission fault — a mislabelled
            # incident whose recovery evidence did not match the fault.
            if r2_ok is not False or r2_reachable is True:
                self._alert_leg("resolve_incident", KIND_R2_DOWN)
            else:
                self._alert_leg("open_incident", KIND_R2_DOWN)
            if r2_ok is False and r2_reachable is True:
                self._alert_leg("open_incident", KIND_R2_UNLISTABLE)
        except CoordinationUnavailable:
            raise
        except Exception:
            logger.exception(
                "alert store legs failed — heartbeat unaffected (a broken "
                "alerter must never fabricate WATCHER_DOWN)"
            )

    def _check_memory(self) -> None:
        """Compare current process RSS against the first valid Linux sample."""
        try:
            # VmHWM and ru_maxrss stay high even after a transient burst is freed.
            lines = _PROCESS_STATUS.read_text(encoding="utf-8", errors="replace").splitlines()
            parts = next(line.split() for line in lines if line.startswith("VmRSS:"))
            if not (
                len(parts) == 3
                and parts[0] == "VmRSS:"
                and parts[1].isascii()
                and parts[1].isdigit()
                and parts[2] == "kB"
            ):
                return
            rss = int(parts[1])
        except (OSError, StopIteration, ValueError):
            logger.debug("Current process RSS unavailable", exc_info=True)
            return
        if self._rss_baseline is None:
            self._rss_baseline = rss
        elif rss - self._rss_baseline > 50_000:  # KiB
            logger.error(
                "watcher RSS growth %.1f MiB above baseline — current process RSS %.1f MiB",
                (rss - self._rss_baseline) / 1024.0,
                rss / 1024.0,
            )


class WatcherThread:
    """Daemon thread + watchdog: restarts the poll loop if it exits, so a
    crashed poll loop can never silently kill the driver-disabled leg."""

    def __init__(self, watcher: BackupWatcher, interval_seconds: int = 600,
                 poll_gate: Callable[[], bool] | None = None) -> None:
        self._watcher = watcher
        self._interval = interval_seconds
        # #17954: optional cross-machine poll gate. When supplied the thread
        # polls only if the gate returns True (the caller holds the shared
        # daemon lease), so two Fly machines do not file duplicate incidents.
        self._poll_gate = poll_gate
        self._poll_after: Callable[[bool], None] | None = None
        self._polling = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None

    def set_poll_gate(self, poll_gate: Callable[[], bool] | None) -> None:
        """Install/clear the cross-machine poll gate (see `__init__`)."""
        self._poll_gate = poll_gate

    def set_poll_after(self, poll_after: Callable[[bool], None] | None) -> None:
        """Install the post-poll hook (stops the lease renewal heartbeat)."""
        self._poll_after = poll_after

    def is_polling(self) -> bool:
        """True while a poll is in flight (the lease must not be released)."""
        return self._polling

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="backup-watcher", daemon=True)
        self._watchdog = threading.Thread(target=self._watch, name="backup-watcher-watchdog", daemon=True)
        self._thread.start()
        self._watchdog.start()

    def _loop(self) -> None:
        # Initial 60 s delay so the app boots before the first evaluation.
        self._stop.wait(60)
        while not self._stop.is_set():
            if self._poll_gate is None or self._poll_gate():
                polled = False
                self._polling = True
                try:
                    self._watcher.poll()
                    polled = True
                except CoordinationUnavailable:
                    logger.warning("backup watcher poll lost its lease")
                finally:
                    self._polling = False
                    if self._poll_after is not None:
                        with contextlib.suppress(Exception):
                            self._poll_after(polled)
            self._stop.wait(self._interval)

    def _watch(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(30)
            if self._thread and not self._thread.is_alive() and not self._stop.is_set():
                logger.warning("watcher thread exited — restarting")
                self._thread = threading.Thread(target=self._loop, name="backup-watcher", daemon=True)
                self._thread.start()

    def stop(self) -> None:
        self._stop.set()
