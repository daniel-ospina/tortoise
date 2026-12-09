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

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.weights import legacy_mitigation_props

#: Every mitigation Point that declares a strength but no charge. `is_operator`
#: is NOT part of the predicate: a mitigation is the non-operator Point carrying
#: the ``mitigated_by`` back-link, and the edge is what identifies it (§3.9).
ROWS_QUERY = (
    "MATCH (op:Point)-[:mitigated_by]->(m:Point) "
    "WHERE m.mitigation_charge IS NULL "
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
