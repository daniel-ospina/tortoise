"""#14198 — the value-slot read, measured against one prior each.

Run from the repo root:

    TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python docs/evidence/14198-value-slot/probe.py

It prints the ladder's decision, `_value_slot`'s reading and the boundary's
identity set for every pair the issue names, plus the shapes the read must NOT
explain. The "before" column in `REPORT.md` was produced by the same loop on
`08c628fe3b`'s PARENT (`d145f61091`), where `_value_slot` did not exist yet.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tortoise import extractor_v2 as v2  # noqa: E402

POSITIVE = [
    ("numeric", "the retention window is 30 days",
     "the retention window is 90 days"),
    ("date", "the audit deadline is March 3", "the audit deadline is June 30"),
    ("barecount", "The Sable cluster runs 8 shards.",
     "The Sable cluster runs 32 shards."),
    ("negation", "the reserve is 30 days", "the reserve is not 30 days"),
    ("negation", "the cache is required", "the cache is not required"),
    ("negation", "timeout is on macOS", "timeout is not on macOS"),
    ("substitution", "Kestrel deploys to staging",
     "Kestrel deploys to production"),
    ("substitution", "Plover is owned by the platform team",
     "Plover is owned by the billing team"),
    ("state", "the Robin index is enabled", "the Robin index is disabled"),
    ("polarity", "the deploy succeeded at 3pm", "the deploy failed at 3pm"),
]

NEGATIVE = [
    ("subject", "Alice approved the plan", "Bob approved the plan"),
    ("subject", "ColdPath Logistics is our delivery partner",
     "NordicFreight is our delivery partner"),
    ("exchange", "we shipped 3 crates to 2 stores",
     "we shipped 3 stores to 2 crates"),
    ("spelling", "we re-sign the contract", "we resign the contract"),
    ("spelling", "we run a co-op", "we run a coop"),
    ("modal", "we may ship friday", "we can ship friday"),
    ("one-sided", "The deploy failed for Alice", "The deploy failed"),
    ("scope", "the cache is not the problem, the lock is",
     "the cache is the problem, the lock is not"),
    ("condition", "we ship if the build passes",
     "we ship unless the build passes"),
    ("language", "the deploy failed", "der deploy ist fehlgeschlagen"),
    ("unrelated", "the gym is open at 6", "the yoga studio opens at 7"),
]


def _row(prior: str, candidate: str) -> str:
    mention = prior.split()[0].lower()
    dec = v2.classify_consolidation(
        {"content": candidate, "about_entities": [mention]},
        [{"id": "pt_prior", "content": prior, "kind": "statement"}],
        entity_mentions=[mention], current_date="2026-12-09")
    slot, _explains = v2._value_slot(prior, candidate)
    identity = ",".join(sorted(v2._boundary(prior, candidate)[1])) or "-"
    return (f"{dec.decision:6s} slot={slot or '-':12s} identity={identity:42s} "
            f"fold={'ALLOWED' if v2.fold_allowed(prior, candidate) else 'refused'}")


def main() -> None:
    print("=== the issue's shapes (must relate) ===")
    for shape, prior, candidate in POSITIVE:
        print(f"{shape:13s} {candidate!r:48.48s} -> {_row(prior, candidate)}")
    print("\n=== shapes the read must NOT explain (must stay two claims) ===")
    for shape, prior, candidate in NEGATIVE:
        print(f"{shape:13s} {candidate!r:48.48s} -> {_row(prior, candidate)}")


if __name__ == "__main__":
    main()
