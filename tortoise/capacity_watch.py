"""Out-of-band hosted capacity scaling tripwire (#17427).

WHY THIS EXISTS
---------------
Hosted Tortoise is sized for one heavy power user. The owner decision
`2026-12-infra-d1-postgres-memory-vendor` (2026-12-25, Supabase Medium) and the
goal *scale hosted capacity just-in-time 1→10→100 power users* need an
AUTOMATIC signal when the deployment crosses into Yellow (start Phase 2:
7 active orgs / 6.0 DEU) or Red (act now: 8-9 active orgs / 8.0 DEU) with 2-3
weeks of runway. Nothing in the process being monitored can see that: a
saturated Fly machine or a huge FalkorDB RSS is exactly the state that makes an
in-process monitor stop reporting, so this runs as a scheduled GitHub Actions
workflow (`.github/workflows/capacity-watch.yml`) — the same out-of-band family
as `provider-balance-watch.yml` and `availability-watchdog.yml`.

CALIBRATED DEU (NOT the obsolete 1,000 writes/7d estimate)
----------------------------------------------------------
Live calibration (2026-12-25): one heavy user = 125k-165k journal events/7d and
11 GB total DB; FalkorDB RSS = 590 MB (2.15x fragmentation over 275 MB
logical). The initial estimate of `1,000 writes/7d = 1 DEU` was 140x too low, so:

    DEU(org) = max(journal_events_7d / 125_000, stored_bytes / 10 GiB)
    DEU(total) = sum over ALL touched orgs (material or trivial)

The per-org inputs come from the `public.capacity_census()` Postgres RPC
(created by migration `20261226000000_capacity_census_rpc.sql`, recalibrated
additively by `20261231235900_capacity_census_material_active.sql`), which reads
small control tables / catalog statistics and PRIMARY-KEY probes only — never
a sequential scan on `public.journal_event`. This module RECOMPUTES DEU and
materiality from the raw `journal_events_7d` and `stored_bytes` fields with the
constants above, so the threshold arithmetic is owned in one place and a stale
precomputed field cannot decide the verdict.

THRESHOLDS (two independent channels)
-------------------------------------
GROWTH (capacity-planning runway, checked on material active orgs and load):
* YELLOW: material_active_orgs_7d >= 7 OR deu_total >= 6.0
* RED:    material_active_orgs_7d >= 8 OR deu_total >= 8.0
LIVE (urgent host saturation, checked on the machine's current utilisation):
* YELLOW: resource_pct > 60
* RED:    resource_pct > 70 OR falkordb_rss > 750 MB
* GREEN:  baseline 1 heavy org (~1.1 DEU, 590 MB FalkorDB RSS) — zero alerts

A materially active org has at least `MATERIAL_MIN_EVENTS_7D` (= 100) journal
events in the 7-day window. The raw control-table touch count
(`active_orgs_7d` / `touched_orgs_7d`) still rides in every payload so trivial
provisioning/smoke touches stay visible, but it no longer drives the growth
threshold. Lifetime `stored_bytes` is NOT part of the activity test (the
metering ledger is cumulative and never decays); storage load is already
represented in `deu_total`.

`resource_pct` is the highest known resource utilisation: Fly CPU load per
effective CPU (from `/health`'s cached `capacity` block), cgroup CPU throttle
share, PSI cpu_some_avg10, and FalkorDB `used_memory / maxmemory` when the
instance carries a bounded maxmemory. They are ratios of the machine's own
capacity, not bytes, so they share the 60 % / 70 % line. Postgres cache hit
ratio rides along in the payload/digest — it is a health signal (lower = more
disk reads), not a 0-100 % "full" gauge.

WHY TWO CHANNELS (#17956)
-------------------------
Growth planning runs on a weeks-long horizon; live saturation is an immediate
machine emergency. Collapsing both into one deduplicated issue buried a real
`fly_cpu_load_pct=210.2%` RED as "Recurrence #4" on a growth thread. Each
channel now has its own stable issue key, its own Telegram message (the live
message is delivered FIRST when both fire), and its own GREEN resolve, so a
GREEN growth run never closes an open live-saturation issue (and vice versa).

CADENCE / ACCEPTED RESIDUAL
---------------------------
The workflow runs once daily (09:17 UTC). A live saturation spike between runs
can be detected up to ~24h late; `availability-watchdog.yml` only probes
liveness/readiness/auth (no CPU%/RSS probe), so sub-daily live saturation
detection remains an explicit out-of-scope residual of this workflow. The live
channel guarantees an OBSERVED spike is delivered and tracked distinctly, never
buried as a growth-issue recurrence.

WHAT IT DELIVERS
----------------
* Telegram page via the existing `tortoise.telegram_push.send_message`
  (`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` — the repo's canonical names),
  one message per active channel.
* TWO deduplicated GitHub tracking issues via `.github/scripts/auto-file-issue.sh`
  (`file` on non-GREEN, `resolve` on GREEN):
  - growth: `ops(capacity): hosted capacity tripwire fired`
  - live:   `ops(capacity): hosted live resource saturation tripwire fired`
  The repo's tracking-issue convention keeps recurrences on the SAME issue
  within each channel.

Public stdout carries metadata only (level, counts, ratios, MB) — never org
ids, never a credential, never the database URI. This repository is public and
its Actions log is a publication. `--dry-run` (or `CAPACITY_WATCH_DRY_RUN=1`)
collects and evaluates but sends nothing and files nothing.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

from tortoise.env_truthy import env_flag

#: Calibrated against the 2026-12-25 live production reading.
EVENTS_PER_DEU = 125_000
STORAGE_BYTES_PER_DEU = 10 * 1024 ** 3  # 10 GiB
MB = 1000 * 1000  # decimal megabyte, matches the >750 MB tripwire wording

#: #17956 — an org needs at least this many 7d journal events to count as
#: materially active. Mirror of the SQL calibration constant in migration
#: 20261231235900_capacity_census_material_active.sql; a mismatch between the
#: SQL `material` flag and this recomputation fails loud.
MATERIAL_MIN_EVENTS_7D = 100

YELLOW_ACTIVE_ORGS = 7
RED_ACTIVE_ORGS = 8
YELLOW_DEU = 6.0
RED_DEU = 8.0
YELLOW_RESOURCE_PCT = 60.0
RED_RESOURCE_PCT = 70.0
FALKORDB_RSS_WARN_BYTES = 750 * MB

#: Stable dedupe keys for `.github/scripts/auto-file-issue.sh` (issue title
#: AND the search key). Never embed a run id or a timestamp here. The growth
#: title is unchanged from #17427 so an open #17527 resolves on the first GREEN;
#: live saturation gets its own key so it can never be buried in growth traffic.
TRIPWIRE_ISSUE_TITLE = "ops(capacity): hosted capacity tripwire fired"
LIVE_SATURATION_ISSUE_TITLE = (
    "ops(capacity): hosted live resource saturation tripwire fired")
CHANNEL_ISSUE_TITLES = {
    "growth": TRIPWIRE_ISSUE_TITLE,
    "live": LIVE_SATURATION_ISSUE_TITLE,
}
#: Live first: when both channels fire, the urgent saturation alert is delivered
#: (and filed) before the slow growth-planning alert.
CHANNEL_ORDER = ("live", "growth")
TRIPWIRE_ISSUE_LABEL = "area:hosted-ops"

DEFAULT_HEALTH_URL = "https://api.premiselabs.co/health"
DEFAULT_SUPABASE_API = "https://api.supabase.com"
#: Same project ref `check-migration-append-only` defaults to.
DEFAULT_SUPABASE_PROJECT_REF = "ybetwichurajbfswfeqa"
CENSUS_QUERY = "SELECT public.capacity_census() AS census"

DRY_RUN_ENV = "CAPACITY_WATCH_DRY_RUN"
OUT_DIR_ENV = "CAPACITY_WATCH_OUT_DIR"
HEALTH_URL_ENV = "CAPACITY_HEALTH_URL"
PROJECT_REF_ENV = "CAPACITY_SUPABASE_PROJECT_REF"
SUPABASE_API_ENV = "CAPACITY_SUPABASE_API_URL"


class CapacityWatchError(RuntimeError):
    """A collection or configuration failure with a named reason."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}{': ' + detail if detail else ''}")


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


# ── Calibrated DEU ──────────────────────────────────────────────────────────

def org_deu(journal_events_7d: int, stored_bytes: int) -> dict[str, float]:
    """DEU(org) = max(journal_events_7d / 125_000, stored_bytes / 10 GiB)."""
    events_deu = round(max(0, journal_events_7d) / EVENTS_PER_DEU, 6)
    storage_deu = round(max(0, stored_bytes) / STORAGE_BYTES_PER_DEU, 6)
    return {
        "events_deu": events_deu,
        "storage_deu": storage_deu,
        "deu": max(events_deu, storage_deu),
    }


# ── Evaluation ──────────────────────────────────────────────────────────────

def _per_org(census: dict) -> list[dict]:
    if not isinstance(census, dict):
        raise CapacityWatchError("CENSUS_MALFORMED",
                                 "census reading is not an object")
    raw = census.get("orgs")
    if not isinstance(raw, list):
        raise CapacityWatchError(
            "CENSUS_MISSING_ORGS",
            "capacity_census() payload has no orgs list")
    orgs: list[dict] = []
    for row in raw:
        if not isinstance(row, dict):
            raise CapacityWatchError(
                "CENSUS_MALFORMED", "a census org row is not an object")
        events_n = _num(row.get("journal_events_7d"))
        stored_n = _num(row.get("stored_bytes"))
        if events_n is None or stored_n is None:
            raise CapacityWatchError(
                "CENSUS_ORG_FIELDS_MISSING",
                "a census org row lacks journal_events_7d or stored_bytes")
        events = int(events_n)
        stored = int(stored_n)
        parts = org_deu(events, stored)
        material = events >= MATERIAL_MIN_EVENTS_7D
        # The SQL payload carries its own `material` flag once the #17956
        # migration is applied. Fail loud on drift between the two owners of
        # the activity floor instead of silently trusting a stale field.
        if row.get("material") is not None:
            declared = row.get("material")
            if not isinstance(declared, bool):
                raise CapacityWatchError(
                    "CENSUS_MATERIAL_FLAG_MALFORMED",
                    "a census org row's material flag is not a boolean")
            if declared != material:
                raise CapacityWatchError(
                    "CENSUS_MATERIAL_MISMATCH",
                    "a census org row's material flag disagrees with the "
                    f"{MATERIAL_MIN_EVENTS_7D} events/7d activity floor")
        orgs.append({
            "journal_events_7d": events,
            "stored_bytes": stored,
            **parts,
            "material": material,
        })
    return orgs


def evaluate(census: dict, health: dict, falkordb: dict) -> dict:
    """Evaluate the tripwire verdict from a census + /health + FalkorDB reading.

    Returns a JSON-serialisable dict; `orgs` carries measurements WITHOUT
    org identifiers (the public issue/telegram payload must not publish tenant
    ids), and the verdict is deterministic from the readings.
    """
    if not isinstance(falkordb, dict) or _num(
            falkordb.get("used_memory_bytes")) is None or _num(
            falkordb.get("used_memory_rss_bytes")) is None:
        raise CapacityWatchError(
            "FALKORDB_MEMORY_UNREADABLE",
            "used_memory and used_memory_rss are required for the RSS tripwire")
    if not isinstance(health, dict):
        raise CapacityWatchError("HEALTH_MALFORMED",
                                 "/health reading is not an object")
    orgs = _per_org(census)
    calibration = census.get("calibration")
    if calibration is not None:
        if not isinstance(calibration, dict):
            raise CapacityWatchError(
                "CENSUS_MALFORMED", "census calibration is not an object")
        declared_floor = calibration.get("material_min_events_7d")
        if declared_floor is not None:
            floor_n = _num(declared_floor)
            if floor_n is None:
                raise CapacityWatchError(
                    "CENSUS_MALFORMED",
                    "calibration.material_min_events_7d is not a finite number")
            if int(floor_n) != MATERIAL_MIN_EVENTS_7D:
                raise CapacityWatchError(
                    "CENSUS_MATERIAL_MISMATCH",
                    f"capacity_census() declared material_min_events_7d="
                    f"{int(floor_n)} but this tripwire uses "
                    f"{MATERIAL_MIN_EVENTS_7D}")
    raw_touched = census.get("touched_orgs_7d")
    if raw_touched is None:
        raw_touched = census.get("active_orgs_7d")
    if raw_touched is None:
        touched_orgs = len(orgs)
    else:
        touched_n = _num(raw_touched)
        if touched_n is None:
            raise CapacityWatchError(
                "CENSUS_MALFORMED",
                "active_orgs_7d/touched_orgs_7d is not a finite number")
        touched_orgs = int(touched_n)
    # Raw per-org fields decide materiality (same principle as DEU): an old
    # RPC payload without the #17956 fields still evaluates correctly.
    material_active_orgs = sum(1 for o in orgs if o["material"])
    declared_material = census.get("material_active_orgs_7d")
    if declared_material is not None:
        declared_n = _num(declared_material)
        if declared_n is None:
            raise CapacityWatchError(
                "CENSUS_MALFORMED",
                "material_active_orgs_7d is not a finite number")
        if int(declared_n) != material_active_orgs:
            raise CapacityWatchError(
                "CENSUS_MATERIAL_MISMATCH",
                f"capacity_census() reported material_active_orgs_7d="
                f"{int(declared_n)} but per-org rows imply "
                f"{material_active_orgs}")
    deu_total = round(sum(o["deu"] for o in orgs), 6)
    events_total = sum(o["journal_events_7d"] for o in orgs)
    stored_total = sum(o["stored_bytes"] for o in orgs)

    capacity = health.get("capacity")
    if not isinstance(capacity, dict):
        raise CapacityWatchError(
            "HEALTH_CAPACITY_UNREADABLE", "/health carries no capacity block")
    if capacity.get("error") is not None:
        raise CapacityWatchError(
            "HEALTH_CAPACITY_UNREADABLE",
            f"capacity block is degraded: {capacity.get('error')}")
    def _block(key: str) -> dict:
        value = capacity.get(key)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise CapacityWatchError(
                "HEALTH_CAPACITY_UNREADABLE",
                f"capacity.{key} is not an object")
        return value

    load = _block("load")
    throttle = _block("throttle")
    pressure = _block("pressure")

    per_cpu = _num(load.get("per_cpu"))
    if per_cpu is None:
        raise CapacityWatchError(
            "HEALTH_CAPACITY_UNREADABLE",
            "capacity.load.per_cpu is unreadable — refusing a silent GREEN")
    fly_cpu_load_pct = round(per_cpu * 100.0, 3)
    share_raw = throttle.get("window_share")
    share = _num(share_raw)
    if share_raw is not None and share is None:
        raise CapacityWatchError(
            "HEALTH_CAPACITY_UNREADABLE",
            "capacity.throttle.window_share is unreadable")
    fly_cpu_throttle_pct = round(share * 100.0, 3) if share is not None else None
    psi_raw = pressure.get("cpu_some_avg10")
    psi_some = _num(psi_raw)
    if psi_raw is not None and psi_some is None:
        raise CapacityWatchError(
            "HEALTH_CAPACITY_UNREADABLE",
            "capacity.pressure.cpu_some_avg10 is unreadable")

    used = _num(falkordb.get("used_memory_bytes"))
    rss = _num(falkordb.get("used_memory_rss_bytes"))
    maxmemory = _num(falkordb.get("maxmemory_bytes"))
    falkordb_memory_pct = (
        round(used / maxmemory * 100.0, 3)
        if used is not None and maxmemory is not None and maxmemory > 0
        else None)

    resource_candidates = [
        pct for pct in (fly_cpu_load_pct, fly_cpu_throttle_pct, psi_some,
                        falkordb_memory_pct) if pct is not None]
    resource_pct = round(max(resource_candidates), 3) if resource_candidates else None

    used_mb = round(used / MB, 1) if used is not None else None
    rss_mb = round(rss / MB, 1) if rss is not None else None
    maxmemory_mb = round(maxmemory / MB, 1) if maxmemory is not None else None
    cache_hit = _num(census.get("postgres_cache_hit_ratio"))

    growth_red: list[str] = []
    growth_yellow: list[str] = []
    live_red: list[str] = []
    live_yellow: list[str] = []
    if material_active_orgs >= RED_ACTIVE_ORGS:
        growth_red.append(
            f"material_active_orgs_7d={material_active_orgs} >= {RED_ACTIVE_ORGS}")
    if deu_total >= RED_DEU:
        growth_red.append(f"deu_total={deu_total} >= {RED_DEU}")
    if resource_pct is not None and resource_pct > RED_RESOURCE_PCT:
        live_red.append(f"resource_pct={resource_pct} > {RED_RESOURCE_PCT}")
    if rss is not None and rss > FALKORDB_RSS_WARN_BYTES:
        live_red.append(
            f"falkordb_rss_mb={rss_mb} > {FALKORDB_RSS_WARN_BYTES / MB}")
    if not growth_red:
        if material_active_orgs >= YELLOW_ACTIVE_ORGS:
            growth_yellow.append(
                f"material_active_orgs_7d={material_active_orgs} >= {YELLOW_ACTIVE_ORGS}")
        if deu_total >= YELLOW_DEU:
            growth_yellow.append(f"deu_total={deu_total} >= {YELLOW_DEU}")
    if (not live_red and resource_pct is not None
            and resource_pct > YELLOW_RESOURCE_PCT):
        live_yellow.append(
            f"resource_pct={resource_pct} > {YELLOW_RESOURCE_PCT}")

    def _channel(red: list[str], yellow: list[str]) -> dict:
        return {
            "level": "RED" if red else ("YELLOW" if yellow else "GREEN"),
            "reasons": red if red else yellow,
        }

    growth = _channel(growth_red, growth_yellow)
    live = _channel(live_red, live_yellow)
    levels = (growth["level"], live["level"])
    level = "RED" if "RED" in levels else (
        "YELLOW" if "YELLOW" in levels else "GREEN")
    reasons = growth["reasons"] + live["reasons"]

    return {
        "level": level,
        "reasons": reasons,
        "channels": {"growth": growth, "live": live},
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "census_captured_at": census.get("captured_at"),
        "active_orgs_7d": touched_orgs,
        "touched_orgs_7d": touched_orgs,
        "material_active_orgs_7d": material_active_orgs,
        "material_min_events_7d": MATERIAL_MIN_EVENTS_7D,
        "deu_total": deu_total,
        "journal_events_7d_total": events_total,
        "stored_bytes_total": stored_total,
        "orgs_count": len(orgs),
        "orgs": orgs,
        "resource_pct": resource_pct,
        "fly_cpu_load_pct": fly_cpu_load_pct,
        "fly_cpu_throttle_pct": fly_cpu_throttle_pct,
        "psi_cpu_some_avg10": psi_some,
        "falkordb_used_memory_mb": used_mb,
        "falkordb_rss_mb": rss_mb,
        "falkordb_maxmemory_mb": maxmemory_mb,
        "falkordb_memory_pct": falkordb_memory_pct,
        "postgres_cache_hit_ratio": cache_hit,
        "database_bytes": int(_num(census.get("database_bytes")) or 0),
        "journal_event_total_bytes": int(
            _num(census.get("journal_event_total_bytes")) or 0),
        "journal_event_live_rows": int(
            _num(census.get("journal_event_live_rows")) or 0),
        "thresholds": {
            "yellow_active_orgs": YELLOW_ACTIVE_ORGS,
            "red_active_orgs": RED_ACTIVE_ORGS,
            "yellow_deu": YELLOW_DEU,
            "red_deu": RED_DEU,
            "yellow_resource_pct": YELLOW_RESOURCE_PCT,
            "red_resource_pct": RED_RESOURCE_PCT,
            "falkordb_rss_warn_mb": FALKORDB_RSS_WARN_BYTES // MB,
            "events_per_deu": EVENTS_PER_DEU,
            "storage_bytes_per_deu": STORAGE_BYTES_PER_DEU,
            "material_min_events_7d": MATERIAL_MIN_EVENTS_7D,
        },
    }


# ── Public summaries and alert payloads ─────────────────────────────────────

def _channel_states(verdict: dict) -> dict[str, dict]:
    """Return both channel states; tolerate a legacy verdict without them."""
    channels = verdict.get("channels")
    if isinstance(channels, dict):
        out: dict[str, dict] = {}
        for name in ("growth", "live"):
            state = channels.get(name)
            if isinstance(state, dict):
                out[name] = {
                    "level": state.get("level", "GREEN"),
                    "reasons": list(state.get("reasons") or []),
                }
            else:
                out[name] = {"level": "GREEN", "reasons": []}
        return out
    return {
        "growth": {
            "level": verdict.get("level", "GREEN"),
            "reasons": list(verdict.get("reasons") or []),
        },
        "live": {"level": "GREEN", "reasons": []},
    }


def _mark(level: str) -> str:
    return {"RED": "🔴 RED", "YELLOW": "🟡 YELLOW",
            "GREEN": "🟢 GREEN"}.get(level, level)


def public_summary(verdict: dict) -> str:
    """Metadata-only single-line JSON for the public Actions log."""
    keys = (
        "level", "reasons", "channels", "active_orgs_7d",
        "touched_orgs_7d", "material_active_orgs_7d",
        "material_min_events_7d", "deu_total",
        "journal_events_7d_total", "resource_pct", "fly_cpu_load_pct",
        "falkordb_used_memory_mb", "falkordb_rss_mb",
        "postgres_cache_hit_ratio", "database_bytes",
        "journal_event_total_bytes", "captured_at",
    )
    return json.dumps({k: verdict.get(k) for k in keys}, sort_keys=True)


def compose_telegram(verdict: dict, channel: str | None = None) -> str:
    """Human-facing Telegram page (aggregate figures only, no tenant ids).

    `channel` selects one channel's level/reasons and its distinct heading +
    action; omitted renders the legacy combined view (both channel levels are
    always shown so a live RED is never hidden).
    """
    states = _channel_states(verdict)
    if channel is None:
        level = verdict["level"]
        reasons = list(verdict.get("reasons") or [])
        heading = f"Tortoise hosted capacity tripwire: {_mark(level)}"
    else:
        state = states.get(channel, {"level": "GREEN", "reasons": []})
        level = state["level"]
        reasons = state["reasons"]
        if channel == "live":
            heading = ("🚨 Tortoise hosted LIVE RESOURCE SATURATION: "
                       f"{_mark(level)}")
        else:
            heading = f"Tortoise hosted capacity growth runway: {_mark(level)}"
    material = verdict.get("material_active_orgs_7d", verdict.get("active_orgs_7d"))
    touched = verdict.get("touched_orgs_7d", verdict.get("active_orgs_7d"))
    lines = [
        heading,
        f"Captured: {verdict.get('captured_at')}",
        f"Channels: growth={states['growth']['level']}, "
        f"live={states['live']['level']}",
        f"Active orgs (7d): {material} materially active, {touched} touched "
        f"(Yellow >= {YELLOW_ACTIVE_ORGS}, Red >= {RED_ACTIVE_ORGS}; "
        f"material = >= {MATERIAL_MIN_EVENTS_7D} events/7d)",
        f"Calibrated DEU: {verdict['deu_total']} "
        f"(Yellow >= {YELLOW_DEU}, Red >= {RED_DEU})",
        f"Journal events (7d): {verdict['journal_events_7d_total']}",
        f"Resource: {verdict['resource_pct']}% "
        f"(Yellow > {YELLOW_RESOURCE_PCT}%, Red > {RED_RESOURCE_PCT}%) "
        f"[Fly load {verdict['fly_cpu_load_pct']}%]",
        f"FalkorDB memory: logical {verdict['falkordb_used_memory_mb']} MB, "
        f"RSS {verdict['falkordb_rss_mb']} MB "
        f"(Red > {FALKORDB_RSS_WARN_BYTES // MB} MB)",
        f"Postgres cache hit ratio: {verdict['postgres_cache_hit_ratio']}",
    ]
    if reasons:
        lines.append("Reasons: " + "; ".join(reasons))
    if channel == "live":
        if level == "RED":
            lines.append(
                "Action: LIVE RESOURCE SATURATION — investigate the saturated "
                "host now; this urgent alarm is separate from capacity growth "
                "planning.")
        elif level == "YELLOW":
            lines.append(
                "Action: live resource headroom is thinning — review before "
                "it crosses Red.")
    elif channel == "growth":
        if level == "RED":
            lines.append(
                "Action: RED capacity growth threshold crossed — start "
                "Phase 2 capacity scaling now (Supabase Medium -> next tier / "
                "10->100 user runbook).")
        elif level == "YELLOW":
            lines.append(
                "Action: YELLOW capacity growth threshold crossed — schedule "
                "Phase 2 capacity scaling within the next 2-3 weeks.")
    elif level == "RED":
        if states["live"]["level"] == "RED":
            lines.append(
                "Action: LIVE RESOURCE SATURATION (RED) — investigate the "
                "saturated host now; capacity growth action is separate.")
        else:
            lines.append(
                "Action: RED threshold crossed — start Phase 2 capacity "
                "scaling now (Supabase Medium -> next tier / 10->100 user "
                "runbook).")
    elif level == "YELLOW":
        lines.append(
            "Action: YELLOW threshold crossed — schedule Phase 2 capacity "
            "scaling within the next 2-3 weeks.")
    return "\n".join(lines)


def compose_issue_body(verdict: dict, channel: str = "growth") -> str:
    """Markdown body for one channel's deduplicated GitHub tracking issue."""
    states = _channel_states(verdict)
    state = states.get(channel, {"level": "GREEN", "reasons": []})
    level = state["level"]
    reasons = state["reasons"]
    title = ("Hosted capacity growth runway tripwire" if channel == "growth"
             else "Hosted live resource saturation tripwire")
    material = verdict.get("material_active_orgs_7d", verdict.get("active_orgs_7d"))
    touched = verdict.get("touched_orgs_7d", verdict.get("active_orgs_7d"))
    if channel == "live":
        next_action = (
            "investigate the saturated host now (RED live resource alarm — "
            "separate from capacity growth planning)." if level == "RED"
            else "review live resource headroom before it crosses Red.")
    else:
        next_action = (
            "start Phase 2 capacity scaling now (RED)." if level == "RED"
            else "schedule Phase 2 capacity scaling within 2-3 weeks (YELLOW)."
            if level == "YELLOW" else "none — GREEN.")
    lines = [
        f"## {title}: {level}",
        "",
        f"- Captured: `{verdict.get('captured_at')}`",
        f"- Channel: `{channel}`",
        f"- Reasons: {('; '.join(reasons) or 'none')}",
        f"- Channel levels: growth={states['growth']['level']}; "
        f"live={states['live']['level']}",
        "",
        "| Reading | Value | Yellow | Red |",
        "|---|---|---|---|",
        f"| Materially active orgs (7d) | {material} | "
        f">= {YELLOW_ACTIVE_ORGS} | >= {RED_ACTIVE_ORGS} |",
        f"| Touched orgs (7d, raw) | {touched} | — | — |",
        f"| Calibrated DEU (total) | {verdict['deu_total']} | "
        f">= {YELLOW_DEU} | >= {RED_DEU} |",
        f"| Journal events (7d) | {verdict['journal_events_7d_total']} | — | — |",
        f"| Resource utilisation | {verdict['resource_pct']}% | "
        f"> {YELLOW_RESOURCE_PCT}% | > {RED_RESOURCE_PCT}% |",
        f"| Fly CPU load (per effective CPU) | {verdict['fly_cpu_load_pct']}% | "
        f"> {YELLOW_RESOURCE_PCT}% | > {RED_RESOURCE_PCT}% |",
        f"| FalkorDB logical memory | {verdict['falkordb_used_memory_mb']} MB | — | — |",
        f"| FalkorDB RSS | {verdict['falkordb_rss_mb']} MB | — | "
        f"> {FALKORDB_RSS_WARN_BYTES // MB} MB |",
        f"| Postgres cache hit ratio | {verdict['postgres_cache_hit_ratio']} | — | — |",
        f"| Postgres database bytes | {verdict['database_bytes']} | — | — |",
        f"| journal_event relation bytes | {verdict['journal_event_total_bytes']} | — | — |",
        "",
        "Calibration: `material_active = journal_events_7d >= "
        f"{MATERIAL_MIN_EVENTS_7D}`; `DEU(org) = max(journal_events_7d / 125000, "
        "stored_bytes / 10737418240)`; thresholds per `#17427` / decision "
        "`2026-12-infra-d1-postgres-memory-vendor`.",
        "",
        f"Next action: {next_action}",
    ]
    return "\n".join(lines) + "\n"


# ── Collection (network boundaries, injectable for tests) ───────────────────

def _http_post(url: str, headers: dict[str, str], body: dict,
               timeout: float = 20.0) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8")
    req = urlrequest.Request(url, data=data, method="POST")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        return exc.code, payload


def _http_get(url: str, timeout: float = 20.0) -> tuple[int, Any]:
    req = urlrequest.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, raw


def collect_census(*, http_post: Callable | None = None,
                   token: str | None = None,
                   project_ref: str | None = None,
                   api_base: str | None = None,
                   sample: bool = True) -> dict:
    """Fetch `public.capacity_census()` through the Supabase Management API.

    Uses the EXISTING `SUPABASE_ACCESS_TOKEN` secret (no new credential). A
    missing token or an unapplied RPC fails loudly with a named reason rather
    than returning an empty census that reads as "zero orgs, GREEN".

    `sample=True` first calls `public.capacity_census_sample()` to record each
    graph's current seq for the exact 7d seq-delta basis; a dry run passes
    `sample=False` so a drill writes nothing.
    """
    token = token if token is not None else (os.environ.get("SUPABASE_ACCESS_TOKEN") or "").strip()
    if not token:
        raise CapacityWatchError(
            "SUPABASE_ACCESS_TOKEN_UNSET",
            "the capacity census RPC needs SUPABASE_ACCESS_TOKEN")
    project_ref = (project_ref
                   or (os.environ.get(PROJECT_REF_ENV) or "").strip()
                   or DEFAULT_SUPABASE_PROJECT_REF)
    api_base = (api_base
                or (os.environ.get(SUPABASE_API_ENV) or "").strip()
                or DEFAULT_SUPABASE_API).rstrip("/")
    post = http_post or _http_post
    url = f"{api_base}/v1/projects/{project_ref}/database/query"
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}

    def _query(sql: str, label: str) -> list:
        try:
            status, payload = post(url, headers, {"query": sql})
        except CapacityWatchError:
            raise
        except Exception as exc:
            raise CapacityWatchError(
                "CENSUS_QUERY_FAILED",
                f"{label} transport error: {type(exc).__name__}") from exc
        if status not in (200, 201):
            detail = payload if isinstance(payload, str) else json.dumps(payload)[:300]
            low = detail.lower()
            if "capacity_census" in low and (
                    "does not exist" in low or "not find" in low
                    or "404" in low or "unknown" in low):
                raise CapacityWatchError(
                    "CENSUS_RPC_MISSING",
                    f"{label} is not applied on this database yet "
                    f"(HTTP {status}); migration 20261226000000_capacity_census_rpc.sql "
                    "is owner-gated via supabase-deploy.yml (#2240)")
            raise CapacityWatchError(
                "CENSUS_QUERY_FAILED", f"{label} HTTP {status}: {detail}")
        return payload if isinstance(payload, list) else []

    if sample:
        _query("SELECT public.capacity_census_sample() AS sampled",
               "public.capacity_census_sample()")
    payload = _query(CENSUS_QUERY, "public.capacity_census()")
    if not isinstance(payload, list) or not payload:
        shape = (f"type={type(payload).__name__}, "
                 f"len={len(payload) if isinstance(payload, list) else 'n/a'}")
        raise CapacityWatchError(
            "CENSUS_EMPTY_RESPONSE",
            f"management API returned no rows ({shape})")
    row = payload[0]
    if not isinstance(row, dict) or not isinstance(row.get("census"), dict):
        shape = (f"keys={sorted(row)}" if isinstance(row, dict)
                 else f"type={type(row).__name__}")
        raise CapacityWatchError(
            "CENSUS_MALFORMED",
            f"expected a census object in the first row ({shape})")
    return row["census"]


def collect_health(*, http_get: Callable | None = None,
                   url: str | None = None) -> dict:
    """Fetch the hosted `/health` payload (reads the cached `capacity` block)."""
    url = url or (os.environ.get(HEALTH_URL_ENV) or "").strip() or DEFAULT_HEALTH_URL
    get = http_get or _http_get
    try:
        status, payload = get(url)
    except CapacityWatchError:
        raise
    except Exception as exc:
        raise CapacityWatchError(
            "HEALTH_UNAVAILABLE",
            f"GET {url} transport error: {type(exc).__name__}") from exc
    if status != 200 or not isinstance(payload, dict):
        raise CapacityWatchError(
            "HEALTH_UNAVAILABLE", f"GET {url} returned HTTP {status}")
    if not isinstance(payload.get("capacity"), dict):
        raise CapacityWatchError(
            "HEALTH_MISSING_CAPACITY",
            "/health payload carries no capacity block")
    return payload


def collect_falkordb(*, client_factory: Callable[[str], Any] | None = None) -> dict:
    """Read FalkorDB `INFO memory` (logical used_memory + used_memory_rss).

    Uses the EXISTING `FALKORDB_CLOUD_URI` GitHub secret. FAILS LOUD when the
    URI is missing or the command fails: an unreadable RSS is "we do not know",
    never "0 bytes, GREEN".
    """
    uri = (os.environ.get("FALKORDB_CLOUD_URI")
           or os.environ.get("TORTOISE_DB_URI") or "").strip()
    if not uri:
        raise CapacityWatchError(
            "FALKORDB_URI_UNSET",
            "FALKORDB_CLOUD_URI is required to read FalkorDB INFO memory")
    if client_factory is None:
        try:
            import redis  # lazy: the evaluator itself is stdlib-only

            from tortoise.projection import _bounded_server_socket_kwargs
        except ModuleNotFoundError as exc:  # pragma: no cover - installed dep
            raise CapacityWatchError(
                "FALKORDB_CLIENT_MISSING",
                f"redis client not importable: {type(exc).__name__}") from exc
        socket_kwargs = _bounded_server_socket_kwargs()
        client = redis.Redis.from_url(uri, **socket_kwargs)
    else:
        client = client_factory(uri)
    try:
        info = client.info("memory")
    except Exception as exc:
        raise CapacityWatchError(
            "FALKORDB_INFO_FAILED",
            "INFO memory failed: " + type(exc).__name__) from exc
    if not isinstance(info, dict):
        raise CapacityWatchError("FALKORDB_INFO_MALFORMED",
                                 "INFO memory returned a non-dict payload")
    used = _num(info.get("used_memory"))
    rss = _num(info.get("used_memory_rss"))
    if used is None or rss is None:
        raise CapacityWatchError(
            "FALKORDB_MEMORY_UNREADABLE",
            "INFO memory did not carry used_memory and used_memory_rss")
    return {
        "used_memory_bytes": used,
        "used_memory_rss_bytes": rss,
        "maxmemory_bytes": _num(info.get("maxmemory")),
        "mem_fragmentation_ratio": _num(info.get("mem_fragmentation_ratio")),
    }


# ── Alert dispatch ──────────────────────────────────────────────────────────

def _send_telegram_live(text: str) -> None:
    from tortoise.telegram_push import send_message

    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        raise CapacityWatchError(
            "TELEGRAM_CHANNELS_UNSET",
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required to page")
    send_message(token, chat, text)


def _run_issue_substrate(action: str, *, title: str, body_file: str | None,
                         why: str | None = None) -> subprocess.CompletedProcess:
    script = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "auto-file-issue.sh"
    argv = ["bash", str(script), action, "--title", title]
    if action == "file":
        argv += ["--body-file", body_file or "", "--label", TRIPWIRE_ISSUE_LABEL]
    elif why:
        argv += ["--why", why]
    return subprocess.run(argv, capture_output=True, text=True)


def dispatch_alerts(
    verdict: dict,
    *,
    out_dir: Path,
    send_telegram: Callable[[str], None] | None = None,
    run_issue_substrate: Callable[..., Any] | None = None,
    dry_run: bool = False,
) -> dict:
    """Deliver Telegram + GitHub tracking-issue actions for a verdict.

    Each channel is handled independently: GREEN resolves that channel's open
    tracking issue (if the substrate succeeds) and sends NO page; YELLOW/RED
    writes that channel's issue body + telegram message into `out_dir`, calls
    the supplied telegram sender, and files through `auto-file-issue.sh`.
    `live` is dispatched before `growth` so an urgent saturation alarm is
    never buried. Mock both callables in tests.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    issue_runner = run_issue_substrate or _run_issue_substrate
    sender = send_telegram or _send_telegram_live
    states = _channel_states(verdict)
    result: dict[str, Any] = {
        "channels": {},
        "telegram": "skipped",
        "issue": "skipped",
    }

    for channel in CHANNEL_ORDER:
        state = states.get(channel, {"level": "GREEN", "reasons": []})
        level = state["level"]
        ch_res: dict[str, Any] = {"level": level, "telegram": "skipped",
                                  "issue": "skipped"}
        if level == "GREEN":
            if dry_run:
                ch_res["issue"] = "dry_run"
            else:
                material_n = verdict.get(
                    "material_active_orgs_7d", verdict.get("active_orgs_7d"))
                touched_n = verdict.get(
                    "touched_orgs_7d", verdict.get("active_orgs_7d"))
                try:
                    proc = issue_runner(
                        "resolve",
                        title=CHANNEL_ISSUE_TITLES[channel],
                        body_file=None,
                        why=(f"capacity {channel} GREEN at "
                             f"{verdict.get('captured_at')}: "
                             f"material_active_orgs={material_n}, "
                             f"touched_orgs={touched_n}, "
                             f"deu={verdict.get('deu_total')}"))
                    ch_res["issue"] = (
                        "resolved" if getattr(proc, "returncode", 0) == 0
                        else "resolve_failed")
                except Exception as exc:
                    ch_res["issue"] = f"resolve_error:{type(exc).__name__}"
        else:
            telegram_text = compose_telegram(verdict, channel=channel)
            issue_body = compose_issue_body(verdict, channel=channel)
            (out_dir / f"telegram-{channel}.txt").write_text(
                telegram_text + "\n", encoding="utf-8")
            body_path = out_dir / f"issue-body-{channel}.md"
            body_path.write_text(issue_body, encoding="utf-8")
            ch_res["telegram_payload_chars"] = len(telegram_text)
            ch_res["issue_body"] = str(body_path)
            if dry_run:
                ch_res["telegram"] = "dry_run"
                ch_res["issue"] = "dry_run"
            else:
                try:
                    sender(telegram_text)
                    ch_res["telegram"] = "sent"
                except CapacityWatchError as exc:
                    ch_res["telegram"] = f"failed:{exc.reason}"
                except Exception as exc:
                    ch_res["telegram"] = f"failed:{type(exc).__name__}"
                try:
                    proc = issue_runner(
                        "file", title=CHANNEL_ISSUE_TITLES[channel],
                        body_file=str(body_path), why=None)
                    ch_res["issue"] = (
                        "filed" if getattr(proc, "returncode", 0) == 0
                        else "file_failed")
                except Exception as exc:
                    ch_res["issue"] = f"file_error:{type(exc).__name__}"
        result["channels"][channel] = ch_res

    def _issue_failed(state_value: str) -> bool:
        return (state_value.endswith("_failed")
                or state_value.startswith("file_error:")
                or state_value.startswith("resolve_error:"))

    ch_results = result["channels"].values()
    failed_tg = next(
        (c["telegram"] for c in ch_results
         if str(c["telegram"]).startswith("failed")), None)
    if failed_tg is not None:
        result["telegram"] = failed_tg
    elif any(c["telegram"] == "sent" for c in ch_results):
        result["telegram"] = "sent"
    elif any(c["telegram"] == "dry_run" for c in ch_results):
        result["telegram"] = "dry_run"

    failed_issue = next(
        (c["issue"] for c in ch_results if _issue_failed(str(c["issue"]))),
        None)
    if failed_issue is not None:
        result["issue"] = failed_issue
    elif any(c["issue"] == "filed" for c in ch_results):
        result["issue"] = "filed"
    elif any(c["issue"] == "resolved" for c in ch_results):
        result["issue"] = "resolved"
    elif any(c["issue"] == "dry_run" for c in ch_results):
        result["issue"] = "dry_run"
    return result


def _dispatch_failures(result: dict) -> list[str]:
    """Names of alert channels that did NOT deliver (empty = all good)."""
    failures: list[str] = []
    channels = result.get("channels")
    if isinstance(channels, dict):
        for channel, state in channels.items():
            if not isinstance(state, dict):
                continue
            telegram = str(state.get("telegram") or "")
            if telegram.startswith("failed"):
                failures.append(f"{channel}.telegram:{telegram}")
            issue = str(state.get("issue") or "")
            if issue.endswith("_failed") or issue.startswith("file_error:") \
                    or issue.startswith("resolve_error:"):
                failures.append(f"{channel}.issue:{issue}")
        return failures
    telegram = str(result.get("telegram") or "")
    if telegram.startswith("failed"):
        failures.append(f"telegram:{telegram}")
    issue = str(result.get("issue") or "")
    if issue.endswith("_failed") or issue.startswith("file_error:") \
            or issue.startswith("resolve_error:"):
        failures.append(f"issue:{issue}")
    return failures


# ── CLI ─────────────────────────────────────────────────────────────────────

def run(args: argparse.Namespace) -> int:
    dry_run = bool(args.dry_run) or env_flag(DRY_RUN_ENV, default=False)
    out_dir = Path(args.out_dir
                   or (os.environ.get(OUT_DIR_ENV) or "").strip()
                   or ".")
    try:
        census = collect_census(sample=not dry_run)
        health = collect_health()
        falkordb = collect_falkordb()
        verdict = evaluate(census, health, falkordb)
    except CapacityWatchError as exc:
        print(json.dumps({"status": "error", "reason": exc.reason,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    except OSError as exc:
        print(json.dumps({"status": "error", "reason": "NETWORK_ERROR",
                          "detail": type(exc).__name__}, sort_keys=True))
        return 2
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        print(json.dumps({"status": "error", "reason": "EVALUATE_INPUT_INVALID",
                          "detail": type(exc).__name__, }, sort_keys=True))
        return 2
    print(public_summary(verdict))
    dispatch_failed = False
    if args.dispatch:
        result = dispatch_alerts(verdict, out_dir=out_dir, dry_run=dry_run)
        (out_dir / "verdict.json").write_text(
            json.dumps(verdict, sort_keys=True), encoding="utf-8")
        dispatch_failed = bool(_dispatch_failures(result))
        print(json.dumps({"status": "dispatch_failed" if dispatch_failed
                          else "dispatched",
                          "level": verdict["level"],
                          "dry_run": dry_run, "alerts": result,
                          "failures": _dispatch_failures(result)}, sort_keys=True))
    if dispatch_failed:
        return 2
    return 1 if verdict["level"] == "RED" else 0


def evaluate_file(args: argparse.Namespace) -> int:
    try:
        reading = json.loads(Path(args.input).read_text(encoding="utf-8"))
        verdict = evaluate(reading.get("census") or {},
                           reading.get("health") or {},
                           reading.get("falkordb") or {})
    except (OSError, ValueError, CapacityWatchError, AttributeError, KeyError,
            TypeError, OverflowError) as exc:
        print(json.dumps({"status": "error", "reason": "EVALUATE_INPUT_INVALID",
                          "detail": str(exc)[:300]}, sort_keys=True))
        return 2
    print(public_summary(verdict))
    if args.out:
        Path(args.out).write_text(json.dumps(verdict, sort_keys=True), encoding="utf-8")
    return 1 if verdict["level"] == "RED" else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hosted capacity scaling tripwire")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="collect live readings, evaluate and optionally dispatch")
    run_p.add_argument("--out-dir", default=None)
    run_p.add_argument("--dispatch", action="store_true")
    run_p.add_argument("--dry-run", action="store_true")
    run_p.set_defaults(func=run)

    eval_p = sub.add_parser("evaluate", help="evaluate a saved reading JSON file")
    eval_p.add_argument("--input", required=True)
    eval_p.add_argument("--out", default=None)
    eval_p.set_defaults(func=evaluate_file)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
