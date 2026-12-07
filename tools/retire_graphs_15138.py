#!/usr/bin/env python3
"""Retire `#15138`'s graphs — the order, ENFORCED, with a per-graph ledger.

`docs/ops/graph-retirement-plan-15138.md` (PR `#15175`) states the order and why
it is the safety property:

    freeze → dump → declare → re-home → tombstone → verify → purge

⚠️ **That document has not been executed, and this tool is how it gets executed
safely — it is not a record of an execution.** Read the plan first; this tool
refuses to move without the artifacts the plan makes each step's precondition.

## What it enforces (the reason it exists)

The invariant behind the whole plan, measured on this tenant:

> **Retiring storage without tombstoning the row does not retire the graph.**

`org_3326…_g_2b7e4c9d…` was hand-deleted, its control-plane row stayed
**active**, and the graph came back — 71 MB at the 2026-12-03 reading. A shell
loop of `curl`s cannot hold that fence, so this tool holds it:

1. **Every stage has a named precondition ARTIFACT**, not a timer. A tombstone
   requires a verified dump; a purge requires the tombstone verification *and* a
   dump copied out of the product's backup pool (step 5 deletes the pool's copy
   of every dump it purges — the plan's §4 Step 5).
   ⚠️ **The purge is STORE-WIDE, not per-graph**: the endpoint takes no graph
   and no org, so it erases every expired tombstone in every org and each one's
   dump. The gate therefore demands `--acknowledge-store-wide-purge` *and* a
   recorded copy-out for every tombstoned graph in the retirement order — and it
   refuses **inside the 7-day restore window**, because the product skips a
   tombstone younger than that, so a `200 OK` there erased nothing.
2. **The rehearsal is the order.** `acl-verify-20261027` (empty) must complete
   tombstone + verify before `live-v5` may be tombstoned. There is no flag to
   reorder it.
3. **`live-v4` is HELD, in code.** The owner ruling of 2026-11-07 (`#11469`)
   forbids its tombstone/purge until `#10175` step 5. `--reopen-11469 <url>` is
   required to proceed, and it demands the URL of the reopen — because the only
   legitimate route off that gate is a reopen with the evidence in front of the
   owner, never a quietly narrowed reading of the plan.
4. **Nothing is deleted for a row that is still active.** The tombstone
   verification predicate is the plan's §4 Step 4 predicate — `kind='custom'`,
   `status='deleted'`, `deleted_at` set, `purged_at` NULL — and the purge
   refuses without it.
5. **`--execute` is required for every mutating stage.** The default is a dry
   run that prints the exact request.

## What it deliberately does NOT do

* It does not measure the graphs. The counts and the classification are the
  plan's (`docs/evidence/15138-topology-census-20261204/`), and the canonical
  declaration's verification legs are `#15141`'s / the plan's §4 Step 2.
* It does not merge `live-v4`'s contents anywhere. ⛔ The brief and the plan both
  forbid it: merging a second graph's duplicate entities is a decision no tool
  can make correctly.
* It does not talk to Supabase directly. Control-plane verification is the
  plan's SQL / `graph_metadata` read, captured into the ledger as evidence by
  the operator (`record`), so the ledger holds what was OBSERVED, not what this
  tool inferred.

Usage — the rehearsal first::

    # what would run, and what is missing:
    uv run python tools/retire_graphs_15138.py plan

    # the empty graph, stage by stage (each prints the exact request):
    uv run python tools/retire_graphs_15138.py dump     --graph acl-verify
    uv run python tools/retire_graphs_15138.py freeze   --graph acl-verify --execute …
    uv run python tools/retire_graphs_15138.py record   --graph acl-verify \
        --stage dumped_verified --evidence 'manifest sha256 …, count(n)=0'

Ledger: `docs/evidence/15138-retirement/<graph>.json` — one file per graph, so
each graph's verification is recorded **per graph**, which is the acceptance
line of `#15138`.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — `from datetime
# import UTC` is a module-level 3.11+-only import that would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/retire_graphs_15138.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/retire_graphs_15138.py`"
    )

import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import UTC
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LEDGER_DIR = ROOT / "docs" / "evidence" / "15138-retirement"

#: The tenant. One graph per row, with the FATE the plan assigns.
TENANT = "3326a01ea34ae595d84de5d8f9"

GRAPHS: dict[str, dict[str, Any]] = {
    "canonical": {
        "namespace": f"org_{TENANT}",
        "graph_id": None,
        "row": "none",
        "fate": "CANONICAL — declared in step 2, never tombstoned",
        "retirable": False,
    },
    "team": {
        "namespace": f"team_{TENANT}",
        "graph_id": "g_0bcdb207ef7336c3",
        "row": "default → demoted to custom by step 2",
        "fate": "residue; tombstone only AFTER declare; purge retains the bare "
                "namespace as purged_residual (plan §5.4)",
        # ⛔ `team_{org}`'s namespace does not derive from a gid, so the purge's
        # ownership guard RETAINS it — plan §5.4 and this row's own `fate`
        # predict that outcome for THIS graph and no other. Without it the stage
        # that erased the bytes could never be recorded for the one graph the
        # plan expects to leave residue (the "unrecordable stage" class).
        "expect_residual": True,
        "retirable": True,
    },
    "live-v4": {
        "namespace": f"org_{TENANT}_g_2b7e4c9d1a6f8035",
        "graph_id": "g_2b7e4c9d1a6f8035",
        "row": "custom, active",
        "fate": "HELD by owner ruling 2026-11-07 (#11469) until #10175 step 5",
        # ⛔ Not a retirement candidate. Freeze / insurance copy / key re-home
        # may be PREPARED; its tombstone and purge do not run.
        "retirable": False,
        "hold": {
            "ruling": "owner ruling 2026-11-07 (#11469), verbatim at "
                      "docs/architecture/CURATION-11469.md:14-19",
            # STAGE names, not verb names — the gate compares against STAGES.
            "blocks": ("tombstoned", "tombstone_verified", "purged"),
            "gate": "#10175 step 5",
        },
    },
    "live-v5": {
        "namespace": f"org_{TENANT}_g_311d79c684de4d0e8953d189ed",
        "graph_id": "g_311d79c684de4d0e8953d189ed",
        "row": "custom, active",
        "fate": "tombstone after the acl-verify rehearsal",
        "retirable": True,
    },
    "acl-verify": {
        "namespace": f"org_{TENANT}_g_d99392a8c0334f37be7efd8219",
        "graph_id": "g_d99392a8c0334f37be7efd8219",
        "row": "custom, active",
        "fate": "THE REHEARSAL — tombstone first, prove the namespace does not "
                "return",
        "retirable": True,
    },
}

#: The plan's order. `dump` here is the INSURANCE copy (Step 0) by default; the
#: VERIFIED dump (the tombstone's precondition) is `dumped_verified`, recorded
#: after the freeze/re-home cut, because a copy of a moving graph cannot be
#: verified (plan §4 Step 0/1).
STAGES: tuple[str, ...] = (
    "dumped",            # Step 0 — insurance copy, BEFORE the freeze
    "frozen",            # Step 1 — recording=false + the stability verify
    "declared",          # Step 2 — the canonical pointer (once per ORG)
    "rehomed",           # Step 3 — every live key re-pointed or recorded
    "dumped_verified",   # the artifact the tombstone rests on
    "tombstoned",        # Step 4 — DELETE /v1/graphs/{id}
    "tombstone_verified",  # the plan's §4 Step 4 predicate, OBSERVED
    "purged",            # Step 5 — the only step that erases bytes
)

#: The retirement ORDER across graphs — lowest risk first, as the plan and the
#: brief both state. A graph may not be tombstoned until the graph BEFORE it has
#: a recorded ``tombstone_verified``: the empty graph proves the tombstone stops
#: the namespace returning, and each later graph inherits that proof rather than
#: re-earning it on data. ⛔ `live-v4` is deliberately absent (held, #11469).
RETIREMENT_ORDER: tuple[str, ...] = ("acl-verify", "live-v5", "team")

#: What each stage REQUIRES to have been recorded first, per graph.
PRECONDITIONS: dict[str, tuple[str, ...]] = {
    "dumped": (),
    "frozen": ("dumped",),
    "declared": ("frozen",),
    "rehomed": ("declared",),
    "dumped_verified": ("rehomed",),
    "tombstoned": ("dumped_verified",),
    "tombstone_verified": ("tombstoned",),
    "purged": ("tombstone_verified",),
}

#: The tombstone verification predicate (plan §4 Step 4). It is the OPERATOR'S
#: predicate and a strict SUPERSET of `backup_sweep._row_still_tombstoned`,
#: which re-checks id/org/status/purged_at but NOT `kind` (kind is held at
#: tombstone creation). Both halves are recorded, so a reader can see which one
#: a given graph actually satisfied.
TOMBSTONE_PREDICATE = {
    "kind": "custom",
    "status": "deleted",
    "deleted_at": "not-null",
    "purged_at": None,
}


def ledger_path(graph: str) -> Path:
    return LEDGER_DIR / f"{graph}.json"


def _display(path: Path) -> str:
    """Repo-relative when it is inside the repo, absolute otherwise (a test, or
    an operator override, may point the ledger anywhere)."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def read_ledger(graph: str) -> dict[str, Any]:
    p = ledger_path(graph)
    if not p.exists():
        return {"graph": graph, **{k: v for k, v in GRAPHS[graph].items()},
                "stages": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        # A corrupt ledger must not be read as "nothing was verified yet", and it
        # must not be read as "everything was": refuse and say why.
        raise SystemExit(f"{p} is not readable JSON ({exc}) — refusing to guess "
                         f"what was verified") from exc


def write_ledger(graph: str, data: dict[str, Any]) -> Path:
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    p = ledger_path(graph)
    p.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                 encoding="utf-8")
    return p


#: `_GRAPH_PURGE_GRACE_DAYS = RESTORE_WINDOW_DAYS = 7` in the product. Duplicated
#: here ON PURPOSE as a gate input, not a restatement of the product: the tool
#: refuses to record a purge inside the window because the product's own purge
#: SKIPS a tombstone inside it — so a 2xx means "nothing was erased", and
#: recording it would attest a step that did not happen.
PURGE_GRACE_DAYS = 7

#: The fields the purge predicate READS. Printed wherever the tool asks for the
#: row, because a refusal that names two of seven fields makes the operator
#: believe the observation was partial when it was the message.
_PURGED_ROW_SHAPE = {
    "id": "<the graph's id>",
    "org_id": "<the tenant>",
    "kind": "custom",
    "status": "deleted",
    "deleted_at": "<ISO-8601>",
    "purged_at": "<ISO-8601>",
    "purged_residual": False,
}


def _copy_out_path(done: dict[str, Any]) -> str | None:
    """The copy-out this graph records, from either stage that carries one."""
    return (done.get("tombstone_verified", {}).get("dumped_copy_path")
            or done.get("dumped_verified", {}).get("copied_out_to"))


def _copy_out_conflict(done: dict[str, Any]) -> str | None:
    """Two DIFFERENT copy-out paths on one graph — ambiguity, not evidence.

    The gate accepts either field, so both being set to different paths means
    one of them is stale, and which one is not a gate's guess to make. It is
    refutable in one step (re-assert one path), so refusing is cheap.
    """
    copies = {
        "tombstone_verified.dumped_copy_path":
            done.get("tombstone_verified", {}).get("dumped_copy_path"),
        "dumped_verified.copied_out_to":
            done.get("dumped_verified", {}).get("copied_out_to"),
    }
    if len({v for v in copies.values() if v}) <= 1:
        return None
    return ("two DIFFERENT copy-out paths are recorded — "
            f"{'; '.join(f'{k}={v!r}' for k, v in copies.items())} — so one of "
            "them is stale and the gate cannot tell which. Re-record the stage "
            "that is wrong (an evidence-only re-record will not silently keep "
            "the other), then run this again.")


def _parse_ts(value: Any) -> float | None:
    """ISO-8601 → epoch seconds, or None when it cannot be read."""
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime
    txt = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def gate(graph: str, stage: str, ledger: dict[str, Any], *,
         reopen_11469: str | None = None,
         acknowledge_store_wide: bool = False,
         recording: bool = False,
         row: dict[str, Any] | None = None,
         now: float | None = None) -> tuple[bool, str]:
    """The one gate function. Returns ``(allowed, reason)``.

    Pure: it reads a ledger and the static plan, and nothing else — so every
    refusal below is testable without a network or a database.
    """
    spec = GRAPHS[graph]
    if stage not in STAGES:
        return False, f"unknown stage {stage!r}; the order is {', '.join(STAGES)}"

    hold = spec.get("hold")
    held = bool(hold and stage in hold["blocks"])
    if held and not reopen_11469:
        return False, (
            f"{graph} is HELD at {stage}: {hold['ruling']} forbids it until "
            f"{hold['gate']}. The route off this gate is a REOPEN with the "
            f"evidence in front of the owner — pass --reopen-11469 <url> "
            f"naming it. ⛔ Retiring it here would reverse a recorded "
            f"decision without saying so.")

    # A named reopen releases the HOLD — never the ORDER: the preconditions
    # below still apply in full.
    retirable = spec["retirable"] or (held and bool(reopen_11469))
    if not retirable and stage in ("tombstoned", "tombstone_verified",
                                   "purged"):
        return False, (f"{graph} is not a retirement candidate: {spec['fate']}")

    done = ledger.get("stages", {})
    missing = [s for s in PRECONDITIONS[stage] if s not in done]
    if missing:
        return False, (
            f"{stage} requires {', '.join(missing)} for {graph} — nothing in the "
            f"ledger records it. The order is the safety property; run the "
            f"missing stage(s) first.")

    # ── the cross-graph order (the rehearsal IS the order) ─────────────
    if stage in ("tombstoned", "tombstone_verified") and graph in RETIREMENT_ORDER:
        idx = RETIREMENT_ORDER.index(graph)
        if idx > 0:
            previous = RETIREMENT_ORDER[idx - 1]
            prev_led = read_ledger(previous)
            if "tombstone_verified" not in prev_led.get("stages", {}):
                who = "the rehearsal" if previous == "acl-verify" else previous
                return False, (
                    f"{graph} may not be tombstoned yet: {who} ({previous}) has "
                    f"no recorded tombstone_verified. `#15138`'s acceptance is "
                    f"that the EMPTY graph proves the tombstone stops the "
                    f"namespace returning before anything holding data is "
                    f"touched, and the order is "
                    f"{' → '.join(RETIREMENT_ORDER)}.")

    # Plan §4 Step 5: the purge ALSO deletes the dumps of every graph it purges.
    # Without a copy outside the product's pool, step 5 erases the only verified
    # faithful copy — which would break #15138's own acceptance line ("nothing
    # deleted until its durable copy is established").
    # The gate accepts EITHER field, so both being set to DIFFERENT paths is
    # ambiguity rather than evidence: one of them is stale, and which one is not
    # something a gate may guess.
    # Unconditional: a mutually contradictory pair of copy-out paths is a
    # whole-ledger inconsistency, not a purge-only precondition — the record
    # that CREATES it must be the one that refuses.
    conflict = _copy_out_conflict(done)
    if conflict:
        return False, conflict

    if stage == "purged" and not _copy_out_path(done):
        return False, (
                "purge requires the verified dump to be COPIED OUT of the "
                "product's backup pool first (`backups/{ORG}/{GID}/…` is "
                "deleted by the purge itself, plan §4 Step 5). Record "
            "`copied_out_to` on dumped_verified, or `dumped_copy_path` on "
            "tombstone_verified.")

    if stage == "purged" and not recording:
        # ⛔ EXECUTION preconditions, not recording ones. "May I run the purge"
        # and "may I record that it purged" are different questions, and the
        # answer to the second is the observed row (`purged_at`), which only
        # exists after the first — requiring it here would make the stage
        # unreachable and push the operator into hand-editing the ledger.
        #
        # ⛔ The window and the tombstone are read from the ROW, not from the
        # presence of a stage name. `--row ''` can clear `tombstoned`'s
        # observation, and a gate that only checked `tombstone_verified` being
        # recorded then armed a store-wide purge with the window unmeasured —
        # the clear the tool's own refusal printed as the remedy.
        tomb_row = done.get("tombstoned", {}).get("row_observed")
        if not isinstance(tomb_row, dict):
            return False, (
                "the purge needs the TOMBSTONE row still recorded — its "
                "`deleted_at` is the only source of the restore window, and a "
                "purge inside that window erases nothing while deleting the "
                "dumps of the tombstones it skipped. Re-record `tombstoned` "
                "with the row as it reads now.")
        bad_tomb = _predicate_failures(tomb_row)
        if bad_tomb:
            return False, (
                "the recorded tombstone row no longer satisfies the predicate: "
                f"{'; '.join(bad_tomb)}. The purge SKIPS such a row, so a 2xx "
                "would attest a step that did not happen — re-record what the "
                "row reads now.")
        #
        # The purge is STORE-WIDE (`run_graph_purge(org_ids=None)`), so a gate
        # that checks only this graph's copy-out under-protects the blast
        # radius: it erases every expired tombstone in every org, and their
        # `backups/{ORG}/{GID}/…` dumps with them.
        if not acknowledge_store_wide:
            return False, (
                "purge is a STORE-WIDE operation: `POST /v1/internal/backups/"
                "purge` takes no graph and no org, and erases every expired "
                "tombstone (and its dump) in EVERY org. Pass "
                "--acknowledge-store-wide-purge once every graph in the "
                "retirement order has its copy-out recorded.")
        unprotected = []
        for g in RETIREMENT_ORDER:
            peer = read_ledger(g).get("stages", {})
            if "tombstoned" not in peer:
                continue
            if _copy_out_conflict(peer) or not _copy_out_path(peer):
                unprotected.append(g)
        if unprotected:
            return False, (
                f"purge would erase the dumps of {', '.join(unprotected)} too, "
                f"and none of them has a recorded copy-out. A store-wide purge "
                f"is not a per-graph action.")
        # The window: the product SKIPS a tombstone newer than the grace
        # period, so a 2xx inside it erased nothing.
        deleted_at = _parse_ts(
            done.get("tombstoned", {}).get("row_observed", {}).get("deleted_at"))
        raw_deleted_at = (done.get("tombstoned", {})
                          .get("row_observed", {}).get("deleted_at"))
        if raw_deleted_at and deleted_at is None:
            return False, (
                f"the recorded deleted_at {raw_deleted_at!r} is not a timestamp "
                f"this tool can read, so the {PURGE_GRACE_DAYS}-day restore "
                f"window CANNOT BE CHECKED. The window is not skipped silently: "
                f"a purge inside it erases nothing and a 2xx would attest a "
                f"step that did not happen. Re-record `tombstoned` with the "
                f"row's ISO-8601 deleted_at.")
        if deleted_at is not None:
            elapsed_days = ((now if now is not None else time.time())
                            - deleted_at) / 86400.0
            if elapsed_days < PURGE_GRACE_DAYS:
                return False, (
                    f"{graph} was tombstoned {elapsed_days:.1f} day(s) ago; the "
                    f"purge SKIPS a tombstone younger than "
                    f"{PURGE_GRACE_DAYS} days, so running it now erases "
                    f"NOTHING and a 2xx would attest a step that did not "
                    f"happen. Wait until "
                    f"{PURGE_GRACE_DAYS - elapsed_days:.1f} more day(s) — the "
                    f"restore window is the same constant by construction.")

    if stage == "tombstone_verified" and not isinstance(
            done.get("tombstoned", {}).get("row_observed"), dict):
        return False, (
                "tombstone_verified needs the ROW as observed after the "
                "tombstone (`row_observed` on the tombstoned record: "
            f"id, kind, status, deleted_at, purged_at). Required: "
            f"{json.dumps(TOMBSTONE_PREDICATE)}")

    if stage == "tombstone_verified":
        pred = done.get("tombstoned", {}).get("row_observed")
        bad = _predicate_failures(pred)
        if bad:
            return False, (
                "the row does not satisfy the tombstone predicate: "
                f"{'; '.join(bad)}. A row that is not an unpurged tombstone of "
                "a non-default kind is SKIPPED by the purge, not dropped — "
                "record what was observed rather than retrying.")
    if stage == "purged" and recording:
        # Two different questions: "may I RUN the purge" (the preconditions
        # above) and "may I RECORD that it purged" (this — the observed row).
        # Running it cannot require its own outcome.
        #
        # ⛔ The check is a PREDICATE, not a truthiness test. The step that
        # erases bytes was the one place this tool attesting "yes" from any
        # non-empty string would have let a false PASS into the ledger the
        # whole plan rests on — the same defect `_parse_ts` was added for on
        # `deleted_at`.
        row = row if isinstance(row, dict) else (
            done.get("purged", {}).get("row_observed"))
        if not isinstance(row, dict):
            return False, (
                "purged needs the ROW as observed AFTER the purge — the whole "
                "row, not the two fields that look relevant: "
                f"`{json.dumps(_PURGED_ROW_SHAPE)}`. A 2xx from the endpoint "
                "means the store-wide run was ACCEPTED — not that this graph's "
                "bytes are gone.")
        bad = _purge_predicate_failures(row, graph,
                                        done.get("tombstoned", {})
                                        .get("row_observed") or {}, now=now)
        if bad:
            return False, (
                "the row is not a PURGED tombstone: "
                f"{'; '.join(bad)}. A skipped or retained row is an operator "
                "question (plan §4 Step 5), not a retry.")

    return True, "ok"


def _predicate_failures(row: dict[str, Any]) -> list[str]:
    bad: list[str] = []
    if row.get("kind") != "custom":
        bad.append(f"kind={row.get('kind')!r} (requires 'custom')")
    if row.get("status") != "deleted":
        bad.append(f"status={row.get('status')!r} (requires 'deleted')")
    if not row.get("deleted_at"):
        bad.append("deleted_at is empty (a tombstone must be stamped)")
    elif _parse_ts(row.get("deleted_at")) is None:
        bad.append(f"deleted_at={row.get('deleted_at')!r} is not a readable "
                   f"timestamp (the purge's restore window is computed from it)")
    if row.get("purged_at") is not None:
        bad.append("purged_at is set (purged tombstones are not purged again)")
    return bad


def _purge_predicate_failures(row: dict[str, Any], graph: str,
                              tombstone_row: dict[str, Any], *,
                              now: float | None = None) -> list[str]:
    """What a row must say to be *this* graph, purged, with its bytes gone.

    Deliberately as strict as ``_predicate_failures`` for the tombstone: the
    purge is the irreversible step, so "some row with a purged_at" is not
    evidence — the row has to be a tombstone of THIS graph that the purge
    actually stamped.
    """
    bad: list[str] = []
    if row.get("kind") != "custom":
        bad.append(f"kind={row.get('kind')!r} (requires 'custom')")
    if row.get("status") != "deleted":
        bad.append(f"status={row.get('status')!r} (requires 'deleted')")
    if not row.get("deleted_at"):
        bad.append("deleted_at is empty (a purged row is a tombstone)")
    elif _parse_ts(row.get("deleted_at")) is None:
        bad.append(f"deleted_at={row.get('deleted_at')!r} is not a readable "
                   f"timestamp")
    if not row.get("purged_at"):
        bad.append("purged_at is empty (the purge did not stamp this graph — "
                   "still inside the restore window, or skipped)")
    else:
        purged_ts = _parse_ts(row.get("purged_at"))
        if purged_ts is None:
            bad.append(f"purged_at={row.get('purged_at')!r} is not a readable "
                       f"timestamp")
        else:
            deleted_ts = _parse_ts(row.get("deleted_at"))
            if deleted_ts is not None and purged_ts < deleted_ts:
                bad.append(
                    "purged_at precedes deleted_at — a graph cannot be purged "
                    "before it was tombstoned, so this row belongs to another "
                    "operation")
            # ⛔ NOT `purged_at - deleted_at >= PURGE_GRACE_DAYS`: the endpoint
            # accepts an operator `grace_days` override below the standard
            # window (with `confirm_short_grace`), so a legitimately purged row
            # can sit inside it. Requiring the full gap would make a REAL purge
            # unrecordable — the same "unrecordable stage" class as cycle 2's
            # P1, from the other side. What the row cannot legitimately show is
            # a stamp from the FUTURE.
            import time as _time
            if purged_ts > (now if now is not None else _time.time()) + 300:
                bad.append(f"purged_at={row.get('purged_at')!r} is in the "
                           f"future — not an observation")
    residual = row.get("purged_residual")
    if residual not in (None, False):
        if GRAPHS[graph].get("expect_residual"):
            pass  # predicted for THIS graph by the plan (§5.4) — recorded as is
        else:
            bad.append(f"purged_residual={residual!r}: the ownership guard "
                       f"RETAINED the namespace because it no longer derives "
                       f"from this graph id. Only {graph!r} is expected to "
                       f"retain a namespace (plan §5.4); for this graph it is "
                       f"an operator question")
    # identity, when the row carries one: a row observed for a DIFFERENT graph
    # is the same false PASS with extra steps.
    want_id = GRAPHS[graph]["graph_id"]
    for key in ("id", "graph_id"):
        got = row.get(key)
        if got and got != want_id:
            bad.append(f"{key}={got!r} is not {graph}'s {want_id!r}")
    want_org = GRAPHS[graph].get("org_id") or TENANT
    if row.get("org_id") and row["org_id"] != want_org:
        bad.append(f"org_id={row['org_id']!r} is not {want_org!r}")
    # and it must be the SAME tombstone this graph was verified on
    if tombstone_row.get("id") and row.get("id") \
            and tombstone_row["id"] != row["id"]:
        bad.append("the row's id is not the id recorded on `tombstoned` — "
                   "this is a different graph's row")
    return bad


#: The stages whose `row_observed` a LATER gate reads. A re-record of one of
#: these must not carry the previous observation forward: after a
#: resurrection-and-re-tombstone (the 2026-12-03 incident) the predicate would
#: pass on a row read BEFORE the namespace came back, and the purge's restore
#: window would measure elapsed days from that stale stamp. `purged` is the same
#: class — a SECOND purge must re-observe, not inherit the first's `purged_at`.
_ROW_OWNERS = ("tombstoned", "purged")


def _copy_flag(field: str) -> str:
    """`copied_out_to` → the argparse destination of its flag."""
    return {"copied_out_to": "copied_out_to",
            "dumped_copy_path": "dumped_copy_path"}.get(field, field)


def plan_text() -> str:
    lines = ["#15138 retirement — the order, and what each graph still needs",
             f"ledger: {_display(LEDGER_DIR)}/", ""]
    order = [*RETIREMENT_ORDER, "live-v4", "canonical"]
    for graph in order:
        spec = GRAPHS[graph]
        led = read_ledger(graph)
        done = led.get("stages", {})
        lines.append(f"{graph}  ({spec['namespace']})")
        lines.append(f"  fate: {spec['fate']}")
        if spec.get("hold"):
            lines.append(f"  ⛔ HOLD: {spec['hold']['blocks']} blocked by "
                         f"{spec['hold']['gate']}")
        rendered = []
        for s in STAGES:
            if graph == "canonical" and s != "declared":
                continue
            # `acknowledge_store_wide=True` HERE ONLY: the plan view is asking
            # "what else is missing", and hard-coding the operator's runtime
            # acknowledgement would make the purge row permanently read
            # "blocked" while the real gap (a sibling's copy-out, or the
            # restore window) stayed invisible.
            ok, why = gate(graph, s, led, acknowledge_store_wide=True)
            mark = "✓" if s in done else ("→" if ok else "·")
            state = "recorded" if s in done else ("READY" if ok else "blocked")
            if s == "purged" and ok and s not in done:
                state = "READY (+ --acknowledge-store-wide-purge)"
            rendered.append(f"  {mark} {s:18} {state}")
            if not ok and s not in done:
                rendered.append(f"      ↳ {why}")
        lines.extend(rendered or ["  (nothing to do for this graph)"])
        lines.append("")
    return "\n".join(lines)


def _api_request(method: str, url: str, key: str,
                 body: dict[str, Any] | None = None,
                 timeout: int = 120) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")[:2000]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:2000]
    except (urllib.error.URLError, TimeoutError) as e:
        # ⛔ The request MAY have reached the server before the connection
        # failed. Do not let this surface as a bare traceback that invites a
        # blind retry of a DELETE or a purge — say what to do instead.
        return -1, (
            f"transport failure ({type(e).__name__}: {e}) — the request may "
            f"have reached the server. OBSERVE the row before re-issuing "
            f"anything; a re-sent DELETE is harmless, a re-sent store-wide "
            f"purge is not.")


def _execute_stage(graph: str, stage: str, ledger: dict[str, Any], *,
                   api: str, key: str, execute: bool) -> int:
    spec = GRAPHS[graph]
    gid, org = spec["graph_id"], TENANT
    if stage == "tombstoned":
        method, url, body = "DELETE", f"{api}/v1/graphs/{gid}?org_id={org}", None
    elif stage == "purged":
        # ⛔ store-wide, no body: no grace_days / confirm_short_grace (plan §4
        # Step 5 — shortening the window is the one way to erase a
        # still-restorable tombstone).
        method, url, body = "POST", f"{api}/v1/internal/backups/purge", None
    else:
        raise SystemExit(f"{stage} is not an HTTP stage — record it with "
                         f"`record --stage {stage} --evidence …`")
    print(f"{method} {url}")
    if body:
        print(json.dumps(body))
    if not execute:
        print("(dry run — pass --execute to send; the ledger is NOT updated "
              "until you record what was observed)")
        return 0
    status, text = _api_request(method, url, key, body, timeout=300)
    print(f"→ HTTP {status}")
    print(text[:600])
    if status in (200, 202) and "already_running" in text:
        print("\n⚠️ the endpoint answered `already_running`: a concurrent "
              "store-wide purge holds the lock, so THIS call did nothing. "
              "Observe the row and record it only if it carries purged_at.",
              file=sys.stderr)
    if not (200 <= status < 300):
        print("\n⛔ refused. Do NOT retry blindly: read the body. A 403 on a "
              "default row is the product refusing to tombstone it (step 2 must "
              "demote it first); a 403 on the purge is the internal-key header "
              "shape.", file=sys.stderr)
        return 2
    if stage == "tombstoned":
        print("\nnow OBSERVE the row and record it — the row goes on THIS "
              "stage, because `tombstone_verified` reads it from here:\n"
              f"  retire_graphs_15138.py record --graph {graph} \\\n"
              f"      --stage tombstoned --row '<the row as JSON>' "
              f"--evidence '<how you read it>'\n"
              f"  retire_graphs_15138.py record --graph {graph} \\\n"
              f"      --stage tombstone_verified --evidence '<the predicate you "
              f"confirmed>'")
    else:
        print("\nnow OBSERVE the row and record it:\n"
              f"  retire_graphs_15138.py record --graph {graph} \\\n"
              f"      --stage purged --row '<the WHOLE row as JSON: "
              f"{', '.join(_PURGED_ROW_SHAPE)}>' --evidence '<what you "
              f"observed>'")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("plan", help="print the order and each graph's ledger state")

    for cmd, help_text in (("dump", "Step 0 — the INSURANCE copy (before freeze)"),
                           ("freeze", "Step 1 — recording=false + stability verify"),
                           ("declare", "Step 2 — the canonical pointer (org-level)"),
                           ("rehome", "Step 3 — re-point every live key"),
                           ("tombstone", "Step 4 — DELETE /v1/graphs/{id}"),
                           ("vet", "verify the tombstone predicate from the row"),
                           ("purge", "Step 5 — the only step that erases bytes")):
        sp = sub.add_parser(cmd, help=help_text)
        sp.add_argument("--graph", required=True, choices=sorted(GRAPHS))
        sp.add_argument("--api", default="https://api.premiselabs.co")
        sp.add_argument("--key", default=None,
                        help="operator bearer key (or $TORTOISE_OPERATOR_KEY)")
        sp.add_argument("--execute", action="store_true",
                        help="actually issue the request (default: dry run)")
        sp.add_argument("--reopen-11469", default=None, metavar="URL",
                        help="the reopen that releases a HELD graph (needed only "
                             "for live-v4)")
        sp.add_argument("--acknowledge-store-wide-purge", action="store_true",
                        help="required for `purge`: the endpoint takes no graph "
                             "and erases every expired tombstone in every org")

    sp = sub.add_parser("record", help="record an observation in the ledger")
    sp.add_argument("--graph", required=True, choices=sorted(GRAPHS))
    sp.add_argument("--stage", required=True, choices=STAGES)
    sp.add_argument("--evidence", required=True,
                    help="what was OBSERVED (the row, the manifest sha256, the "
                         "count read) — never a restatement of intent")
    sp.add_argument("--copied-out-to", default=None,
                    help="where the verified dump now lives OUTSIDE the "
                         "product's backup pool (required before purge)")
    sp.add_argument("--dumped-copy-path", default=None,
                    help="the same, recorded on tombstone_verified (the purge "
                         "gate accepts either)")
    sp.add_argument("--row", default=None,
                    help="JSON of the row as observed — only the stages that "
                         "OWN a row (tombstoned, purged); tombstone_verified "
                         "verifies the row recorded on tombstoned. Pass the "
                         "empty string to CLEAR the row recorded on "
                         "tombstoned (the ONLY stage that accepts the clear "
                         "form: a purged row can be re-supplied, never "
                         "cleared).")
    sp.add_argument("--reopen-11469", default=None, metavar="URL")

    args = p.parse_args(argv)

    # ⛔ A copy-out recorded where no gate reads it reports success and leaves the
    # precondition unmet — the state that invites the hand-edit bypass. The two
    # fields are read at exactly two stages; everything else is refused.
    _COPY_FIELD_STAGE = (("copied_out_to", "dumped_verified"),
                         ("dumped_copy_path", "tombstone_verified"))
    if args.cmd == "record":
        # ⛔ `--row` is read only on the two stages that OWN a row. Note
        # `tombstone_verified` is NOT one of them: its gate reads the row out of
        # `tombstoned`, so a row given there is a silent no-op — the same class
        # as a copy-out on the wrong stage.
        # `is not None`, not truthiness: `--row ''` is the CLEAR form — the one
        # that DISARMS a pending purge — so letting it through on a stage that
        # owns no row reports `recorded` while disarming nothing.
        if args.row is not None and args.stage not in _ROW_OWNERS:
            print(f"⛔ --row is read only on {', '.join(_ROW_OWNERS)} — "
                  f"`tombstone_verified` verifies the row recorded on "
                  f"`tombstoned`. You passed --stage {args.stage}, where no gate "
                  f"reads a row: its observation belongs in --evidence.",
                  file=sys.stderr)
            return 2
        for field, owner in _COPY_FIELD_STAGE:
            if getattr(args, field, None) is not None and args.stage != owner:
                print(f"⛔ --{field.replace('_', '-')} is read only on --stage "
                      f"{owner} (that is the stage whose artifact it "
                      f"describes); you passed --stage {args.stage}, where no "
                      f"gate reads it and the purge would still refuse. Record "
                      f"it on {owner}.", file=sys.stderr)
                return 2

    if args.cmd == "plan":
        print(plan_text())
        return 0

    graph = args.graph
    ledger = read_ledger(graph)

    if args.cmd == "record":
        observed: dict[str, Any] | None = None
        # `--row ''` is the CLEAR form the refusals below print. It must be
        # distinguishable from "no --row at all", which is what a falsy check
        # used to conflate — so the remedy the tool printed was itself refused.
        clearing_row = args.row is not None and not args.row.strip()
        if args.row and not clearing_row:
            try:
                observed = json.loads(args.row)
            except json.JSONDecodeError as exc:
                print(f"--row is not JSON: {exc}", file=sys.stderr)
                return 2
            if not isinstance(observed, dict):
                print("--row must be a JSON OBJECT (one row, as observed)",
                      file=sys.stderr)
                return 2
        rec: dict[str, Any] = {"evidence": args.evidence}
        # '' CLEARS the field (see the refusal below); only a non-empty path
        # is written.
        if args.copied_out_to:
            rec["copied_out_to"] = args.copied_out_to
        if getattr(args, "dumped_copy_path", None):
            rec["dumped_copy_path"] = args.dumped_copy_path
        prev = ledger.get("stages", {}).get(args.stage, {})
        # ⛔ Re-recording a stage to update its EVIDENCE must not silently
        # delete the observations the gates rest on. `copied_out_to` is one of
        # them: dropping it made the purge refuse "no copy-out" over a copy
        # that exists, and the obvious operator remedy is hand-editing the
        # ledger — the bypass this tool exists to prevent.
        for field in ("row_observed", "copied_out_to", "dumped_copy_path"):
            if field in rec:
                continue
            if field == "row_observed":
                if isinstance(observed, dict):
                    rec[field] = observed
                elif clearing_row:
                    pass                      # explicitly cleared, nothing kept
                elif args.stage in _ROW_OWNERS and isinstance(
                        prev.get(field), dict):
                    # ⛔ REFUSED. `tombstoned` OWNS the row every later gate
                    # reads, and carry-forward here is fail-OPEN with the
                    # largest blast radius in the tool: after a
                    # resurrection-and-re-tombstone (the 2026-12-03 incident)
                    # `tombstone_verified` would pass on a row read BEFORE the
                    # namespace came back, and the purge's restore-window would
                    # measure from that stale `deleted_at`.
                    # ⛔ `purged` offers no clear: `record --stage purged`
                    # REQUIRES a row, so `--row ''` would be refused by the
                    # gate anyway — and a refusal that prints an unusable
                    # remedy is how an operator ends up hand-editing the ledger.
                    clear_hint = ("" if args.stage == "purged"
                                  else " or --row '' to clear it")
                    print(f"⛔ {graph}:{args.stage} already records a "
                          f"row_observed and this call would keep it. Re-supply "
                          f"--row with the row as it reads NOW (a re-tombstone, "
                          f"or a SECOND purge, is a new observation — carrying "
                          f"the old stamp forward would attest the first event "
                          f"under the second's evidence){clear_hint}.",
                          file=sys.stderr)
                    return 2
                elif isinstance(prev.get(field), dict):
                    rec[field] = prev[field]
                    print(f"note: no --row given — keeping the row_observed "
                          f"already on {graph}:{args.stage}", file=sys.stderr)
            elif isinstance(prev.get(field), str) and prev[field] and \
                    getattr(args, _copy_flag(field), None) is None:
                # ⛔ REFUSED, not carried forward. Carry-forward here would be
                # the fail-OPEN version of the bug just fixed: a `dumped_verified`
                # re-recorded after a RE-TAKEN dump would keep the path of the
                # copy of the OLD one, and the purge would read it as evidence
                # that the current dump is safe outside the pool.
                flag = "--" + _copy_flag(field).replace("_", "-")
                print(f"⛔ {graph}:{args.stage} already records a {field} "
                      f"({prev[field]!r}) and this call would silently keep it. "
                      f"Re-supply {flag} <path> to confirm the copy still "
                      f"corresponds to the dump you verified, or {flag} '' to "
                      f"clear it.", file=sys.stderr)
                return 2
        # ⛔ Validate the PROJECTED ledger, and ONLY it. A `record` that CREATES
        # the two-different-copies state used to exit 0 and leave every later
        # gate refusing; validating the pre-write ledger as well was worse —
        # once the state existed, the pre-write view refused every repair the
        # message named, so no in-tool route out of it existed. The projection
        # carries every precondition the pre-write view did AND the pending
        # fields, so it is strictly more informed.
        projected = {**ledger, "stages": {**ledger.get("stages", {}),
                                          args.stage: rec}}
        ok, why = gate(graph, args.stage, projected,
                       reopen_11469=getattr(args, "reopen_11469", None),
                       recording=True, row=observed)
        if not ok:
            # Same shape as every other refusal: a missing precondition is not
            # an "inconsistency", and the operator needs to know only what is
            # missing and that nothing was written.
            print(f"⛔ refusal: {why}", file=sys.stderr)
            print("   nothing was written (validated against the ledger this "
                  "record WOULD produce)", file=sys.stderr)
            return 2
        ledger.setdefault("stages", {})[args.stage] = rec
        path = write_ledger(graph, ledger)
        print(f"recorded {graph}:{args.stage} → {_display(path)}")
        nxt = _next_stage(graph, ledger)
        if nxt:
            print(f"next: {nxt}")
        return 0

    # ── the mutating verbs ─────────────────────────────────────────────
    stage_map = {
        "dump": "dumped", "freeze": "frozen", "declare": "declared",
        "rehome": "rehomed", "tombstone": "tombstoned",
        "vet": "tombstone_verified", "purge": "purged",
    }
    stage = stage_map[args.cmd]
    ok, why = gate(graph, stage, ledger,
                   reopen_11469=getattr(args, "reopen_11469", None),
                   acknowledge_store_wide=getattr(
                       args, "acknowledge_store_wide_purge", False))
    if not ok:
        print(f"⛔ refusal: {why}", file=sys.stderr)
        return 2

    if args.cmd in ("tombstone", "purge"):
        key = args.key or _operator_key()
        if args.execute and not key:
            print("⛔ --execute needs an operator key (--key or "
                  "$TORTOISE_OPERATOR_KEY). This tool will not guess one.",
                  file=sys.stderr)
            return 2
        return _execute_stage(graph, stage, ledger, api=args.api,
                              key=key or "", execute=args.execute)

    # Record-only stages print what to do and what to record afterwards.
    if args.execute:
        # ⛔ `--execute` used to be accepted here and silently ignored, so a
        # script read exit 0 as "the stage was issued". Refuse instead.
        print(f"⛔ `{args.cmd}` issues no request — it prints the procedure and "
              f"expects you to RECORD what you observed. `--execute` means "
              f"nothing here; drop it.", file=sys.stderr)
        return 2
    print(_guidance(graph, stage))
    return 0


def _operator_key() -> str | None:
    import os
    return os.environ.get("TORTOISE_OPERATOR_KEY") or None


def _next_stage(graph: str, ledger: dict[str, Any]) -> str | None:
    for s in STAGES:
        if s in ledger.get("stages", {}):
            continue
        ok, _ = gate(graph, s, ledger)
        return s if ok else None
    return None


def _guidance(graph: str, stage: str) -> str:
    """What the operator must DO for a stage this tool does not issue itself."""
    spec = GRAPHS[graph]
    org, gid = TENANT, spec["graph_id"]
    if stage == "dumped":
        return (
            "# Step 0 — the INSURANCE copy (before the freeze)\n"
            "#   the sweep + the BY-NAME copy (the sweep cannot see a namespace\n"
            "#   with no row — plan §4 Step 0):\n"
            "#     g = db.select_graph(\"org_{org}\")\n"
            "#     create_backup(SimpleNamespace(g=g), registry, storage,\n"
            f"                   org_id=\"{org}\", graph_name=\"{spec['namespace']}\")\n"
            "#   ⛔ graph_name= is ONLY A LABEL — proj.g is what is read. Bind the\n"
            "#      handle explicitly or a dump of another namespace passes.\n"
            "#   then record: --stage dumped --evidence '<manifest sha256 + the\n"
            "#   count(n) read from THE SAME handle>'")
    if stage == "frozen":
        return (
            "# Step 1 — freeze the capture writer, then VERIFY it is quiet\n"
            f"curl -X PATCH \"$API/v1/graphs/{gid}?org_id={org}\" \\\n"
            "  -H \"Authorization: Bearer $OPERATOR_KEY\" \\\n"
            "  -H 'Content-Type: application/json' -d '{\"recording\": false}'\n"
            "#   ⛔ a freeze stops ONLY the capture handler. A direct write verb\n"
            "#      still lands — the verify is `structure.total` unchanged across\n"
            "#      two reads five minutes apart, and a moving total means step 3's\n"
            "#      credential cut is still needed.\n"
            "#   then record: --stage frozen --evidence '<two totals + timestamps>'")
    if stage == "declared":
        return (
            "# Step 2 — DECLARE the canonical namespace (ORG-level, one way)\n"
            "#    mint a graphs row whose namespace is exactly `org_{org}`\n"
            "#    (kind='custom', status='active'), then:\n"
            "curl -X POST \"$API/v1/graphs/<new_row_id>/promote\" -H \"Authorization: Bearer $OPERATOR_KEY\"\n"
            "#   verify THREE legs: _sweep_graph_list's default entry,\n"
            "#   graph_metadata's default row, and _data_graph_name(org) must all\n"
            "#   name org_{org}. The ACL leg cannot pass until #15141 lands.\n"
            "#   ⛔ ONE-WAY: after this no product verb can promote the demoted\n"
            "#      row back (the promote refuses a bare team_{org}).\n"
            "#   also cut the record lane over (seed → arm → `status` shows\n"
            "#   allocates:true); /health cannot answer it for a never-written row.\n"
            "#   then record: --stage declared --evidence '<the three legs + cursor>'")
    if stage == "rehomed":
        return (
            "# Step 3 — RE-HOME every live graph-bound key (GET /v1/team/keys)\n"
            "#   each key: re-pointed to the canonical graph, or explicitly\n"
            "#   recorded as left for revocation at its tombstone. A key left in\n"
            "#   place is NOT a cut: it still writes, so the verified dump cannot\n"
            "#   be taken.\n"
            "#   then: re-take the dump on the now-quiet graph and record\n"
            "#   --stage dumped_verified --copied-out-to <path outside the\n"
            "#   product's backups/{ORG}/ pool>")
    if stage == "tombstone_verified":
        return (
            "# verify the ROW (plan §4 Step 4), not the namespace:\n"
            "select id, kind, status, deleted_at, purged_at from graphs\n"
            f"  where org_id = '{org}' and id = '{gid}';\n"
            "#   required: kind='custom' AND status='deleted' AND deleted_at set\n"
            "#             AND purged_at IS NULL\n"
            "#   then record the row on TOMBSTONED (it is the row the tombstone\n"
            "#      produced, and it is the copy every later stage reads):\n"
            "#        --stage tombstoned --row '<that row as JSON>'\n"
            "#        --stage tombstone_verified --evidence '<the predicate above>'\n"
            "#   ⛔ a namespace that answers again with the row still active is the\n"
            "#      2026-12-03 incident (it came back at 38k nodes) — record what\n"
            "#      you saw, do not retry the drop.")
    return f"# {stage}: nothing to do by hand beyond what the ledger already records"


if __name__ == "__main__":
    raise SystemExit(main())
