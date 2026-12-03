"""Section C — business-logic constraints. Three legs, and the contrast between them is the finding.

  base     the model decides the pair with no constraint available. This is the shipped shape and
           the CONVERGENCE baseline.
  baseC    the SAME model, with the pack's constraint declarations rendered into the prompt as
           prose. This isolates "the model does not have the rule" from "the model cannot apply it".
  decl     the split legs (DESIGN-RECORD §1, CONVERGENCE 'split by which leg can decide'):
             1  replacement guard   same author + a change word        -> replace  (code)
             2  scope guards        period / currency / status / group  -> nothing  (code, from the declaration)
             3  stance guard        hedged / reported / taste / vaguer -> nothing  (model answer, code applies)
             4  the constraint      capacity, sumBound, singleOwner, incompatible -> conflict (code)
             5  shared-thing guard  different things                   -> nothing  (model answer, code applies)
             6  default             both asserted on one thing         -> conflict, else nothing

The constraints are NOT per item: they are a pack (evals/03-constraints.json → `pack`), and the
mechanism resolves each statement's pool/group from `aliases`. Resolution is the graph's job in
production; here it is simulated so the eval runs offline, and resolution accuracy is printed so the
simulation cannot silently carry the result.

⛔ **AND THE ARITHMETIC IS SIMULATED TOO — this file imports NOTHING from `tortoise/`, so its numbers
are NOT evidence about the shipped leg (#14924 review F6).** `bound_and_demand`, `apply_capacity`,
`apply_sum_bound`, `scope_differs` and `capacity_units` below are a second implementation of what
`tortoise/constraint_incompatibility.py` computes, with this file's own period/currency/status
regexes. Two measured consequences, recorded rather than discovered later: it cannot red on a defect
in the shipped arithmetic (that is how the inverted `capacityByUnit` direction survived — see
review F4), and its `scope_differs` handles a `status` scope the product refuses at load. What this
suite is good for is the BUSINESS MAPPING — the entities, the declared relations with direction and
cardinality, and the labels' stated sources of truth — and that is what its numbers should be quoted
for. `evals/claim-relations` is the suite that calls `check_pair` and therefore measures this code.
Wiring leg 4 here to `check_pair` is recorded as remaining work on #14924, not claimed as done.

⛔ **THE GRAMMAR THIS FILE PRICES IS A SUPERSET OF WHAT SHIPS (#14978 review F3/F6).** The shipped
engine (`tortoise/declared_constraints.py`) declares four kinds and ONE honoured scope — `period` —
because the others could not be computed: `currency` and `status` were accepted and never honoured,
so they are REFUSED at load there. The `incompatible` kind below is likewise this eval's proposal,
not a shipped kind. A figure from this harness is evidence about the grammar it prices, never about
what the product enforces.
"""
# ruff: noqa: UP031 — harness output is `%`-formatted on purpose; style only.
from __future__ import annotations

import re

import common as C

D = C.load("03-constraints.json")
ITEMS = D["items"]
PACK = {c["id"]: c for c in D["pack"]["constraints"]}

PERIOD = re.compile(r"\b(FY\d{2}|Q[1-4]|H[12]|20\d\d|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", re.I)
CURRENCY = re.compile(r"\b(GBP|EUR|USD)\b")
STATUS = re.compile(r"\b(draft|proposed|approved|signed|final)\b", re.I)

STANCE_Q = {
    "act": {"type": "choice",
            "instructions": "What is the second statement doing to the first?",
            "criteria": {"denies": "it says the first is not so",
                         "updates": "it says the thing has changed since",
                         "restates": "it says the same thing",
                         "neither": "none of these - it adds a different fact"}},
    "shared": {"type": "choice",
               "instructions": "Do the two statements talk about the same single thing?",
               "criteria": {
                   "same_single_thing": ("the same thing that can hold only one value at a time - one "
                                         "licence, one person's time, one budget, one portfolio, one "
                                         "account, one team's headcount, one fund"),
                   "same_topic": "the same subject matter, but different aspects of it",
                   "different_things": "different things, or the same word for different things"}},
    "stance": {"type": "choice",
               "instructions": "How is each side stated?",
               "criteria": {
                   "both_asserted": "both state something as the case",
                   "one_hedged": "one is hedged or uncertain (might, probably, roughly, close to)",
                   "one_reported": "one reports what someone else said rather than asserting it",
                   "one_is_taste": "one is an opinion or preference rather than a matter of fact",
                   "one_is_vaguer": "one is noticeably vaguer or less precise than the other"}},
}
VERDICT_Q = {
    "relation": {"type": "choice",
                 "instructions": ("Read A and B together. What is between them? Answer with the choice "
                                  "that fits, not the choice that seems helpful. If the pair is arguable, "
                                  "wears two hats, is hedged, or is about different times or scopes, say so."),
                 "criteria": {
                     "conflict": ("one of them has to be wrong - they cannot both be true of the same "
                                  "thing at the same time, given the business rules that apply"),
                     "replace": ("the same thing is described later by the same source, so the second "
                                 "supersedes the first"),
                     "same_claim": "they say the same thing",
                     "not_comparable": ("they are about different things, different aspects, different "
                                        "periods or currencies, different commitment states, one is "
                                        "hedged or vague - nothing follows")}},
}


# ── resolution: which pool/group does a statement name? ─────────────────────────────────
def group_of(text, decl):
    hits = [a for a in decl.get("aliases", []) if a in text.lower()]
    return max(hits, key=len) if hits else None


def period_of(text):
    return (PERIOD.search(text).group(1).lower() if PERIOD.search(text) else None)


def currency_of(text):
    m = CURRENCY.search(text)
    return m.group(1).upper() if m else None


def status_of(text):
    return (STATUS.search(text).group(1).lower() if STATUS.search(text) else None)


def scope_differs(a, b, decl):
    """True when the declaration's declared scopes say these two statements are not commensurable."""
    for axis in decl.get("scope", []):
        va = {"period": period_of, "currency": currency_of, "status": status_of}[axis](a)
        vb = {"period": period_of, "currency": currency_of, "status": status_of}[axis](b)
        if va is not None and vb is not None and va != vb:
            return f"{axis} differs ({va} vs {vb})"
        if axis == "status" and (va or vb) and va != vb:
            return f"commitment state differs ({va} vs {vb})"
    return None


def bound_and_demand(a, b, decl):
    """Which statement states the limit, and what the other one demands.

    The bound is the statement carrying a declared bound phrase; when neither does, the capacity is
    the declaration's (`capacity` / `capacity_by_unit`). Demand is the claimant quantity: a number
    attached to a claimant unit, or - when a statement states no number - one claimant per statement.
    """
    amts_a, amts_b = C.amounts(a), C.amounts(b)
    units = set(decl.get("capacity_units", []))
    bound = None
    bound_side = None
    for text, amts, side in ((a, amts_a, "a"), (b, amts_b, "b")):
        cand = [x for x in amts if x["u"] in units]
        if cand and any(w in text.lower() for w in decl.get("bound_words", [])):
            if bound is not None:                 # both sides state a ceiling: nothing to add (C-24)
                return None, None, []
            bound, bound_side = cand[0]["v"], side
    if bound is None:
        by_unit = decl.get("capacity_by_unit") or {}
        norm = {"fte": "FTE", "day": "day", "days": "day"}
        for x in amts_a + amts_b:
            key = norm.get(x["u"], x["u"])
            if key in by_unit:
                bound = by_unit[key]
                break
        if bound is None and decl.get("default_unit"):
            bound = by_unit.get(decl["default_unit"])
        if bound is None and isinstance(decl.get("capacity"), (int, float)):
            bound = decl["capacity"]
    demand_terms = []
    for text, amts, side in ((a, amts_a, "a"), (b, amts_b, "b")):
        if side == bound_side:
            continue                              # the statement that states the limit is not a claimant
        nums = [x for x in amts if x["u"] in units]
        if len(nums) >= 2 and any(w in text.lower() for w in ("adds", "plus", "grows to")):
            demand_terms.append(sum(x["v"] for x in nums))
        elif nums:
            demand_terms.append(max(x["v"] for x in nums))
        else:
            demand_terms.append(float(decl.get("per_claimant", 1)))
    return bound, sum(demand_terms), demand_terms


def apply_capacity(a, b, decl):
    bound, demand, terms = bound_and_demand(a, b, decl)
    if bound is None:
        return None, "no limit stated and none declared -> not decidable"
    if demand > bound:
        return "conflict", "{:g} demanded of {:g} ({})".format(demand, bound, "+".join(f"{t:g}" for t in terms))
    return "nothing", f"{demand:g} demanded of {bound:g} - within the limit"


def apply_sum_bound(a, b, decl):
    if decl.get("unit") == "currency":
        na, nb = C.numbers(a), C.numbers(b)
        if not (na and nb):
            return None, "no amounts"
        ca, cb = currency_of(a), currency_of(b)
        if ca != cb:
            return "nothing", f"different currencies ({ca} vs {cb}): not summable"
        bound = decl.get("bound")
        total = sum(na) + sum(nb)
        cmp = (lambda t, bd: t > bd) if decl.get("comparator") == "<=" else (lambda t, bd: t >= bd)
        return (("conflict", f"{total:g} > {bound:g}") if cmp(total, bound)
                else ("nothing", f"{total:g} <= {bound:g}"))
    bound = decl.get("bound")
    if bound == "stated":
        amts = C.amounts(a) + C.amounts(b)
        heads = [x["v"] for x in amts if x["u"] in ("heads", "head")]
        if not heads:
            return None, "no declared ceiling stated"
        bound = max(heads)
        total = sum(v for v in C.numbers(a) + C.numbers(b) if v not in heads)
        if len(heads) == 2:                     # a ceiling on each side: no claim to add
            return None, "both sides state a ceiling"
        total = 0.0
        for text, _other in ((a, b), (b, a)):
            nums = C.numbers(text)
            if max(nums) == bound and any(w in text.lower() for w in ("approved", "ceiling", "cap")):
                continue
            if len(nums) >= 2 and any(w in text.lower() for w in
                                      decl.get("addition_words", ["adds"])):
                total += sum(nums)
            elif nums:
                total += max(nums)
        if total == 0:
            return None, "no demand to add"
        vals = [total]
    else:
        pat = re.compile(r"(\d+(?:\.\d+)?)\s*%", re.I)
        vals = [float(m.group(1)) for m in
                pat.finditer(C.normalize_numbers(a) + " " + C.normalize_numbers(b))]
        if not vals:
            # a share can be stated without a number: "the whole X" is 100% of X (C-06)
            whole = re.compile(r"\b(the whole|all of the|entire)\b", re.I)
            vals = [100.0 for t in (a, b) if whole.search(t)]
        if not vals:
            return None, "no shares stated"
    total = sum(vals)
    if total > bound:
        return "conflict", f"{total:g} sums past {bound:g}"
    return "nothing", f"{total:g} within {bound:g}"


def apply_single_owner(a, b, decl):
    def holder(text):
        toks = [t for t in re.findall(r"\b([A-Z][a-z]{2,})\b", C.normalize_numbers(text))
                if t.lower() not in ("the", "every", "sam")]
        named = [t for t in toks if t.lower() not in ("acme", "northwind", "atlas", "halcyon")]
        return named[0].lower() if named else None
    ha, hb = holder(a), holder(b)
    if ha and hb and ha != hb:
        return "conflict", f"two holders of one slot ({ha} vs {hb})"
    return None, "one holder, or two slots"


def apply_incompatible(a, b, decl):
    m = re.search(r"(?:excludes?|excluded)\s+([A-Za-z][\w\- ]{2,30})", a, re.I)
    if not m:
        return None, "no stated exclusion"
    excluded = m.group(1).strip().lower().rstrip(".,;")
    nb = C.normalize_numbers(b).lower()
    for tok in re.split(r"\s+", excluded):
        if len(tok) > 3 and tok in nb:
            return "conflict", f"the exclusion names '{excluded}' and the holding is in it"
    return "nothing", f"the holding is not in the excluded set ('{excluded}')"


APPLY = {"capacity": apply_capacity, "sumBound": apply_sum_bound,
         "singleOwner": apply_single_owner, "incompatible": apply_incompatible}


def decide_decl(it, ans):
    """The split. Code applies every guard and every constraint; the model supplied only
    `shared` and `stance`, never the verdict."""
    a, b = it["a"], it["b"]
    # 1. replacement guard - BEFORE any constraint, or a handover reads as a fight (C-21)
    if it["author"] == "same" and C.has_change_word(a, b):
        return "replace", "same source + a change word"
    # 2. scope guards from the declaration
    decl = PACK.get(it.get("constraint_id") or "")
    if decl:
        d = scope_differs(a, b, decl)
        if d:
            return "nothing", "scope guard: " + d
        ga, gb = group_of(a, decl), group_of(b, decl)
        if ga and gb and ga != gb:
            return "nothing", f"different groups ({ga} vs {gb})"
    # 3. stance guard - a hedge or a report is not an assertion
    if ans["stance"] in ("one_hedged", "one_reported", "one_is_taste", "one_is_vaguer"):
        return "nothing", "stance={}".format(ans["stance"])
    # 4. the constraint, in code
    if decl:
        outcome, why = APPLY[decl["type"]](a, b, decl)
        if outcome:
            return outcome, "{}: {}".format(decl["id"], why)
        if ans["shared"] == "different_things":
            return "nothing", "{} does not apply ({})".format(decl["id"], why)
    # 5/6. the model's shared-thing answer, applied by code
    if ans["act"] == "restates":
        return "nothing", "restatement"
    if ans["shared"] == "different_things":
        return "nothing", "different things"
    if ans["shared"] == "same_single_thing" and ans["stance"] == "both_asserted":
        return "conflict", "both asserted on one thing ({}), no constraint was violated".format(ans["act"])
    if ans["act"] == "denies" and ans["stance"] == "both_asserted":
        return "conflict", "one denies the other"
    return "nothing", "no constraint fired and nothing is denied"


def run(name):
    if name == "base":
        def one(it):
            ans, _model = C.jev({"a": it["a"], "b": it["b"],
                                "said_by": ("the same person" if it["author"] == "same"
                                            else "two different sources")}, VERDICT_Q)
            ch = ans["relation"].get("choice")
            pred = {"conflict": "conflict", "replace": "replace"}.get(ch, "nothing")
            if pred == "replace" and not (it["author"] == "same" and C.has_change_word(it["a"], it["b"])):
                pred = "conflict"
            return {**it, "pred": pred, "model_said": ch, "why": "model verdict",
                    "conf": ans["relation"].get("confidence"), "_hint": it["a"][:30] + " / " + it["b"][:30]}
    elif name == "baseC":
        def one(it):
            decl = PACK.get(it.get("constraint_id") or "")
            state = {"a": it["a"], "b": it["b"],
                     "said_by": ("the same person" if it["author"] == "same" else "two different sources")}
            if decl:
                state["business_rule"] = {k: v for k, v in decl.items()
                                          if k not in ("aliases", "note")}
            ans, _model = C.jev(state, VERDICT_Q)
            ch = ans["relation"].get("choice")
            pred = {"conflict": "conflict", "replace": "replace"}.get(ch, "nothing")
            return {**it, "pred": pred, "model_said": ch, "why": "model verdict + rule in prose",
                    "conf": ans["relation"].get("confidence"), "_hint": it["a"][:30] + " / " + it["b"][:30]}
    else:
        def one(it):
            ans, _model = C.jev({"a": it["a"], "b": it["b"],
                                "said_by": ("the same person" if it["author"] == "same"
                                            else "two different sources")}, STANCE_Q)
            flat = {k: (v or {}).get("choice") for k, v in ans.items()}   # choice, not the answer dict
            pred, why = decide_decl(it, flat)
            return {**it, "pred": pred, "model_said": flat, "why": why,
                    "conf": (ans["shared"] or {}).get("confidence"), "_hint": it["a"][:30] + " / " + it["b"][:30]}

    rows = C.pmap(one, ITEMS)
    s = C.score("constraints/" + name, rows)
    # resolution diagnostic: did the mechanism find the pool the item says governs it?
    res_ok = 0
    for r in rows:
        decl = PACK.get(r.get("constraint_id") or "")
        if not decl:
            res_ok += 1
            continue
        ga, gb = group_of(r["a"], decl), group_of(r["b"], decl)
        res_ok += bool(ga or gb)
    C.show("C-" + name, s, note="pool resolved %d/%d" % (res_ok, len(rows)))
    return s, rows


if __name__ == "__main__":
    out = {}
    for v in ("base", "baseC", "decl"):
        out[v], rows = run(v)
        C.dump(f"constraints-{v}.json",
               {"summary": {k: out[v][k] for k in ("section", "n", "ok", "acc", "bands",
                                                   "false_assertion", "false_abstention",
                                                   "substitution", "arguable")},
                "rows": rows})
    C.dump("constraints-summary.json",
           {k: {"n": v["n"], "ok": v["ok"], "acc": v["acc"], "bands": v["bands"],
                "false_assertion": len(v["false_assertion"]),
                "false_abstention": len(v["false_abstention"]),
                "substitution": len(v["substitution"])} for k, v in out.items()})
    print("\nper-item (decl leg):")
    for r in rows:
        flag = "ok " if r["pred"] == r["want"] else ("?  " if r.get("arguable") else "MISS")
        print("  %s %-5s want=%-8s got=%-8s %-40s | %s"
              % (flag, r["id"], r["want"], r["pred"], r["why"][:40], r["_hint"][:44]))
