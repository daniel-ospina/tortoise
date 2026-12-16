#!/usr/bin/env python3
"""Reproduction for #14853's SUBJECT arm: a replaced Subject above its successor,
served with no status and no successor.

RUN
    python3 docs/evidence/14853-subject-door/probe.py

WHY THIS IS A SEPARATE DOOR FROM THE OBJECT ONE
    `_supersede_entity` writes `status='superseded'` + `supersededBy=<NAME>` on a
    :Subject exactly as on an :Object (§4.2/§4.3), but the subject branch of the
    entity fetch read `id, name, subjectKind` and nothing else. So the ordering
    constraint had no carrier AND the caller had no label: a replaced Subject was
    served as if it were current.

MEASURED (before the fix, on origin/main):
    search_knowledge("ColdPath Logistics partner", entity_type="subject",
                     include_retracted=True)
      1. ColdPath Logistics   status=None  superseded_by=None   fts 3.0   <- REPLACED
      2. ColdPath Nordic      status=None  superseded_by=None   fts 1.0

AFTER
      1. ColdPath Nordic      status='live'         fts 1.0
      2. ColdPath Logistics   status='superseded'   fts 3.0  carrier='ColdPath Nordic'

The scores are identical on both sides: the fix is decoration plus the shipped
ordering constraint, never a rescore.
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

QUERY = "ColdPath Logistics partner"
STALE = "ColdPath Logistics"
SUCCESSOR = "ColdPath Nordic"


def main() -> int:
    db = os.path.join(tempfile.mkdtemp(prefix="subj14853_"), "test.db")
    sdk = TortoiseSDK(db, namespace="evidence_14853_subject")
    try:
        old = sdk._create_subject(STALE)["id"]
        new = sdk._create_subject(SUCCESSOR)["id"]
        res = sdk.supersede_knowledge(old, new)
        assert res.get("superseded") is True, res
        assert res.get("superseded_by") == SUCCESSOR, res

        def _read():
            return sdk.search_knowledge(QUERY, entity_type="subject", limit=8,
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
        for label, rows in (("off", without), ("on", with_constraint)):
            served = [r["id"] for r in rows]
            print(f"\nconstraint={label}")
            for r in rows:
                fts = (r.get("scores") or {}).get("fts")
                print(f"    {r.get('content'):<22}{r.get('status')!s:<12}"
                      f"{fts!s:<8}{r.get('superseded_by')!r}")
            if old in served and new in served:
                verdict = ("VIOLATION: replaced above successor"
                           if served.index(old) < served.index(new) else "ok")
                print(f"    -> stale@{served.index(old)} "
                      f"successor@{served.index(new)}  {verdict}")
        return 0
    finally:
        sdk.close()


if __name__ == "__main__":
    raise SystemExit(main())
