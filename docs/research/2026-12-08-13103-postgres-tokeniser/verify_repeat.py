"""Verify this lane's claim: the 19:15Z repeat run is rank-identical to the committed 12:06Z run."""

import json
import sys

D = "docs/research/2026-12-08-13103-postgres-tokeniser/"
with open(D + "artifact.json") as fh:
    A = json.load(fh)
with open(D + "artifact-repeat.json") as fh:
    B = json.load(fh)
fails: list[str] = []
checks = 0


def ck(name: str, ok: bool) -> None:
    global checks
    checks += 1
    if not ok:
        fails.append(name)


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
# the four M3-committed numbers must still be the committed values
v = A["verdict"]["recall_at_3"]
ck("M3 falkordb/tokens_off=0.7133", v["falkordb/tokens_off"] == 0.7133)
ck("M3 falkordb/tokens_on=0.9633", v["falkordb/tokens_on"] == 0.9633)
ck("M3 pg/tokens_off=0.7267", v["pg/tokens_off"] == 0.7267)
ck("M3 pg/native=0.9633", v["pg/native"] == 0.9633)
ck("pg/tokens_on=0.9500", v["pg/tokens_on"] == 0.95)
ck("headline p=0.5572", A["verdict"]["shipped_vs_postgres"]["mcnemar_p_two_sided"] == 0.5572)
ck("headline delta=-1.33", A["verdict"]["shipped_vs_postgres"]["delta_pts"] == -1.33)

print(f"rank values compared: {ranks_total}")
print(f"checks: {checks}, failed: {len(fails)}")
for f in fails:
    print("  FAIL:", f)
sys.exit(1 if fails else 0)
