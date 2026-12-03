"""Run the claim-relations eval against the BUILT legs, not against a prototype.

Two modes, and the difference between them is the point:

* **deterministic** (the default, and the only mode CI can run) — the arithmetic leg
  from :mod:`tortoise.constraint_incompatibility` plus the guards in
  ``decide()`` below. No credentials, no network, no model.
* **``--with-model``** — the same legs, with a closed-choice decider answering only
  "what is the second claim doing" and "can this thing hold one value". The model
  never decides the verdict; it supplies what the graph cannot, and the guards keep
  the authority over what is written.

⛔ The two failure types are counted APART and never averaged. See ``cases.json``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO))

from tortoise.constraint_incompatibility import check_pair  # noqa: E402
from tortoise.declared_constraints import ConstraintSpec  # noqa: E402

CASES = json.loads((HERE / "cases.json").read_text())
CHANGE_WORDS = (
    "now", "no longer", "moved", "moves", "relocated", "changed", "changes",
    "switched", "switch", "instead", "actually", "updated", "replaced",
    "revised", "corrected", "cancelled", "canceled", "has moved", "has relocated",
)

#: The declared rules a case may name. ⛔ The eval supplies these as DATA — never
#: inferred from the wording — which is the whole point of the pack-declaration seam:
#: a business rule is stated once, by the pack, and the engine reads it.
CONSTRAINTS = {
    "capacity_seats": [ConstraintSpec(
        id="licence-seats", kind="capacity", on="dev:licence", bound=20,
        # KEY = capacity unit, VALUE = the demand unit that counts against it
        # (#14924 review F4 — the same direction the shipped template declares).
        unit="seat", capacity_by_unit={"seat": "person"})],
    "pick_one": [ConstraintSpec(
        id="one-pick-per-slot", kind="singleOwner", on="decision:pick")],
    # ⛔ `budget_100` was ADMITTED and never DEFINED (#14978 review F6):
    # `cases.json:83` labels `conflict-006` with it and `cases.json:13` names it as
    # legal, but `CONSTRAINTS.get("budget_100", ())` returned `()` — so the case whose
    # `why` says *"one budget, 130%"* was decided by the IMPLICIT share rule and never
    # exercised the declared rule it claims to test. A label naming a rule that does
    # not exist is a false PASS in the eval that is itself the evidence artifact.
    "budget_100": [ConstraintSpec(
        id="budget-100", kind="sumBound", on="team:budget", bound=100,
        unit="pct", comparator="<=", scope=("period",))],
    # ⛔ AND ONE THAT ONLY THE DECLARED RULE CAN DECIDE (#14978 review round 4,
    # finding 4). `budget_100` was DEFINED for review F6, but the implicit share rule
    # runs first and wins every case it can see — so disabling `_declared_verdict`
    # entirely left the suite passing all declared-`sumBound` cases. A bound TIGHTER
    # than the implicit 100 is the only shape that reaches the declaration, because
    # 70 % of one pool is not over 100 and the pack's 50 % ceiling is what makes the
    # pair impossible. `conflict-041` is that case.
    "budget_50": [ConstraintSpec(
        id="budget-50", kind="sumBound", on="team:budget", bound=50,
        unit="pct", comparator="<=", scope=("period",))],
}

#: ⛔ A LABEL NAMING A RULE THAT DOES NOT EXIST IS A FALSE PASS (#14978 review F6).
#: `conflict-006` names `budget_100`; before this guard, `CONSTRAINTS.get(...)`
#: returned `()` and the case fell through to the IMPLICIT share rule — still scored
#: `conflict`, so the score never noticed the declared rule it claims to test was
#: absent. The harness refuses to run on a label it cannot resolve, which is the
#: fail-closed form: an unexercised declaration must redden, never quietly pass.
_UNRESOLVED = {str(c.get("constraint")) for c in CASES["items"]
               if c.get("constraint")} - set(CONSTRAINTS) - {"none"}
if _UNRESOLVED:
    raise SystemExit(
        "claim-relations: cases name constraint(s) this harness does not define: "
        f"{sorted(_UNRESOLVED)} — the case would be decided by the implicit rule "
        "and the declared rule it claims to test would never run")


def change_word(a: str, b: str) -> bool:
    text = f"{a} {b}".lower()
    return any(word in text for word in CHANGE_WORDS)


def decide(case: dict, model: dict | None) -> tuple[str, str]:
    """The verdict, and why. Guards live HERE, not in a prompt."""
    verdict = check_pair(case["a"], case["b"],
                         constraints=CONSTRAINTS.get(case.get("constraint") or "", ()))
    if verdict is not None:
        return "conflict", f"arithmetic: {verdict.expression}"

    if model is None:
        return "nothing", "deterministic legs only: nothing to compute, nothing asserted"

    act = model.get("act")
    # ⛔ A collection can only ever be ADDED to. "We need SSO" and "we also need SCIM"
    # do not compete, whatever a decider answers about their wording.
    if act in ("adds", "restates", "possibility") or model.get("shared") == "different":
        return "nothing", f"act={act}"
    # ⛔ A hedge, a report of what someone said, or a taste does not deny a fact.
    if model.get("stance") in ("hedged", "reported", "taste"):
        return "nothing", f"stance={model.get('stance')}"
    if act == "updates":
        if case.get("author") == "same" and change_word(case["a"], case["b"]):
            return "replace", "same author and the text says it changed"
        # ⛔ A replacement has to be ARGUED by the statements. Arrival order is never
        # an argument, and two sources disagreeing is a disagreement.
        return "conflict", "claims an update without the standing to make one"
    if act == "denies":
        # ⛔ A DENIAL IS A DENIAL even when the pair is "the same topic" rather than one
        # tight slot: "All vendors on the list are cheap" / "Vendor A is not cheap" is
        # decided by the universal, and the decider already says `denies` for it. The
        # earlier guard read `shared == "same_topic"` and returned nothing — it threw
        # away the decider's correct answer, and the "same topic" signal belongs to the
        # `adds`/`neither` branches (a second ASPECT is an addition, a second VALUE for
        # one thing is a denial).
        return "conflict", "denies what the other asserts"
    return "nothing", "neither"


def jev_decider():
    """The closed-choice rung, or ``None`` when this box has no credentials."""
    try:
        config = json.loads(Path(os.path.expanduser("~/.pi/agent/jev-config.json")).read_text())
    except Exception:
        return None
    import urllib.request

    questions = {
        "shared": {"type": "choice",
                   "instructions": "Do A and B talk about the same single thing?",
                   "criteria": {
                       "same_single_thing": "one location, owner, date, pick, amount or licence",
                       "same_topic": "the same subject but different aspects of it",
                       "different": "different things, or one word used for different things"}},
        "stance": {"type": "choice",
                   "instructions": "How is each side stated?",
                   "criteria": {
                       "asserted": "both state something as the case",
                       "hedged": "one is hedged or uncertain",
                       "reported": "one reports what someone else said",
                       "taste": "one is an opinion or preference"}},
        "act": {"type": "choice",
                "instructions": "What is the second one doing to the first?",
                "criteria": {
                    "denies": "it says the first is not so",
                    "updates": "it says the thing has changed since",
                    "restates": "it says the same thing",
                    "adds": "it adds another item to a set",
                    "possibility": "it names something that could happen",
                    "neither": "none of these"}}}

    def ask(case: dict) -> dict:
        body = {"model": config.get("model") or "jev-latest",
                "state": {"a": case["a"], "b": case["b"],
                          "said_by": ("the same person" if case.get("author") == "same"
                                      else "two different sources")},
                "questions": questions}
        request = urllib.request.Request(
            config["endpoint"], data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {config['apiKey']}"})
        with urllib.request.urlopen(request, timeout=120) as response:
            answers = (json.load(response).get("answers") or {})
        return {key: (answers.get(key) or {}).get("choice")
                for key in ("shared", "stance", "act")}
    return ask


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-model", action="store_true",
                        help="use the closed-choice rung (needs ~/.pi/agent/jev-config.json)")
    parser.add_argument("--json", action="store_true", help="machine-readable summary")
    args = parser.parse_args()

    ask = jev_decider() if args.with_model else None
    if args.with_model and ask is None:
        print("no jev config on this box — run without --with-model", file=sys.stderr)
        return 2

    rows = []
    for case in CASES["items"]:
        model = ask(case) if ask else None
        verdict, why = decide(case, model)
        rows.append({**case, "pred": verdict, "why": why, "model": model})

    bands = defaultdict(lambda: [0, 0])
    for row in rows:
        bands[row["band"]][1] += 1
        bands[row["band"]][0] += row["pred"] == row["want"]
    false_assertion = [r for r in rows if r["pred"] != "nothing"
                       and r["want"] == "nothing" and r["band"] in ("subtle", "trap")]
    false_abstention = [r for r in rows if r["pred"] == "nothing"
                        and r["want"] != "nothing" and r["band"] in ("clear", "serendipity")]
    ok = sum(1 for r in rows if r["pred"] == r["want"])

    if args.json:
        print(json.dumps({
            "mode": "with-model" if ask else "deterministic",
            "items": len(rows), "correct": ok,
            "accuracy": round(ok / len(rows), 4),
            "bands": {k: {"correct": v[0], "items": v[1]} for k, v in bands.items()},
            "false_assertion": [r["id"] for r in false_assertion],
            "false_abstention": [r["id"] for r in false_abstention],
        }, indent=1))
        return 0

    print(f"mode: {'with-model' if ask else 'deterministic'}   {ok}/{len(rows)} = {ok / len(rows):.0%}")
    for band, (correct, total) in sorted(bands.items()):
        print(f"  {band:<12} {correct}/{total}")
    print(f"  false assertion (fragility) {len(false_assertion)}   "
          f"false abstention (uselessness) {len(false_abstention)}")
    for row in false_assertion + false_abstention:
        print(f"    x want={row['want']:<8} got={row['pred']:<8} [{row['band']:<11}] "
              f"{row['a'][:38]!r} / {row['b'][:38]!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
