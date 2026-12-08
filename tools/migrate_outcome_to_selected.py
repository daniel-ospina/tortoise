#!/usr/bin/env python3
"""Migrate a decision's ``outcome`` property to ``selectedIn`` edges (#15195).

``ONTOLOGY.md`` no longer carries an ``outcome`` field on a decision ``:Event``:
a decision's selection is the ``selectedIn`` edges it carries, one per chosen
option, so several (a pool) and none (concluded without choosing) are both
ordinary records. This script is the one-shot migration for graphs written
before that change.

WHAT IT DOES, per decision ``:Event`` that still carries ``outcome``:

  * an option id  -> ``(option)-[:selectedIn]->(decision)``, plus the
                     ``consideredIn`` menu edge when it is missing (a selected
                     option was necessarily weighed);
  * the literal ``"none"`` -> nothing. "Concluded without choosing" is zero
                     selection edges, so the record needs no edge;
  * absent, or ``endedAt`` unset -> nothing (the decision never concluded).

The ``outcome`` property is then **removed**, because the ontology states the
current model and a field nobody reads is a trap for the next reader. ``--dry-run``
reports the plan and writes nothing.

⛔ IDEMPOTENT BY CONSTRUCTION: an existing ``selectedIn`` edge is matched, not
duplicated (``MERGE``), and a decision with no ``outcome`` is never touched.

⛔ NOTHING IS DELETED THAT WAS NOT MIGRATED. ``outcome`` is the only carrier of
what a decision chose, so a row whose option does not resolve to exactly one node
(by ``id``) is REPORTED and its ``outcome`` is KEPT — the same contract as the
rows below. The identity is ``id`` only: a name arm would write the selection onto
every same-name node before erasing the only record of the choice (#3633).

⛔ IT DOES NOT INVENT A DATE. A decision that carried ``outcome`` but no
``endedAt`` is REPORTED and skipped: the state table requires an end time for a
concluded record, and guessing one would assert when a decision was made.

USAGE
    uv run python tools/migrate_outcome_to_selected.py --dry-run
    uv run python tools/migrate_outcome_to_selected.py --graph <name>

Exit codes: 0 = done (or nothing to do), 1 = refused (an unreadable graph, or rows
the caller must fix first), 2 = usage.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before any other import, so a refusal is
# ATTRIBUTED to this file and the interpreter it got. The contract is the
# `tools/**/*.py` entry-point census (`tests/test_entry_point_python_guard.py`,
# D9 shape), not a 3.11-only import this tool happens to carry — it imports no
# such module today, and the guard is what keeps a future one from failing first.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/migrate_outcome_to_selected.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/migrate_outcome_to_selected.py`"
    )

import argparse

_SELECTABLE = (
    "MATCH (d:Event) WHERE d.outcome IS NOT NULL "
    "RETURN coalesce(d.id, d.eventId), d.outcome, d.endedAt, d.eventKind"
)


def _rows(graph) -> list[tuple]:
    return graph.ro_query(_SELECTABLE).result_set


def _plan(rows: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """Split into (to-migrate, to-report) — pure, so a test can pin it."""
    migrate: list[tuple] = []
    report: list[tuple] = []
    for did, outcome, ended_at, kind in rows:
        if not isinstance(did, str) or not did:
            continue
        if (kind or "").strip().lower().rsplit(":", 1)[-1] != "decision":
            continue
        if outcome in (None, "", "none"):
            report.append((did, outcome, "no selection to record", ended_at))
            continue
        if not ended_at:
            # Never invent the decision date: report it and let a caller decide.
            report.append((did, outcome, "no endedAt — not concluded", ended_at))
            continue
        migrate.append((did, outcome))
    return migrate, report


def main(argv: list[str] | None = None, *, sdk=None) -> int:
    """``sdk`` is the test seam (a caller-supplied client); the CLI builds its own."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--graph", help="graph name to migrate (required unless --dry-run)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report the plan; write nothing")
    args = ap.parse_args(argv)
    if not args.graph and not args.dry_run:
        ap.error("--graph is required unless --dry-run")

    if sdk is None:
        from tortoise.sdk import TortoiseSDK

        # ⛔ `--graph` must REACH the client. Parsed, documented, required — and
        # ignored — it migrated whatever the ambient `TORTOISE_DB_URI` resolved:
        # the caller names one graph and the tool writes to another.
        sdk = TortoiseSDK(graph_name=args.graph)
        _owned = True
    else:
        _owned = False
    try:
        graph = sdk._get_proj().g
        migrate, report = _plan(_rows(graph))
        print(f"outcome rows: {len(migrate) + len(report)} "
              f"({len(migrate)} to migrate, {len(report)} to report)")
        for did, outcome, why, _ended in report:
            print(f"  · skip {did}: {why} (outcome={outcome!r})")
        unresolved: list[tuple[str, str, int]] = []
        if args.dry_run:
            for did, outcome in migrate:
                print(f"  → {did}: selectedIn {outcome}")
            print("dry run — nothing written")
            return 0
        for did, option in migrate:
            # RESOLVE FIRST, WRITE SECOND, DELETE LAST. `outcome` is the only
            # carrier of what a decision chose, so a `REMOVE d.outcome` that runs
            # after a write which MATCHED nothing destroys the record and reports
            # success. A row whose option does not resolve to exactly ONE node is
            # therefore reported and left INTACT, the same contract `_plan`
            # already applies to the rows it cannot migrate.
            # ⛔ Id ONLY — never `o.name` (#3633): identity is not a name here, and
            # a name arm would write the selection onto every same-name node
            # before erasing the only record of the choice.
            _hit = graph.ro_query(
                "MATCH (o) WHERE o.id = $oid RETURN count(o)",
                params={"oid": option},
            ).result_set
            _found = _hit[0][0] if _hit else 0
            if _found != 1:
                unresolved.append((did, option, _found))
                continue
            graph.query(
                "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
                "MATCH (o) WHERE o.id = $oid "
                "MERGE (o)-[:selectedIn]->(d)",
                params={"did": did, "oid": option},
            )
            graph.query(
                "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
                "MATCH (o) WHERE o.id = $oid "
                "MERGE (o)-[:consideredIn]->(d)",
                params={"did": did, "oid": option},
            )
            graph.query(
                "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
                "REMOVE d.outcome",
                params={"did": did},
            )
        print(f"migrated {len(migrate) - len(unresolved)} decision(s)")
        if unresolved:
            for did, option, found in unresolved:
                print(f"  ⛔ UNRESOLVED {did}: outcome={option!r} matched "
                      f"{found} node(s), so nothing was written and its "
                      f"`outcome` was KEPT — point it at an id, then re-run")
            print("⛔ the unresolved rows still carry `outcome` — resolve them, then "
                  "re-run (they are not silently dropped)")
        if report:
            print("⛔ the reported rows still carry `outcome` — resolve them, then "
                  "re-run (they are not silently dropped)")
        # The documented contract (module docstring): "1 = refused (an unreadable
        # graph, or rows the caller must fix first)". Work left behind is not
        # "done" — exiting 0 here told an automation the migration finished.
        return 1 if (unresolved or report) else 0
    except Exception as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        if _owned:
            sdk.close()


if __name__ == "__main__":
    raise SystemExit(main())
