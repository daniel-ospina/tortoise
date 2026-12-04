#!/usr/bin/env python3
"""Reproduction for #14853's last door: a replaced :Object above its successor.

RUN
    python3 docs/evidence/14853-object-carrier/probe.py

WHAT IT BUILDS (no hand-stamped fields)
    Two rival Objects plus a neutral one, and the replacement RECORDED through the
    product's own write door (`TortoiseSDK.supersede_knowledge`), which for an
    :Object stores `status='superseded'` + `supersededBy=<successor NAME>` and no
    edge (ONTOLOGY §4.2/§4.3, `sdk._supersede_entity`).

WHAT IT MEASURES
    `search_knowledge(query, entity_type="object", include_retracted=True)` — the
    complete view is the shape that SERVES a replaced row (the current view
    excludes it by population), and it is the door `#14721` was reported on.

    Row 1 `constraint=off`  — the constraint monkeypatched to identity: the
                              PREMISE (the replaced Object wins on the legs).
    Row 2 `constraint=on`   — the shipped constraint: the replaced Object must
                              sit BELOW the Object it names.

    On `origin/main` before the fix both rows are the SAME order. After it, row 2
    flips and row 1 does not — the scores are unchanged, because the constraint
    moves rows and never rescores them.
"""

from __future__ import annotations

import os
import sys
import tempfile

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
sys.path.insert(0, _REPO_ROOT)

from tortoise.sdk import TortoiseSDK  # noqa: E402

assert os.path.abspath(__import__("tortoise").__file__).startswith(_REPO_ROOT), (
    "this probe must measure THIS checkout, not an installed copy"
)

QUERY = "Does ColdPath hold a validated cold-chain certificate?"
STALE = "ColdPath Logistics holds a validated cold-chain certificate"
SUCCESSOR = ("Two of ColdPath's vehicles could not show a certificate, "
             "so we reverted to NordicFreight")
NEUTRAL = "The temperature log is retained for twelve months"


def main() -> int:
    db = os.path.join(tempfile.mkdtemp(prefix="obj14853_"), "test.db")
    sdk = TortoiseSDK(db, namespace="evidence_14853_object")
    try:
        old = sdk._create_object(STALE, objectKind="commitment")["id"]
        new = sdk._create_object(SUCCESSOR, objectKind="commitment")["id"]
        sdk._create_object(NEUTRAL, objectKind="commitment")
        res = sdk.supersede_knowledge(old, new)
        assert res.get("superseded") is True, res
        assert res.get("superseded_by") == SUCCESSOR, res

        def _read():
            return sdk.search_knowledge(QUERY, entity_type="object", limit=8,
                                        include_retracted=True)

        with_constraint = _read()

        import tortoise.ranking as ranking
        original = ranking._superseded_below_successor
        ranking._superseded_below_successor = lambda rows, **_kw: rows
        try:
            without = _read()
        finally:
            ranking._superseded_below_successor = original

        print(f"query: {QUERY!r}")
        print(f"{'constraint':<12}{'order (id, status, fts)':<70}")
        for label, rows in (("off", without), ("on", with_constraint)):
            cells = [f"{r['id']}" for r in rows]
            print(f"{label:<12}{cells}")
            for r in rows:
                fts = (r.get("scores") or {}).get("fts")
                print(f"    {r.get('status'):<11}{fts!s:<10}{(r.get('content') or '')[:56]}")
            served = [r["id"] for r in rows]
            if old in served and new in served:
                verdict = ("VIOLATION: replaced above successor"
                           if served.index(old) < served.index(new) else "ok")
                print(f"    -> stale@{served.index(old)} successor@{served.index(new)}  {verdict}")
        stale_row = next(r for r in with_constraint if r["id"] == old)
        print(f"carrier on the replaced row: {stale_row.get('superseded_by')!r}")
        return 0
    finally:
        sdk.close()


if __name__ == "__main__":
    raise SystemExit(main())
