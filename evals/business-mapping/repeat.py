"""Run the headline leg of each section several times, because Jev is not deterministic.

A single pass of a 30-item suite cannot distinguish a 1-item mechanism difference from sampling
noise, and quoting one pass as if it were exact is how an eval flatters a mechanism. This prints
mean / min / max over N passes and NAMES the items that flip, so the report can say which
comparisons the suite can actually resolve.
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import json
import os
import statistics
import sys

import run_constraints
import run_entities
import run_relations
import run_weaken

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3
JOBS = [
    ("A/plain", lambda: run_entities.run("plain")[0]),
    ("B/open", lambda: run_relations.run("open")[0]),
    ("B/openD", lambda: run_relations.run("openD")[0]),
    ("C/base", lambda: run_constraints.run("base")[0]),
    ("C/decl", lambda: run_constraints.run("decl")[0]),
    ("D/struct", lambda: run_weaken.run("struct")[0]),
    ("A/near", lambda: run_entities.run("near")[0]),
    ("B/decl", lambda: run_relations.run("decl")[0]),
    ("B/declT", lambda: run_relations.run("declT")[0]),
    ("C/baseC", lambda: run_constraints.run("baseC")[0]),
    ("D/plain", lambda: run_weaken.run("plain")[0]),
]

out = {}
for name, fn in JOBS:
    accs, ids = [], []
    for _ in range(N):
        s = fn()
        accs.append(s["ok"])
        ids.append({r["id"]: r["pred"] for r in s["false_assertion"] + s["false_abstention"] +
                    s["substitution"]})
    allids = set().union(*[set(d) for d in ids])
    flip = sorted(i for i in allids if len({d.get(i) for d in ids}) > 1)
    key = "--".join(sorted(allids))
    out[name] = {"n": s["n"], "ok": accs, "mean": round(statistics.mean(accs), 2),
                 "min": min(accs), "max": max(accs), "wrong_ids": key, "flipped": flip}
    print("%-9s n=%d  ok per pass=%s  mean=%.1f  [%d..%d]  items ever-wrong=%s  flips=%s"
          % (name, s["n"], accs, statistics.mean(accs), min(accs), max(accs),
             key or "-", flip or "-"))
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "res",
                       "repeat.json"), "w") as _fh:
    json.dump(out, _fh, indent=1)
