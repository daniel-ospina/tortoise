"""Section B — declared-relation selection: predicate, direction, cardinality.

The ontology's rule is that a model chooses among DECLARED options and never invents a predicate
(§8; CONVERGENCE 'structural edges'). Two things can vary independently, so they are measured
independently — that is the point of the four legs:

            candidate set        direction comes from
  open      all declared         the MODEL (reads the English)
  openD     all declared         the DECLARATION (fromKind -> toKind)
  decl      filtered by endpoints  the DECLARATION
  declT     filtered + tightened related/none criteria   (a prose refinement, measured and rejected)

`dir` labels the DECLARED ENDPOINT ORDER, not the declaration's `direction` token — see the eval's
`dir_convention_note`. Cardinality is always a declaration lookup, never a judgement.
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import os
from pathlib import Path

import common as C
import yaml

D = C.load("02-relations.json")
ITEMS = D["items"]
# ⛔ NO PERSONAL ABSOLUTE PATH (#14978 review round 9, finding 6). The default used to
# be `/Users/danielospina/Documents/GitHub/tortoise/.worktrees/fix-14924` — a private
# home layout and a dead worktree name, shipped in a public repo. It raised
# `FileNotFoundError` on the first leg for every reader who did not export
# `TORTOISE_REPO`, which is the documented quick-start. Resolved from this file
# instead: `evals/business-mapping/` → repo root is two parents up.
REPO = os.environ.get("TORTOISE_REPO") or str(Path(__file__).resolve().parents[2])

GLOSS = {
    "performs": "a subject carries out an event",
    "produces": "an event brings forth an artifact (object or point)",
    "uses": "an event consumes an object as input",
    "authoredBy": "a document was written by a subject (named from the document)",
    "ownedBy": "accountability: an entity is owned by a subject (RACI Accountable)",
    "managedBy": "operational responsibility: an entity is run by a subject (RACI Responsible)",
    "hasMember": "an organisation has a subject as a member (named from the org)",
    "holdsRole": "a subject occupies a role",
    "memberOf": "a subject is a member of a body (named from the member) - CANONICAL membership",
    "reportsTo": "org hierarchy, subject to subject",
    "participatesIn": "a subject takes part in an event",
    "hasPart": "composition between two objects (whole to part, bidirectional)",
    "related": "a neutral association with no meaning and no direction",
    "dependsOn": "a precondition; the dependent fails if it is absent",
    "references": "one object cites another",
    "wasDerivedFrom": "provenance: one object came from another",
    "decomposesInto": "an epic is broken into issues",
    "implements": "an issue delivers a product feature",
    "deploysTo": "code is deployed to a target",
    "causes": "a defect brought about an incident",
    "fixes": "a pull request resolves a defect",
    "addresses": "aimed at / applies to (scope)",
    "blocks": "one card prevents another from proceeding (schedule)",
    "partOfSprint": "a sprint contains a card (named from the card, declared sprint to card)",
    "assignedTo": "a card is assigned to a person",
    "contains": "a campaign contains a piece of content",
    "distributesVia": "content is distributed through a channel",
    "targets": "a campaign aims at an audience",
    "optimizedFor": "content is tuned for a keyword",
    "competesWith": "a feature contends with a competitor",
    "manifests": "an incident is a symptom of a customer problem",
    "constrainedBy": "an investment is limited by a mandate",
    "boundedBy": "an allocation target is capped by a mandate",
    "marks": "a valuation mark applies to an investment",
    "funds": "a funding agreement provides money to a programme",
    "gatedBy": "a tranche is released only when a condition holds",
    "protects": "an asset shields a programme",
    "producedBy": "an asset was produced by a programme",
    "partOf": "a programme is composed of investments",
    "holds": "an investment is held by a subject",
    "groundedIn": "a rule rests on a rationale",
    "none": "the sentence asserts no relation between the two things",
}

# The prose refinement: the ontology's own warnings about `related` (§3.9) and about what
# abstention means. Measured in the `declT` leg; it did not help.
TIGHT = {
    "related": ("a neutral association that says nothing about HOW they are connected. NOT a way of "
                "saying part-of, member-of, owns, manages or reports-to: where one of those is meant, "
                "that predicate must be used. Never answer `related` because it is the safest bucket."),
    "none": ("no relation is asserted: a mention, a discussion, an opinion or an importance judgement "
             "about a thing, or two things merely mentioned in one sentence, assert no relation."),
}

# Core endpoint layers, rendered from ONTOLOGY §3.6 / §3.7 / §3.8. None = the declaration leaves
# the endpoint open (§3.9 vocabulary-only edges, `related`, `produces`, `dependsOn`).
CORE_ENDS = {
    "performs": ("subject", "event"), "produces": (None, None), "uses": ("event", "object"),
    "authoredBy": ("object", "subject"), "ownedBy": ("object", "subject"),
    "managedBy": ("object", "subject"), "hasMember": ("subject", "subject"),
    "holdsRole": ("subject", "subject"), "memberOf": ("subject", "subject"),
    "reportsTo": ("subject", "subject"), "participatesIn": ("subject", "event"),
    "hasPart": ("object", "object"), "related": (None, None), "dependsOn": (None, None),
    "references": ("object", "object"), "wasDerivedFrom": ("object", "object"),
}

LAYER = {"naturalperson": "subject", "person": "subject", "team": "subject", "group": "subject",
         "role": "subject", "position": "subject"}


def layer(kind):
    if kind in (None, "none"):
        return None
    k = kind.lower()
    if k in LAYER:
        return LAYER[k]
    if "event" in k:
        return "event"
    return "object"


def declared_relations():
    """Load the packs' relation declarations, read-only, from the checkout's own manifests so the
    eval cannot drift from what the repository declares."""
    out = {}
    base = os.path.join(REPO, "packs")
    for ns in sorted(os.listdir(base)):
        path = os.path.join(base, ns, "manifest.yaml")
        if not os.path.isfile(path):
            continue
        with open(path) as fh:
            doc = yaml.safe_load(fh) or {}
        for r in ((doc.get("ontology") or {}).get("relations") or []):
            pred = r.get("predicate")
            if not pred:
                continue
            fk, tk = r.get("fromKind"), r.get("toKind")
            e = out.setdefault(pred, {"predicate": pred, "packs": [], "ends": CORE_ENDS.get(pred),
                                      "cardinality": None, "nearMisses": [], "semantics": None,
                                      "declarationOnly": False, "fromKind": None, "toKind": None})
            e["packs"].append(doc.get("namespace") or ns)
            if r.get("cardinality"):
                e["cardinality"] = r["cardinality"]
            if r.get("nearMisses"):
                e["nearMisses"] = list(r["nearMisses"])
            if r.get("semantics"):
                e["semantics"] = r["semantics"]
            if r.get("declarationOnly") is True:
                e["declarationOnly"] = True
            if fk and tk:
                e["fromKind"], e["toKind"] = fk, tk
                e["ends"] = (layer(fk.split(":")[-1]), layer(tk.split(":")[-1]))
    for p, ends in CORE_ENDS.items():
        out.setdefault(p, {"predicate": p, "packs": ["core"], "ends": ends, "cardinality": None,
                           "nearMisses": [], "semantics": None, "declarationOnly": False,
                           "fromKind": None, "toKind": None})
    return out


DECL = declared_relations()
# A relation a pack marks `declarationOnly` binds no write path on purpose (#2766), so it can never
# be the right answer to "which relation does this sentence assert". pm's retired `onBoard` is the
# live example — a board is a VIEW over cards, not a container (owner ruling 2026-11-08 on #11083).
VOCAB = sorted(p for p, d in DECL.items() if not d["declarationOnly"])
EXCLUDED = sorted(p for p, d in DECL.items() if d["declarationOnly"])


def candidates(it, filtered):
    """`none` is ALWAYS a candidate: an abstention that is not offered cannot be taken, and a suite
    that omits it measures compliance with a forced choice instead of judgement."""
    if not filtered:
        return [*VOCAB, "none"]
    fl, tl = layer(it["fromKind"]), layer(it["toKind"])
    out = []
    for p in VOCAB:
        e = DECL[p]["ends"]
        if e[0] is None or e[1] is None or fl is None or tl is None or {e[0], e[1]} == {fl, tl}:
            out.append(p)
    return [*out, "none"]


def resolved_dir(it):
    """Direction from the DECLARATION, not from the sentence's word order.

    The declaration says which end the predicate is named from (fromKind -> toKind); compare that
    with the item's own endpoint order. Bidirectional meanings are `symmetric`; an open-ended or
    same-kind declaration is `na` (no reversal is observable) rather than a guess.
    """
    if it["want"] == "none":
        return "na"
    dec = DECL.get(it["want"]) or {}
    if dec.get("semantics") == "hasPart" or it["want"] == "hasPart":
        return "symmetric"
    if (dec.get("ends") or (None,))[0] is None:
        return "as_written"
    fl, tl = layer(it["fromKind"]), layer(it["toKind"])
    if fl is None or tl is None or fl == tl:
        return "na"
    return "as_written" if dec["ends"] == (fl, tl) else "reversed"


def declared_card(it):
    return (DECL.get(it["want"]) or {}).get("cardinality") or "undeclared"


LEGS = {  # name -> (filtered candidates?, direction from declaration?, tighten criteria?)
    "open": (False, False, False),
    "openD": (False, True, False),
    "decl": (True, True, False),
    "declT": (True, True, True),
}


def run(name):
    filtered, dir_from_decl, tight = LEGS[name]

    def one(it):
        cand = candidates(it, filtered)
        crit = {}
        for k in cand:
            if tight and k in TIGHT:
                crit[k] = TIGHT[k]
            else:
                crit[k] = GLOSS.get(k, k)
        q = {"predicate": {"type": "choice",
                           "instructions": ("Which declared relation does the sentence assert between "
                                            "the two things? Pick none unless the sentence states one "
                                            "of exactly these. Do not pick the closest-sounding one: a "
                                            "relation that shares a word with the sentence is not "
                                            "thereby asserted."),
                           "criteria": crit},
             "dir": {"type": "choice",
                     "instructions": ("If a relation is asserted, which of the two things does it run "
                                      "FROM? Answer by which thing is the source end, not by which "
                                      "sounds natural."),
                     "criteria": {"as_written": "from the first thing to the second thing",
                                  "reversed": "from the second thing back to the first thing",
                                  "symmetric": "it runs both ways",
                                  "na": "no relation is asserted"}}}
        ans, _model = C.jev({"sentence": it["text"],
                            "thing_one": it["from"] + " (a " + it["fromKind"] + ")",
                            "thing_two": it["to"] + " (a " + it["toKind"] + ")"}, q)
        pred = ans["predicate"].get("choice")
        d_decl = resolved_dir(it)
        return {**it, "pred": pred, "dir_model": ans["dir"].get("choice"), "dir_decl": d_decl,
                "dir": d_decl if dir_from_decl else ans["dir"].get("choice"),
                "card_pred": declared_card(it), "conf": ans["predicate"].get("confidence"),
                "n_candidates": len(cand), "_hint": it["text"][:66]}

    rows = C.pmap(one, ITEMS)
    s = C.score("relations/" + name, rows, abstain="none")

    dir_rows = [r for r in rows if r["want"] != "none" and r["dir_decl"] != "na"
                and not r.get("dir_arguable")]
    dir_ok = sum(1 for r in dir_rows if r["dir"] == r["dir_decl"])
    card_rows = [r for r in rows if r["card_pred"] != "undeclared"]
    card_ok = sum(1 for r in card_rows if r["card_pred"] == r.get("card"))
    # the product metric: relation AND its direction both right
    combined = sum(1 for r in rows
                   if r["pred"] == r["want"] and (r["dir_decl"] == "na" or r["dir"] == r["dir_decl"]))
    C.show("B-" + name, s,
           note="cands=%.1f dir %d/%d card %d/%d  COMBINED(pred+dir) %d/%d"
                % (sum(r["n_candidates"] for r in rows) / len(rows), dir_ok, len(dir_rows),
                   card_ok, len(card_rows), combined, len(rows)))
    return s, rows, (dir_ok, len(dir_rows), card_ok, len(card_rows), combined, len(rows))


if __name__ == "__main__":
    print("declared predicates usable as answers: %d   excluded as declarationOnly: %s"
          % (len(VOCAB), EXCLUDED))
    print("pack-declared cardinalities: %d of %d predicates"
          % (sum(1 for d in DECL.values() if d["cardinality"]), len(DECL)))
    out = {}
    for v in ("open", "openD", "decl", "declT"):
        out[v], rows, t = run(v)
        out[v]["direction"] = t[:4]
        out[v]["combined"] = t[4:]
        C.dump(f"relations-{v}.json",
               {"summary": {k: out[v][k] for k in ("section", "n", "ok", "acc", "bands",
                                                   "false_assertion", "false_abstention",
                                                   "substitution", "arguable")},
                "direction": t[:4], "combined": t[4:], "rows": rows})
    print("\ncardinality: items whose declaration says MORE than my label does")
    for r in rows:
        if r["card_pred"] != "undeclared" and r["card_pred"] != r.get("card"):
            print("  %s %-12s declaration=%-12s item=%-11s  <- the declaration is about a different subject"
                  % (r["id"], r["want"], r["card_pred"], r.get("card")))
    C.dump("relations-summary.json",
           {k: {"n": v["n"], "ok": v["ok"], "acc": v["acc"], "bands": v["bands"],
                "false_assertion": len(v["false_assertion"]),
                "false_abstention": len(v["false_abstention"]),
                "substitution": len(v["substitution"]),
                "direction": list(v["direction"]),
                "combined": list(v["combined"])} for k, v in out.items()})
