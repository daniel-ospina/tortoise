"""Verify the repeat run is DATA-identical to the committed run.

⛔ What this CANNOT do, stated first because it is the dangerous reading: every
identity check below compares the two files, so a *copy* of ``artifact.json``
passes them. This instrument cannot prove the repeat was independently executed.
The one thing it CAN refuse is a copy that carries no run-specific variation —
hence the last block, which requires ``measured_at`` and the timing fields to
DIFFER between the two files. A copy that did not bother to invent coherent,
differing timings is rejected.

Provenance that survives review therefore rests on two things together: the
identity of the measured DATA (checked here) and the divergence of the
run-specific fields (also checked here), with the reviewable corroboration being
that each run's timings are internally coherent with its own ``elapsed_s``.
"""

import json
import sys
from pathlib import Path

D = Path(__file__).resolve().parent
with (D / "artifact.json").open() as fh:
    A = json.load(fh)
with (D / "artifact-repeat.json").open() as fh:
    B = json.load(fh)
fails: list[str] = []
checks = 0


def ck(name: str, ok: bool) -> None:
    global checks
    checks += 1
    if not ok:
        fails.append(name)


# --- the measured data must be identical -------------------------------------
ck("population_digest", A["population_digest"] == B["population_digest"] == "668229a6adeb9d0a")
ck("same population_file", A["population_file"] == B["population_file"])
ck("same ks", A["ks"] == B["ks"])
ck("same arm set", set(A["arms"]) == set(B["arms"]))
ranks_total = 0
for name in A["arms"]:
    ck(f"{name}:ranks", A["arms"][name]["ranks"] == B["arms"][name]["ranks"])
    ranks_total += len(A["arms"][name]["ranks"])
    ck(f"{name}:recall_by_k", A["arms"][name]["recall_by_k"] == B["arms"][name]["recall_by_k"])
ck("comparisons", A["comparisons"] == B["comparisons"])
ck("verdict", A["verdict"] == B["verdict"])

# --- the four M3-committed numbers must still be the committed values --------
v = A["verdict"]["recall_at_3"]
ck("M3 falkordb/tokens_off=0.7133", v["falkordb/tokens_off"] == 0.7133)
ck("M3 falkordb/tokens_on=0.9633", v["falkordb/tokens_on"] == 0.9633)
ck("M3 pg/tokens_off=0.7267", v["pg/tokens_off"] == 0.7267)
ck("M3 pg/native=0.9633", v["pg/native"] == 0.9633)
ck("pg/tokens_on=0.9500", v["pg/tokens_on"] == 0.95)
ck("headline p=0.5572", A["verdict"]["shipped_vs_postgres"]["mcnemar_p_two_sided"] == 0.5572)
ck("headline delta=-1.33", A["verdict"]["shipped_vs_postgres"]["delta_pts"] == -1.33)

# --- it must be a DIFFERENT measurement, not the same file twice -------------
ck("measured_at differs (a repeat, not a copy)", A["measured_at"] != B["measured_at"])
ck(
    "elapsed_s differs on >=1 arm",
    any(A["arms"][n]["elapsed_s"] != B["arms"][n]["elapsed_s"] for n in A["arms"]),
)
ck(
    "ms_per_query differs on >=1 arm",
    any(A["arms"][n]["ms_per_query"] != B["arms"][n]["ms_per_query"] for n in A["arms"]),
)

print(f"rank values compared: {ranks_total}")
print(f"checks: {checks}, failed: {len(fails)}")
for f in fails:
    print("  FAIL:", f)
sys.exit(1 if fails else 0)
