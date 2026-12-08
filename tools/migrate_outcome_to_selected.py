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
  * absent, or ``endedAt`` unset -> nothing (the decision never concluded);
  * a ``deprecated`` decision -> nothing, REPORTED. The selection is what the
                     write door refuses to call off (`live.py`: "a decision
                     that chose cannot be CALLED OFF"), so migrating one of
                     these rows would move it into a state `update_entity`
                     rejects while this run reported success;
  * a record whose ``(endedAt, status)`` has NO legal row -> nothing, REPORTED.
                     ``decision_state_violation`` is the table, and the write
                     doors refuse these rows as they stand: a word-less record
                     that declares ``endedAt``, a ``draft`` that ran, a retired
                     word. Recording a selection on one would be a run saying
                     "done" while no door will write the record.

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

The delete also asserts the VALUE it erases (``AND d.outcome = $oid``), not just
the node: a newer ``outcome`` written between the resolution and the delete — an
ingest re-record of the same Event ``id``, the ordinary ``_upsert_event`` path —
is a record this run never moved, so it is left in place (with no ``selectedIn``
edge naming it, the next run migrates it properly) instead of being erased.

⛔ IT DOES NOT INVENT A DATE. A decision that carried ``outcome`` but no
``endedAt`` is REPORTED and skipped: the state table requires an end time for a
concluded record, and guessing one would assert when a decision was made. The
repair it names sets BOTH fields — ``endedAt`` on a record that declares no word
is itself a fault, so "set the date, then re-run" would walk a caller into a row
no door accepts.

USAGE
    uv run python tools/migrate_outcome_to_selected.py --dry-run
    uv run python tools/migrate_outcome_to_selected.py --graph <name>

Exit codes: 0 = done, or every remaining row was skipped BY DESIGN (a ``"none"``
row — concluded without choosing, which is complete as it stands) or is OUT OF
SCOPE (not a decision ``:Event``, which this migration has no opinion on —
counted and named, never written); 1 = refused, or work left for a caller: an
interpreter below the 3.12 floor (the #5128 guard refuses before any other import
runs, naming both the floor and the invocation that works), an unreadable graph, a
selection this run TRIED to migrate and could not resolve, an empty ``outcome``, a
decision with no ``endedAt`` (the date is never invented), a record whose
``(endedAt, status)`` has no legal row, or a ``deprecated`` decision a selection
would make impossible to call off. Every row that sets 1 keeps its ``outcome``;
2 = usage.

⚠️ ONE CONCURRENCY RESIDUAL, STATED RATHER THAN HIDDEN. The delete asserts the
value it erases, so a row whose ``outcome`` moved between the resolution and the
delete keeps the NEWER value — and this run does not re-read it, so it exits 0
while a row still carrying ``outcome`` remains. The row is NOT untouched, though:
the two edge writes run BEFORE the delete and are not value-guarded, so the run
has already written ``selectedIn``/``consideredIn`` for the value it RESOLVED
(the older one). A later run then migrates the newer value too, and the decision
ends recording a POOL that includes an option the record no longer names; the
stale edge is never retracted. Fixing that needs either a value-guarded write and
a reported deferral, or a retraction that can tell an edge this run wrote from one
that already existed — a semantics call this tool does not make. The window
requires a concurrent writer mid-run; stated here so the contract above is not
read as covering it.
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
    "RETURN coalesce(d.id, d.eventId), d.outcome, d.endedAt, d.eventKind, "
    "d.status"
)

#: The classes a REPORTED row can belong to. CARRIED, never re-derived from the
#: row's prose: `_exit_code` reads the same field, so rewording a reason cannot
#: turn a row a caller must fix into a success.
_NEEDS_CALLER = "needs_caller"
_BY_DESIGN = "by_design"
_OUT_OF_SCOPE = "out_of_scope"

#: The stored words that make a selection unwritable. `live.py` refuses to CALL
#: OFF a decision that already SELECTED, so migrating one of these rows moves it
#: into a state `update_entity` rejects while this run reports success.
#: ``archived``/``retracted`` are ``deprecated``'s declared synonyms
#: (`lifecycle_vocabulary.LIFECYCLE_STATUS_SYNONYMS`).
#: ⛔ NOT ``superseded``, and the two doors DISAGREE about that word: `live.py`'s
#: guard is `deprecated` only ("leave it concluded and SUPERSEDE it, which keeps
#: the choice"), while `sdk.create_edge('selectedIn')` refuses a `superseded`
#: decision outright. This migration writes the edge by raw Cypher because the
#: supersession happened AFTER the choice, which is exactly the state the SDK door
#: calls impossible — a divergence to rule on, not one to resolve here.
_UNCALLABLE_OFF = frozenset({"deprecated", "archived", "retracted"})


def _rows(graph) -> list[tuple]:
    return graph.ro_query(_SELECTABLE).result_set


def _plan(rows: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """Split into (to-migrate, to-report) — pure, so a test can pin it.

    A REPORTED row is left exactly as it is: it is neither written nor edited, so
    it is never a data-loss path. Three classes land here, and they do NOT share
    a repair (each row carries its class, not just a reason string):

    * ``_BY_DESIGN`` — ``"none"``, the pre-#15195 encoding of *concluded without
      choosing*. Zero ``selectedIn`` edges IS the record, so nothing is wrong;
    * ``_NEEDS_CALLER`` — an empty ``outcome``, a decision with no ``endedAt`` (an
      invented date would assert when a decision was made), a record whose
      ``(endedAt, status)`` has no legal row, and a ``deprecated`` decision a
      selection would make impossible to call off. The run cannot complete these,
      so they set the exit code;
    * ``_OUT_OF_SCOPE`` — a row that is not a decision ``:Event``, or that
      carries no ``id``/``eventId`` to resolve. Counted and named rather than
      dropped: a header that reports ``0`` rows while ``outcome`` is set on the
      graph is a false PASS of the plan.

    ⛔ This is the SHIPPED contract, pinned by
    ``tests/test_15147_decision_state_table.py::test_the_migration_plans_an_edge_only_for_a_recorded_selection``.
    It disagrees with this module's older prose ("The ``outcome`` property is then
    removed" read as unconditional): a reported row KEEPS its ``outcome``, so the
    migration is one that leaves work for a human rather than deciding it.
    """
    migrate: list[tuple] = []
    report: list[tuple] = []
    # The decision state TABLE, not a second spelling of it: an existing row is
    # judged by the same predicate the write doors use, and a row with no legal
    # `(endedAt, word)` row is REPORTED rather than migrated — recording a
    # selection on it would be a run that says "done" while every door refuses
    # the row. Imported HERE so the tool's own import stays light.
    from tortoise.lifecycle_vocabulary import decision_state_violation

    for did, outcome, ended_at, kind, status in rows:
        if not isinstance(did, str) or not did:
            report.append((did, outcome,
                           "no `id`/`eventId` to resolve the decision by",
                           ended_at, _OUT_OF_SCOPE))
            continue
        if (kind or "").strip().lower().rsplit(":", 1)[-1] != "decision":
            report.append((did, outcome,
                           f"`eventKind` {kind!r} is not a decision — this "
                           f"migration has no opinion on it",
                           ended_at, _OUT_OF_SCOPE))
            continue
        if outcome == "none":
            report.append((did, outcome,
                           "concluded without choosing — nothing to migrate",
                           ended_at, _BY_DESIGN))
            continue
        if outcome in (None, ""):
            report.append((did, outcome, "empty `outcome` — neither a selection "
                                        "nor the `none` literal — set it to the "
                                        "option's `id`, or to `none` if the "
                                        "decision chose nothing", ended_at,
                           _NEEDS_CALLER))
            continue
        _word = status.strip().lower() if isinstance(status, str) else ""
        if _word in _UNCALLABLE_OFF and ended_at:
            # Migrating this row is what makes it unwritable: the selection is
            # the state `update_entity` refuses to call off afterwards.
            # ⛔ The repair KEEPS `endedAt`: clearing it only moves the row to the
            # `no endedAt` report (this run migrates a CONCLUDED row), so "reopen
            # it" alone dead-ends. `status='live'` + the existing `endedAt` is the
            # table's legal concluded row, and the run migrates it.
            report.append((did, outcome,
                           f"status {_word!r} — recording a selection would make "
                           f"this decision one that cannot be CALLED OFF — set "
                           f"`status='live'` and KEEP `endedAt` (the concluded "
                           f"row), then re-run; or record the choice yourself, "
                           f"which needs the reopened row (`endedAt` cleared), "
                           f"and drop `outcome`",
                           ended_at, _NEEDS_CALLER))
            continue
        if not ended_at:
            # Never invent the decision date: report it and let a caller decide.
            # ⛔ BOTH fields, not just the date: `endedAt` on a row that declares
            # no word is itself a fault ("declares `endedAt` but no lifecycle
            # word"), so "set `endedAt`, then re-run" would walk a caller into a
            # row no door accepts.
            report.append((did, outcome,
                           "no endedAt — not concluded — set the decision's "
                           "`endedAt` and `status='live'` (the concluded row), "
                           "then re-run",
                           ended_at, _NEEDS_CALLER))
            continue
        _fault = decision_state_violation(ended_at, _word or None)
        if _fault:
            # The row itself has no legal lifecycle row (a word-less record that
            # declares `endedAt`, a `draft` that ran, a retired word …). The
            # migration does not adjudicate it: it names the row's own fault and
            # the legal row that answers it, and keeps `outcome`.
            report.append((did, outcome,
                           f"{_fault} — give the decision a legal row "
                           f"(`status='live'` with this `endedAt` concludes "
                           f"it), then re-run",
                           ended_at, _NEEDS_CALLER))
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
            # ⛔ The DELETE asserts the VALUE it erases, not just the identity.
            # `_resolve` proved the node existed, but this is a SEPARATE
            # statement: an ingest re-record of the same Event id in that seam
            # writes a NEWER `outcome`, and an identity-only `REMOVE` erased it
            # (no edge named it, exit 0). A value that moved is a record this run
            # never migrated, so it is left in place for the next run — but the
            # two edge writes above are NOT value-guarded, so they have already
            # recorded the OLDER option: the module docstring states that residual
            # rather than calling the row untouched.
            graph.query(
                "MATCH (d:Event) WHERE (d.id = $did OR d.eventId = $did) "
                "AND d.outcome = $oid "
                "REMOVE d.outcome",
                params={"did": did, "oid": option},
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
    """Every reported row, ONCE, under the class that decides its repair.

    ⛔ A run cannot both say "nothing to fix" and "set the field, then re-run" for
    the same row. ``none`` needs no action (zero ``selectedIn`` edges IS the
    record); an empty value, a missing ``endedAt``, a record whose
    ``(endedAt, status)`` has no legal row, or a ``deprecated`` row needs a caller,
    and it also sets the exit code. The class is CARRIED on the row, so this pass
    and ``_exit_code`` cannot disagree about which is which.
    """
    fixable = [row for row in report if row[4] == _NEEDS_CALLER]
    if fixable:
        print("⛔ these rows still carry `outcome` AND need a caller — apply the "
              "repair each row names, then re-run (they are not silently "
              "dropped):")
        for did, outcome, why, _ended, _cls in fixable:
            print(f"    {did}: {why} (outcome={outcome!r})")
    by_design = [row for row in report if row[4] == _BY_DESIGN]
    if by_design:
        for did, outcome, why, _ended, _cls in by_design:
            print(f"  · skip {did}: {why} (outcome={outcome!r})")
        print(f"· {len(by_design)} row(s) skipped by design (concluded without "
              "choosing) — left intact, nothing to fix")
    out_of_scope = [row for row in report if row[4] == _OUT_OF_SCOPE]
    if out_of_scope:
        for did, outcome, why, _ended, _cls in out_of_scope:
            print(f"  · out of scope {did!r}: {why} (outcome={outcome!r})")
        print(f"· {len(out_of_scope)} row(s) OUT OF SCOPE (not a decision "
              "`:Event`, or carrying no `id`/`eventId`) — counted and named, "
              "never written")


def _exit_code(unresolved: list[tuple[str, str, int, int]],
               report: list[tuple]) -> int:
    """1 when a row needs a caller, else 0.

    Rows that need one: a selection that could not be resolved, an empty
    ``outcome``, a decision with no ``endedAt`` (the date is never invented), a
    record whose ``(endedAt, status)`` has no legal row, and a ``deprecated``
    decision a selection would make impossible to call off.
    ⛔ A ``"none"`` row does NOT — it is complete as it stands — and neither does
    an out-of-scope row: fixing one is not this tool's job.
    """
    return 1 if (unresolved or any(row[4] == _NEEDS_CALLER
                                   for row in report)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
