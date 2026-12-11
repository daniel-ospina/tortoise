#!/usr/bin/env python3
"""Migrate pre-#14936 mitigation rows onto the signed modulator (#14936).

A mitigation declared before #14936 carries only ``mitigation_strength`` — the
#2315 graded-dampener number in [0.10, 0.50]. The read path
(``tortoise/weights.py::mitigation_modulator_for_row``) already prices such a row
on the ``decrease`` ladder, so NOTHING is broken by leaving it alone. This tool
exists for the two things the read path cannot do:

1. **Record the declaration.** An un-migrated row is priced by inference forever;
   a migrated row SAYS what it is (``mitigation_charge`` / ``mitigation_magnitude``)
   and a reader no longer has to know the legacy mapping to interpret it.
2. **Preserve the raw number as ``legacy_strength``.** The mapping is lossy by
   construction (a 0.30 continuum value becomes ``moderate`` ×0.625), so the
   number the author actually declared is kept verbatim beside the grade it
   produced — the audit trail for "this ×0.625 came from a declared 0.30".

The mapping is NOT re-implemented here: ``weights.legacy_mitigation_props`` is the
one place it lives, so a tool run and an EP read cannot disagree about what a
legacy row means.

⛔ A MIGRATED ROW PRICES EXACTLY AS THE UN-MIGRATED ROW DID, AT EVERY
CONFIDENCE. The read path attenuates both spellings of one declaration by the
same ε (the mitigating premise's confidence), so recording the grade cannot move
a live EP weight — including at a DOUBTED or REFUTED premise, where the old
legacy branch skipped ε and a migration could have turned ×0.625 into 1.0
(#15666 review P1-1). That equality is pinned by
``tests/test_14936_mitigation_modulator.py`` for confidence 0.0 / 0.4 / 0.5.

The equality is about rows that declare NEITHER half, which is what `ROWS_QUERY`
selects. A row that declares ONE half (a `mitigation_magnitude` with no charge)
already states its effect — the read path fills the missing half from the
documented default — so it is deliberately NOT selected: overwriting its
declared half with a strength-derived grade WOULD move its weight.

⛔ ``mitigation_strength`` is LEFT IN PLACE. It is the value the journaled
``PointAdded`` payload carries, which is what makes this migration idempotent
across a ``rebuild_all``: a rebuild restores ``mitigation_strength`` from the
journal, and the next run re-derives the same pair. ``legacy_strength`` has no
journal carrier of its own — it is a graph-side provenance record, re-stamped by
each run, and its absence after a rebuild is expected rather than a loss.

Usage::

    uv run python tools/migrate_mitigation_ladder.py            # dry run, lists rows
    uv run python tools/migrate_mitigation_ladder.py --apply    # writes
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. This tool landed (#14936/#15666)
# without it and has been reddening `test (b)` since.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/migrate_mitigation_ladder.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/migrate_mitigation_ladder.py`"
    )

import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.weights import legacy_mitigation_props

#: Every mitigation Point that declares NEITHER half of the modulation pair (so
#: its whole effect comes from the legacy `mitigation_strength`, present or
#: absent). `is_operator` is NOT part of the predicate: a
#: mitigation is the non-operator Point carrying the ``mitigated_by`` back-link,
#: and the edge is what identifies it (§3.9). ⛔ The `mitigation_magnitude IS
#: NULL` half is load-bearing: a PARTIAL declaration is not a legacy row — the
#: read path already prices it — and writing a strength-derived grade beside a
#: declared magnitude would move that operator's weight, which is the one thing
#: this migration must never do.
ROWS_QUERY = (
    "MATCH (op:Point)-[:mitigated_by]->(m:Point) "
    "WHERE m.mitigation_charge IS NULL AND m.mitigation_magnitude IS NULL "
    "RETURN m.id, m.mitigation_strength, op.id "
    "ORDER BY m.id"
)


def _columns(row):
    """(mitigation id, raw strength, operator id) from one result row."""
    return row[0], row[1], row[2]


def plan(graph) -> list[dict]:
    """The writes this run would make, derived — never a second copy of the rule."""
    out = []
    for row in graph.query(ROWS_QUERY).result_set:
        mid, strength, op_id = _columns(row)
        props = legacy_mitigation_props(strength)
        out.append({
            "mitigation_id": mid,
            "operator_id": op_id,
            "raw_strength": props["legacy_strength"],
            "grade": props["mitigation_magnitude"],
            "props": props,
        })
    return out


def apply(graph, rows: list[dict]) -> int:
    for row in rows:
        graph.query(
            "MATCH (m:Point {id:$id}) "
            "SET m.mitigation_charge=$charge, m.mitigation_magnitude=$grade, "
            "m.legacy_strength=$raw",
            params={
                "id": row["mitigation_id"],
                "charge": row["props"]["mitigation_charge"],
                "grade": row["props"]["mitigation_magnitude"],
                "raw": row["props"]["legacy_strength"],
            },
        )
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="write; without it this is a dry run")
    args = parser.parse_args(argv)

    from tortoise.sdk import TortoiseSDK
    graph = TortoiseSDK()._get_proj().g

    rows = plan(graph)
    for row in rows:
        print(f"{row['mitigation_id']} on {row['operator_id']}: "
              f"strength {row['raw_strength']!r} -> decrease/{row['grade']}")
    if not rows:
        print("no un-migrated mitigation rows")
        return 0
    if not args.apply:
        print(f"\nDRY RUN — {len(rows)} row(s) would migrate "
              f"(re-run with --apply)")
        return 0
    print(f"\nwrote {apply(graph, rows)} row(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
