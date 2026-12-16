"""#15452's probe, through the WRITE DOOR, on a real graph.

Run it against a tree and see what the door ANNOUNCES for a trivial claim that
merely shares a word with stored ones, and for a real stated opposition:

    uri="$(uv run python tools/test_lane.py uri)" && eval "$uri"
    uv run python docs/evidence/15452-write-door-nand/probe.py --namespace before

`--namespace` is not decoration: the door scans :Point rows in the graph, so
two runs sharing a namespace would scan each other's seed rows and the second
run's counts would describe a bigger population than the first's.
"""
from __future__ import annotations

import argparse
import json
import uuid

from tortoise.sdk import TortoiseSDK

# Stored neighbours that share the probe's vocabulary — one of them marked
# negative, which is the whole evidence the pre-fix rule needed.
SEEDS = [
    "The draft was written to the staging ledger",
    "The contract was not written to the Postgres record",
    "The probe record was written by the harness",
    "The retry policy was written in 2025 without review",
]

# The issue's probe, verbatim.
PROBE = ("Record durability probe 2026-12-06: this exact claim must appear in "
         "the Postgres record")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--namespace", required=True)
    ns = ap.parse_args().namespace
    sdk = TortoiseSDK(namespace=f"tortoise_test_15452_{ns}")
    tag = uuid.uuid4().hex[:6]
    for seed in SEEDS:
        sdk.create_entity("point", f"{seed} ({tag})", pointKind="statement")

    probe = sdk.create_entity("point", PROBE, pointKind="statement")
    stored = probe["connections"]["stored"]
    print(f"namespace={ns}  rows_scanned={stored['checked']['rows_scanned']}")
    print("PROBE responds with contradicts =", json.dumps(stored["contradicts"]))
    print("PROBE supports =", json.dumps(
        [(r["relation"], r["reason"]) for r in stored["supports"]]))

    first = sdk.create_entity("point", f"The {tag} battery is replaceable.",
                              pointKind="statement")
    second = sdk.create_entity("point", f"The {tag} battery is not replaceable.",
                               pointKind="statement")
    twin = [r for r in second["connections"]["stored"]["contradicts"]
            if r["candidate"] == first["identity"]["id"]]
    print("STATED OPPOSITION contradicts =", json.dumps(twin))
    sdk.close()


if __name__ == "__main__":
    main()
