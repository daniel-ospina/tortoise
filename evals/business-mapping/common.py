"""Shared harness for the biz suite: one Jev call shape, one scorer, two failure classes.

Design note: Jev is a TYPED-DECISION model. It may only return a
value inside the schema we hand it, so every question here is a closed `choice` with named
criteria. Nothing is asked in free text. The model labels; the caller does mechanics.
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))

# ⛔ A CREDENTIAL IS NOT A HARD IMPORT DEPENDENCY (#14978 review round 9, finding 3).
# This `open()` used to run at MODULE SCOPE, so `import common` raised
# `FileNotFoundError` on any box without JEV credentials — including the offline legs
# whose own docstring promises "here it is simulated so the eval runs offline".
# `evals/claim-relations/run.py` already guarded the same file (`jev_decider()` returns
# `None`); this mirrors it, so the two suites share one posture instead of disagreeing.
try:
    with open(os.path.expanduser("~/.pi/agent/jev-config.json")) as _fh:
        CFG = json.load(_fh)
except (OSError, ValueError):
    CFG = {}

#: The data files sit BESIDE this module, not in a nested `evals/` directory.
# ⛔ THE PATH WAS WRONG (#14978 review round 9, finding 4). `load()` joined
# `HERE, "evals", name` — a leftover from the layout before `evals/business-mapping/`
# moved — so it looked for `evals/business-mapping/evals/03-constraints.json`, which
# does not exist. All four runners call `load()` at IMPORT, so every one of them died
# with `FileNotFoundError` before doing anything: the 98-item specification could not
# be run by anyone, including the command `evals/README.md` documents.
_DATA_DIR = HERE


def load(name):
    with open(os.path.join(_DATA_DIR, name)) as fh:
        return json.load(fh)


def jev(state, questions, timeout=120, tries=3):
    """One round trip. All questions answered together (Jev's cost model makes batching free)."""
    # ⛔ A MISSING CREDENTIAL IS NAMED, NOT RETRIED (#14978 review round 10, finding 7).
    # With `CFG` empty the loop below raised `KeyError('endpoint')` wrapped in
    # "jev failed after 3 tries" — an unnamed defect that burned ~9 s of backoff before
    # saying nothing actionable. The read is guarded at import (so the OFFLINE legs run
    # without credentials); this is the named failure for the legs that need a model.
    for key in ("endpoint", "apiKey"):
        if not CFG.get(key):
            raise RuntimeError(
                "no JEV credentials: ~/.pi/agent/jev-config.json must define %r "
                "(the offline legs of this suite do not call jev())" % key)
    body = {"model": CFG.get("model") or "jev-latest", "state": state, "questions": questions}
    last = None
    for n in range(tries):
        try:
            req = urllib.request.Request(
                CFG["endpoint"], data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer {}".format(CFG["apiKey"])})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                o = json.load(r)
            return {k: (o.get("answers", {}).get(k) or {}) for k in questions}, o.get("model")
        except Exception as e:
            last = e
            time.sleep(1.5 * (n + 1))
    raise RuntimeError("jev failed after %d tries: %r" % (tries, last))


def pmap(fn, items, workers=6):
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))


ABSTAIN = {"nothing", "none"}


def score(section, rows, positive=("conflict", "replace"), abstain="nothing", extra_ok=None):
    """Two failure classes, counted apart, because they cost different things.

    FALSE ASSERTION  - a positive decision where the label is `nothing` (or `none`).
                       The fragility cost: belief moves on a pair nobody contested.
    FALSE ABSTENTION - `nothing` where the label is a clear positive. The uselessness cost.

    `arguable: true` items are EXCLUDED from both counts and reported separately: a label
    with two defensible answers must not be scored as an error for taking the other one.
    """
    band = defaultdict(lambda: [0, 0])
    fa, fab, arg, sub = [], [], [], []
    ok = 0
    for r in rows:
        want, pred = r["want"], r["pred"]
        acceptable = {want}
        if extra_ok:
            acceptable |= extra_ok(r)
        good = pred in acceptable
        ok += good
        band[r["band"]][1] += 1
        band[r["band"]][0] += good
        if r.get("arguable"):
            arg.append(r)
            continue
        if pred != abstain and want == abstain:
            fa.append(r)
        elif pred == abstain and want != abstain:
            fab.append(r)
        elif pred != want:
            sub.append(r)
    n = len(rows)
    return {
        "section": section, "n": n, "ok": ok, "acc": round(ok / n, 3) if n else None,
        "bands": {k: {"ok": v[0], "n": v[1]} for k, v in sorted(band.items())},
        "false_assertion": fa, "false_abstention": fab, "arguable": arg,
        "substitution": sub,
    }


def show(section, s, note=""):
    line = "%-13s %2d/%2d = %3.0f%%   %s" % (
        s["section"], s["ok"], s["n"], 100 * s["acc"],
        "  ".join("%s %d/%d" % (k, v["ok"], v["n"]) for k, v in s["bands"].items()))
    print(line + ("   " + note if note else ""))
    print("              false-assertion=%d  false-abstention=%d  wrong-label(neither)=%d  "
          "arguable(excluded)=%d"
          % (len(s["false_assertion"]), len(s["false_abstention"]), len(s["substitution"]),
             len(s["arguable"])))
    for r in s["false_assertion"]:
        print("   ! asserted %-10s on %s [%s] %s" % (r["pred"], r["id"], r["band"], r.get("_hint", "")[:70]))
    for r in s["false_abstention"]:
        print("   ~ abstained on {} [{}] want={} {}".format(r["id"], r["band"], r["want"], r.get("_hint", "")[:70]))
    for r in s["substitution"]:
        print("   x wrong     %-10s %s want=%s" % (r["pred"], r["id"], r["want"]))
    for r in s["arguable"]:
        print("   ? arguable {} pred={} want={} also={}".format(r["id"], r["pred"], r["want"], r.get("also")))


def dump(name, payload):
    # ⛔ `res/` IS THE RUNNER'S OUTPUT DIRECTORY AND IT IS NOT COMMITTED (#14978 review
    # round 9, findings 2 and 5). `dump()` used to `open()` into it without creating it,
    # so a documented run paid for every model call and THEN raised `FileNotFoundError`
    # at the last step — losing the results it had just bought.
    out_dir = os.path.join(HERE, "res")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name)
    with open(path, "w") as fh:
        json.dump(payload, fh, indent=1)
    return path


# ── deterministic helpers shared by more than one section ────────────────────────────────
CHANGE_WORDS = ("now", "no longer", "instead", "moved", "moves", "changed", "switched",
                "switch", "replaced", "revised", "corrected", "actually", "updated",
                "cancelled", "canceled", "resigned", "left the company")


def has_change_word(*texts):
    t = " ".join(texts).lower()
    return any(w in t for w in CHANGE_WORDS)


UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
}
_NUM = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)(?![\w])")
_COMPOUND = re.compile(r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)[- ]"
                       r"(one|two|three|four|five|six|seven|eight|nine)\b", re.I)
_WORD = re.compile(r"\b(" + "|".join(sorted(UNITS, key=len, reverse=True)) + r")\b", re.I)


def normalize_numbers(text):
    """Rewrite English number words as digits so ONE parser reads both spellings.

    'Twenty-five' is a compound and must be read before its parts, or it lands as 20 and 5.
    """
    t = _COMPOUND.sub(lambda m: str(UNITS[m.group(1).lower()] + UNITS[m.group(2).lower()]), text)
    t = _WORD.sub(lambda m: str(UNITS[m.group(1).lower()]), t)
    return t


def numbers(text):
    """Digits (incl. thousands separators) and English number words up to 100.

    This is the arithmetic leg's only lexical dependency, and it is deliberately dumb:
    the design record's finding is that the model must not do the sum, so the numbers have
    to come out of the text by a rule that is inspectable and identical on every run.
    """
    out = []
    for m in _NUM.finditer(normalize_numbers(text)):
        with contextlib.suppress(ValueError):
            out.append(float(m.group(1).replace(",", "")))
    return out


def amounts(text):
    """Numbers tagged with the currency/percent/unit they carry, in reading order."""
    out = []
    for m in re.finditer(
            r"(?P<v>\d[\d,]*(?:\.\d+)?)\s*(?P<u>%|percent|GBP|EUR|USD|seats?|heads?|"
            r"engineers?|people|staff|days?|FTE)", normalize_numbers(text), re.I):
        out.append({"v": float(m.group("v").replace(",", "")), "u": m.group("u").lower()})
    return out
