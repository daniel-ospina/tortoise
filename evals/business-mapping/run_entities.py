"""Section A — business entity extraction: layer first, then the declared kind.

Two legs, both one round trip per item, so the only variable is the criteria text:

  plain  the kind criteria are the business definitions from the eval's label_schema
  near   the same + the confusions the PACKS THEMSELVES declare as nearMisses, rendered
         as "do not confuse with" lines, + an explicit pronoun/stance guard on `none`

The refinement question: does supplying the pack's own nearMiss declarations as criteria
recover the person/role, team/organisation and budget/percentage classes, and does it cost
anything on the cases that were already right?
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import re

import common as C

D = C.load("01-entities.json")
ITEMS = D["items"]
LABELS = D["label_schema"]

# What each business label IS in the graph — the mapping a pack would carry.
DECLARED = {
    "person": "Subject naturalPerson", "group": "Subject team",
    "position": "Subject role", "organisation": "Subject organization",
    "product": "product-strategy:product", "customerAccount": "product-strategy:customer",
    "marketSegment": "product-strategy:customerSegment", "contract": "core agreement",
    "budgetCommitment": "UNDECLARED (closest core: target)",
    "programme": "venture:program", "project": "core Project", "tranche": "venture:tranche",
    "holding": "venture:investment", "allocationTarget": "portfolio:allocationTarget",
    "mandate": "portfolio:mandate", "incident": "dev:incident",
    "policyStandard": "core standard", "percentage": "value shape percent (NOT a node)",
    "amount": "value shape money (NOT a node)", "none": "no node",
}

# The pack declarations this suite is testing against (kindDefs.nearMisses), restated as
# guidance rather than as a vocabulary change.
NEAR = (
    "A job title, office or function ('head of platform', 'the account owner') is a POSITION, "
    "never a person: the human is linked to it separately. "
    "A body of people inside one company ('the Platform Engineering team', 'the platform team', "
    "'the legal team') is a GROUP; a whole company named with a corporate identity is an ORGANISATION. "
    "A proportion ('32%', '12% of the budget') is a PERCENTAGE and a sum ('400,000 GBP') is an "
    "AMOUNT: both are VALUES, never the thing they are a proportion of. A pot of money with a "
    "purpose and a period ('the FY26 platform budget') is a BUDGETCOMMITMENT. "
    "A funded envelope that draws tranches ('the Atlas programme') is a PROGRAMME; an internal "
    "piece of delivery with a schedule ('the Q3 data-migration project') is a PROJECT. "
    "A specific buying organisation is a CUSTOMERACCOUNT; a class of buyers ('mid-market "
    "retailers') is a MARKETSEGMENT. A stake someone holds ('our 4.2% stake in Halcyon') is a "
    "HOLDING. A scheduled slice of a facility is a TRANCHE."
)
NONE_GUARD = (
    "Answer NONE when the span names no thing at all: a pronoun ('we', 'it', 'they'), a stance or "
    "judgement ('too small', 'important'), or an abstraction with no declared kind ('growth'). "
    "A pronoun is not a group, and a judgement is not an entity."
)


def q(variant):
    crit = {k: v for k, v in LABELS.items() if k != "none"}
    if variant == "near":
        crit["none"] = LABELS["none"] + ". " + NONE_GUARD
    else:
        crit["none"] = LABELS["none"]
    return {
        "layer": {"type": "choice",
                  "instructions": "What sort of thing does the span name?",
                  "criteria": {"who": "a person or a body of people",
                               "position": "a job title or office",
                               "org": "an organisation",
                               "thing": "a business object that can be owned, funded or held",
                               "quantity": "a number, percentage or sum of money",
                               "nothing": "no thing is named: a pronoun, a stance, an abstraction"}},
        "kind": {"type": "choice",
                 "instructions": ("Which kind is the span? Pick the declared kind that fits; "
                                  "pick a value kind when the span is a quantity rather than a thing."
                                  + (" " + NEAR if variant == "near" else "")),
                 "criteria": crit},
    }


def accepts(it):
    """A label is acceptable if it is the primary label or the second defensible one named in `also`."""
    out = set()
    also = (it.get("also") or "").lower()
    for lab in LABELS:
        if re.search(r"\b" + re.escape(lab.lower()) + r"\b", also):
            out.add(lab)
    if "core `target`" in also:
        out.add("target")
    return out


def run(variant):
    Q = q(variant)

    def one(it):
        ans, model = C.jev({"sentence": it["text"], "span_asked_about": it["target"]}, Q)
        return {"id": it["id"], "text": it["text"], "target": it["target"],
                "pred": ans["kind"].get("choice"), "layer": ans["layer"].get("choice"),
                "conf": ans["kind"].get("confidence"), "_model": model}

    rows = C.pmap(one, ITEMS)
    by_id = {r["id"]: r for r in rows}
    merged = []
    for it in ITEMS:
        r = dict(it)
        r.update(by_id[it["id"]])
        r["_hint"] = it["text"][:60] + " -> " + it["target"][:30]
        merged.append(r)
    s = C.score("entities/" + variant, merged, extra_ok=lambda r: accepts(r))
    s["undeclared_labels_hit"] = sorted({r["pred"] for r in merged
                                         if r["pred"] in ("budgetCommitment", "policyStandard")})
    C.show("A-" + variant, s, note="model={}".format(rows[0]["_model"]))
    return s, merged


if __name__ == "__main__":
    out = {}
    for v in ("plain", "near"):
        out[v], rows = run(v)
        C.dump(f"entities-{v}.json", {"summary": {k: out[v][k] for k in
                                                    ("section", "n", "ok", "acc", "bands")},
                                        "rows": rows})
    print("\nper-item table (near leg):")
    for r in rows:
        flag = "ok " if r["pred"] == r["want"] else ("?  " if r.get("arguable") else "MISS")
        print("  %s %-6s want=%-17s got=%-17s layer=%-9s conf=%s  %s"
              % (flag, r["id"], r["want"], r["pred"], r["layer"],
                 None if r["conf"] is None else round(r["conf"], 2), r["_hint"][:44]))
    C.dump("entities-summary.json", {k: {kk: v[kk] for kk in ("n", "ok", "acc", "bands",
                                                              "false_assertion", "false_abstention",
                                                              "arguable")}
                                     for k, v in out.items()})
