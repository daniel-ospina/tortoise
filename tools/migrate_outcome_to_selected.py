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

The ``outcome`` property is then **removed from every row this run MIGRATED**,
because the ontology states the current model and a field nobody reads is a trap
for the next reader. A reported row is left untouched (see ``_plan``) — the run
reports it and never edits it, so no path here can destroy a record it did not
move. ``--dry-run`` reports the plan, resolves the same rows the real run does,
and writes nothing.

⛔ IDEMPOTENT BY CONSTRUCTION: an existing ``selectedIn`` edge is matched, not
duplicated (``MERGE``), and a decision with no ``outcome`` is never touched.

⛔ NOTHING IS DELETED THAT WAS NOT MIGRATED. ``outcome`` is the only carrier of
what a decision chose, so a row whose decision or option does not resolve to
exactly one node (by ``id``) is REPORTED and its ``outcome`` is KEPT. Identity is
``id`` only: a name arm would write the selection onto every same-name node
before erasing the only record of the choice (#3633).

⛔ IT DOES NOT INVENT A DATE. A decision that carried ``outcome`` but no
``endedAt`` is REPORTED and skipped: the state table requires an end time for a
concluded record, and guessing one would assert when a decision was made.

USAGE
    uv run python tools/migrate_outcome_to_selected.py --dry-run
    uv run python tools/migrate_outcome_to_selected.py --graph <name>

Exit codes: 0 = done, or every remaining row was skipped BY DESIGN (a ``"none"``
row — concluded without choosing, which is complete as it stands); 1 = refused, or
work left for a caller: an unreadable graph, a selection this run TRIED to migrate
and could not resolve, an empty ``outcome``, or a decision with no ``endedAt`` (the
date is never invented). Every row that sets 1 keeps its ``outcome``; 2 = usage.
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
    """Split into (to-migrate, to-report) — pure, so a test can pin it.

    A REPORTED row is left exactly as it is: it is neither written nor edited, so
    it is never a data-loss path. ``"none"`` (the pre-#15195 encoding of *concluded
    without choosing*) and an ``endedAt``-less record both land here — the first
    because it earns no edge, the second because an invented date would assert
    when a decision was made.

    ⛔ This is the SHIPPED contract, pinned by
    ``tests/test_15147_decision_state_table.py::test_the_migration_plans_an_edge_only_for_a_recorded_selection``.
    It disagrees with this module's older prose ("The ``outcome`` property is then
    removed" read as unconditional): a reported row KEEPS its ``outcome``, so the
    migration is one that leaves work for a human rather than deciding it.
    """
    migrate: list[tuple] = []
    report: list[tuple] = []
    for did, outcome, ended_at, kind in rows:
        if not isinstance(did, str) or not did:
            continue
        if (kind or "").strip().lower().rsplit(":", 1)[-1] != "decision":
            continue
        if outcome == "none":
            report.append((did, outcome,
                           "concluded without choosing — nothing to migrate",
                           ended_at))
            continue
        if outcome in (None, ""):
            report.append((did, outcome, "empty `outcome` — neither a selection "
                                        "nor the `none` literal", ended_at))
            continue
        if not ended_at:
            # Never invent the decision date: report it and let a caller decide.
            report.append((did, outcome, "no endedAt — not concluded", ended_at))
            continue
        migrate.append((did, outcome))
    return migrate, report


def _resolve(graph, did: str, option: str) -> tuple[int, int]:
    """(decision matches, option matches) — the write/delete preconditions.

    BOTH sides are resolved before anything is written or erased. `d.id OR
    d.eventId` and `o.id` are identity reads, and a row that matches two nodes
    would write the selection to both and DELETE `outcome` on both — erasing a
    record that was never migrated.
    """
    _d = graph.ro_query(
        "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did RETURN count(d)",
        params={"did": did},
    ).result_set
    _o = graph.ro_query(
        "MATCH (o) WHERE o.id = $oid RETURN count(o)",
        params={"oid": option},
    ).result_set
    return (_d[0][0] if _d else 0), (_o[0][0] if _o else 0)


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
        # ⛔ RESOLVE FIRST, WRITE SECOND, DELETE LAST — for BOTH sides. `outcome`
        # is the only carrier of what a decision chose, so a `REMOVE d.outcome`
        # that runs after a write which matched nothing destroys the record and
        # reports success. A row that does not resolve to exactly ONE decision
        # and (for a selection) exactly ONE option is reported and left INTACT.
        # ⛔ Id ONLY — never `o.name` (#3633): a name arm would write the
        # selection onto every same-name node before erasing the record.
        # (did, option, decision matches, option matches) — BOTH counts are kept
        # so the report can name the side that failed. Reporting the decision's
        # count in the option's slot sent the operator hunting for a duplicate
        # option id that never existed.
        unresolved: list[tuple[str, str, int, int]] = []
        resolved: list[tuple[str, str]] = []
        for did, option in migrate:
            _d, _o = _resolve(graph, did, option)
            if _d != 1 or _o != 1:
                unresolved.append((did, option, _d, _o))
                continue
            resolved.append((did, option))
        if args.dry_run:
            for did, option in resolved:
                print(f"  → {did}: selectedIn {option}")
            _report_unresolved(unresolved)
            # The preview answers the SAME question the real run does, so it can
            # already be refused: a dry run that listed a write the real run
            # will skip is a false PASS of the plan.
            _print_report(report)
            print("dry run — nothing written")
            return _exit_code(unresolved, report)
        for did, option in resolved:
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
        print(f"migrated {len(resolved)} decision(s)")
        _report_unresolved(unresolved)
        _print_report(report)
        return _exit_code(unresolved, report)
    except Exception as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        if _owned:
            sdk.close()


def _report_unresolved(unresolved: list[tuple[str, str, int, int]]) -> None:
    """Name the side that failed, and only the repair that applies to it."""
    for did, option, d_count, o_count in unresolved:
        if d_count != 1:
            _why = (f"the decision {did!r} matched {d_count} node(s) — its `id` "
                    f"and another node's `eventId` collide, so writing here "
                    f"would touch more than one record")
            _fix = ("disambiguate the decision's `id`/`eventId` so exactly one "
                    "node answers, then re-run")
        else:
            _why = (f"the option {option!r} matched {o_count} node(s) — `outcome` "
                    f"names no single option id")
            _fix = "point `outcome` at the option's `id`, then re-run"
        print(f"  ⛔ UNRESOLVED {did}: {_why}. Nothing was written and its "
              f"`outcome` was KEPT — {_fix}")
    if unresolved:
        print("⛔ the unresolved rows still carry `outcome` — resolve them, then "
              "re-run (they are not silently dropped)")


def _print_report(report: list[tuple]) -> None:
    """The two classes of skipped row, told apart — they do NOT have the same repair.

    ⛔ A run cannot both say "nothing to fix" and "set the field, then re-run" for
    the same row. ``none`` needs no action (zero ``selectedIn`` edges IS the
    record); an empty value or a missing ``endedAt`` needs a caller, and it also
    sets the exit code.
    """
    fixable = [row for row in report if row[2].startswith(("no endedAt", "empty"))]
    if fixable:
        print("⛔ these rows still carry `outcome` AND need a caller — set the "
              "field they name, then re-run (they are not silently dropped):")
        for did, outcome, why, _ended in fixable:
            print(f"    {did}: {why} (outcome={outcome!r})")
    by_design = len(report) - len(fixable)
    if by_design:
        print(f"· {by_design} row(s) skipped by design (concluded without "
              "choosing / not a decision row) — left intact, nothing to fix")


def _exit_code(unresolved: list[tuple[str, str, int, int]],
               report: list[tuple]) -> int:
    """1 when a row needs a caller, else 0.

    Rows that need one: a selection that could not be resolved, an empty
    ``outcome``, and a decision with no ``endedAt`` (the date is never invented).
    ⛔ A ``"none"`` row does NOT — it is complete as it stands.
    """
    fixable = [row for row in report if row[2].startswith(("no endedAt", "empty"))]
    return 1 if (unresolved or fixable) else 0


if __name__ == "__main__":
    raise SystemExit(main())
