"""Section D — weakening an argument: which PART does the attacker attack?

Two legs, both one call per item:

  plain  one 4-way choice: rebut / undermine / undercut / none
  struct two questions: does the attacker bear on THIS conclusion at all, and if so which part does it
         attack? Code then applies: bears=no -> none; otherwise the named part. The point of the
         refinement is that `none` is a claim about RELEVANCE, while the three attack types are a
         claim about LOCATION, and one question forces the model to trade them against each other.

This is a separate section on purpose: undercut lives on the LINK (premise -> conclusion), so it is
not reachable by the pair comparison the other three sections use (DESIGN-RECORD §1 Unit A / Unit B;
MECHANISM-GRID measured pairwise at 2/3 undercuts and passage-level at 3/3).
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import common as C

D = C.load("04-weakening.json")
ITEMS = D["items"]

PLAIN = {"attack": {"type": "choice",
                    "instructions": ("The PREMISE is offered as a reason for the CONCLUSION. What does the "
                                     "ATTACKER do to that argument?"),
                    "criteria": {
                        "rebut": "the attacker says the conclusion is not so",
                        "undermine": "the attacker says the premise is not so; it does not touch the inference",
                        "undercut": ("the attacker accepts the premise but says it does not carry the "
                                     "conclusion - a cost, a counter-consideration, a value ordering or a "
                                     "feasibility limit the inference ignored"),
                        "none": ("the attacker neither attacks the premise, the conclusion, nor the "
                                 "inference: it is irrelevant, it agrees, or it adds a separate reason")}}}

# The taxonomy correspondence, applied in code so the model never has to hold two vocabularies at
# once: a premise attack IS an undermine, a conclusion attack IS a rebut, an inference attack IS an
# undercut (DESIGN-RECORD §4, ASPIC+).
PART_TO_TYPE = {"premise": "undermine", "conclusion": "rebut", "inference": "undercut", "none": "none"}

STRUCT = {"bears": {"type": "choice",
                    "instructions": ("Does the ATTACKER bear on THIS conclusion at all - would accepting it "
                                     "change how strongly the premise supports this conclusion?"),
                    "criteria": {"yes": "it bears on this conclusion or on the step that reaches it",
                                 "no": ("it does not: it is about a different claim, it agrees, it adds a "
                                        "separate reason, or it is merely about the same subject")}},
          "part": {"type": "choice",
                   "instructions": "Which part of the argument does the attacker attack?",
                   "criteria": {"premise": "it says a premise is not so",
                                "conclusion": "it says the conclusion is not so",
                                "inference": ("it accepts the premise and attacks the step from premise to "
                                              "conclusion: a cost, a counter-consideration, a value ordering, "
                                              "a feasibility limit"),
                                "none": "it attacks no part of this argument"}}}


def run(name):
    def one(it):
        state = {"premise": it["premise"], "conclusion": it["conclusion"], "attacker": it["attacker"]}
        if name == "plain":
            ans, model = C.jev(state, PLAIN)
            pred = ans["attack"].get("choice")
            conf = ans["attack"].get("confidence")
        else:
            ans, model = C.jev(state, STRUCT)
            bears, part = ans["bears"].get("choice"), ans["part"].get("choice")
            pred = "none" if bears == "no" else PART_TO_TYPE.get(part, "none")
            conf = ans["part"].get("confidence")
        return {**it, "pred": pred, "model_said": {k: v.get("choice") for k, v in ans.items()},
                "conf": conf, "_hint": it["attacker"][:70], "_model": model}

    rows = C.pmap(one, ITEMS, workers=4)
    s = C.score("weakening/" + name, rows, abstain="none")
    C.show("D-" + name, s)
    return s, rows


if __name__ == "__main__":
    out = {}
    for v in ("plain", "struct"):
        out[v], rows = run(v)
        C.dump(f"weakening-{v}.json",
               {"summary": {k: out[v][k] for k in ("section", "n", "ok", "acc", "bands",
                                                   "false_assertion", "false_abstention",
                                                   "substitution", "arguable")},
                "rows": rows})
    C.dump("weakening-summary.json",
           {k: {"n": v["n"], "ok": v["ok"], "acc": v["acc"], "bands": v["bands"],
                "false_assertion": len(v["false_assertion"]),
                "false_abstention": len(v["false_abstention"]),
                "substitution": len(v["substitution"]),
                "arguable": len(v["arguable"])} for k, v in out.items()})
    print("\nper-item (struct leg):")
    for r in rows:
        flag = "ok " if r["pred"] == r["want"] else ("?  " if r.get("arguable") else "MISS")
        print("  %s %-5s want=%-10s got=%-10s conf=%-5s %s"
              % (flag, r["id"], r["want"], r["pred"],
                 None if r["conf"] is None else round(r["conf"], 2), r["_hint"][:58]))
