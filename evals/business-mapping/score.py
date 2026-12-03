"""Aggregate every leg's summary into one table. Run after the four section runners.

    cd evals/business-mapping && python3 run_entities.py && python3 run_relations.py \
        && python3 run_constraints.py && python3 run_weaken.py && python3 score.py
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, "res")

ORDER = [("A", "entities", "A — business entity extraction", ("plain", "near")),
         ("B", "relations", "B — declared relation, direction, cardinality",
          ("open", "openD", "decl", "declT")),
         ("C", "constraints", "C — business-logic constraints", ("base", "baseC", "decl")),
         ("D", "weakening", "D — weakening an argument", ("plain", "struct"))]


def cnt2(v):
    return v if isinstance(v, int) else len(v or [])


def main():
    print("| section | leg | n | acc | false assertion | false abstention | wrong label |")
    print("|---|---|---|---|---|---|---|")
    for sec, name, title, legs in ORDER:  # noqa: B007 — used below in two loops
        for leg in legs:
            path = os.path.join(RES, f"{name}-{leg}.json")
            if not os.path.isfile(path):
                continue
            with open(path) as fh:
                s = json.load(fh)["summary"]
            def cnt(v):
                return v if isinstance(v, int) else len(v or [])
            fa, fab = cnt(s.get("false_assertion")), cnt(s.get("false_abstention"))
            sub = cnt(s.get("substitution"))
            print("| %s | %s | %d | %d/%d = %.0f%% | %d | %d | %d |"
                  % (sec, leg, s["n"], s["ok"], s["n"], 100 * s["acc"], fa, fab, sub))
    print()
    # direction / combined for the relation legs
    for leg in ("open", "openD", "decl", "declT"):
        path = os.path.join(RES, f"relations-{leg}.json")
        if os.path.isfile(path):
            with open(path) as fh:
                p = json.load(fh)
            d = p["direction"]
            c = p["combined"]
            print("- relations/%s: direction %d/%d, cardinality %d/%d, COMBINED relation+"
                  "direction %d/%d" % (leg, d[0], d[1], d[2], d[3], c[0], c[1]))
    print()
    for sec, name, title, legs in ORDER:  # noqa: B007 — used below in two loops
        best = None
        for leg in legs:
            path = os.path.join(RES, f"{name}-{leg}.json")
            if os.path.isfile(path):
                with open(path) as fh:
                    s = json.load(fh)["summary"]
                if best is None or s["acc"] >= best[1]["acc"]:
                    best = (leg, s)
        if best:
            print("%s  best leg = %-7s %d/%d = %.0f%%  fa=%d fab=%d"
                  % (title, best[0], best[1]["ok"], best[1]["n"], 100 * best[1]["acc"],
                     cnt2(best[1].get("false_assertion")), cnt2(best[1].get("false_abstention"))))


if __name__ == "__main__":
    main()
