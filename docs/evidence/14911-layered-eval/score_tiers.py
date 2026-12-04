#!/usr/bin/env python
"""#14911 — score the layered eval from the committed artifacts.

Pure function of `out/tier-*.json` + `corpus/corpus.json` + `corpus/packs.json`, plus ONE
catalog read: the class-(d) constraint credit asks the installed packs which ids they declare
(`declared_constraints()` → `PackRegistry(default_packs_dir())`), because that is the only
reading of "declared" the write path honours. No graph, no network, no model call — which is
what makes the run re-scorable by a reviewer with no container and no key, and what makes the
thresholds in `PREREGISTRATION.md` checkable against an artifact they were written before.
⛔ That catalog read resolves `TORTOISE_PACKS_DIR` first, so a scorer host with a custom pack
directory can credit a different declared set than the committed corpus does; the `packs.json`
profiles stay the VARIABLE the run measures, and the catalog is read through the same
`[]`-means-empty / `None`-means-unreadable discipline the rest of this file uses.

Every verdict is a RULE over numbers printed beside it. The rules are `RULE_*`
constants so the bundle's suite can pin them, and so a reader who disagrees with a
verdict can recompute it from the artifact without trusting this file's prose.

THE THREE THINGS THIS FILE REFUSES TO DO, because each one would manufacture a
result the run did not produce:

1. **No fuzzy entity matching.** Names are compared after normalisation only
   (lowercase, whitespace collapse, surrounding punctuation and a leading article
   stripped). A relaxation lives in the corpus's `names` list, where a reviewer
   sees it — never in the scorer.
2. **No silent substitution for an unmeasured metric.** `UNMEASURED` is a third
   outcome beside PASS and FAIL: the JEV leg has no credential on this box and the
   dense embedding leg has no model installed, so both are reported with the exact
   resolution order that failed, never replaced by a different model or by a
   different similarity measure wearing the same name. The one baseline actually
   computable here — cosine over content-token counts — is reported under its own
   name, with the deviation from the pre-registration stated, and it is the HARDER
   baseline for the mechanism to beat (token overlap is *higher* on a negation pair
   than a dense embedding's is), so a win against it is not a lenient win.
3. **No credit for a `related` edge.** A relation is satisfied by the family's
   accepted labels only; `related` is the collapse #14691 T6 recorded, and crediting
   it would score the failure as a success.
"""

from __future__ import annotations

import functools
import json
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
CORPUS = HERE / "corpus"

RULE_ENTITY = ("An expected entity is FOUND iff an entity the read-back enumerated has a "
               "name equal to one of its declared `names` after normalisation "
               "(lowercase, whitespace collapse, surrounding punctuation stripped, one "
               "leading article stripped). No stemming, no fuzzy band.")
RULE_RELATION = ("An expected relation is FOUND iff a persisted edge connects the two "
                 "resolved entities in the declared direction and its label is in the "
                 "family's accepted set (the profile's declared predicate, the family's "
                 "mechanism label, or a declared alias). A `related` edge satisfies none.")
RULE_ALIAS = ("alias-merge accuracy = merged groups / groups. A group is merged iff EVERY "
              "declared surface form resolves AND the union of their ids is exactly ONE id "
              "— both legs, because one entity with the second surface form unaddressable "
              "is a lossy merge, not a merge (the first cut of this rule dropped that leg "
              "and scored a vacuous 1.0).")
RULE_OVERMERGE = ("over-merge count = must_stay_distinct pairs whose two sides resolve to "
                  "the SAME entity id. Reported as a count; the threshold is 0. ⛔ A pair "
                  "where either side does NOT resolve leaves the guard UNEXERCISED: the "
                  "count is still reported, and the gate's verdict is UNMEASURED because a "
                  "guard that never ran is not a guard that held.")
RULE_NOOP = ("NOOP correctness for one item = the second document's ingestion adds 0 Points "
             "AND 0 Objects — the bar §3 row 15 fixes (`ΔPoint == 0` and `ΔObject == 0`). "
             "`ΔSubject` and `ΔEvent` are REPORTED beside it and are not gated: §2.4 names "
             "them in the population, row 15 does not put them in the bar, and widening the "
             "bar after the results were seen is what a pre-registration forbids. Event growth "
             "is not noise either way (a re-ingestion IS an occurrence).")
RULE_ENRICH = ("ENRICH correctness for one item = 0 Objects/Subjects added, the fact carried "
               "by exactly ONE point, and at least one new Source registered.")
RULE_NAND = ("A declared NAND pair is FOUND iff a NAND operator connects the two points the "
             "pair's statements produced (read back through the point-expand door). A pair "
             "whose statements resolve only to raw transcript turns — or to nothing — is "
             "UNRESOLVED, never a pass. A statement resolves to a point whose content "
             "tokens include every content token of the needle (`says`), never by "
             "substring, because a substring test pairs a claim needle with a turn and "
             "reports a NAND that exists as absent.")
RULE_EP = ("EP ordering is CORRECT iff the sourced claim appears in the retrieval answer and "
           "the unsourced claim appears below it (or does not appear).")
RULE_MINUTIAE = ("minutiae-as-node rate = non_entities strings that appear inside an entity's "
                 "name / non_entities strings. Lower is better.")
RULE_PRECISION = ("relation precision = planted edge pairs / every persisted entity edge whose "
                  "endpoints are both declared entities. An edge whose endpoint pair is not "
                  "planted in that tier is UNPLANTED (the issue's word for an invented "
                  "connection). Orientation is counted separately, so a correct pair with the "
                  "arrow backwards is not scored as an invention.")
RULE_NAND_PRECISION = (
    "NAND precision = correct NAND operators / every NAND operator the run wrote, over the "
    "tier's DECLARED adjudication (`expect.nand_ground_truth`): each operator's two "
    "statements are given the first role whose declared needle-groups they satisfy, and the "
    "declared class of that role pair decides correctness — (a) stated alternative and "
    "(b) options of one decision are CORRECT, (c) spurious is not. An operator whose two "
    "statements do not both resolve to a declared role is UNSCORED and reported; it is "
    "counted in neither the numerator nor the denominator, because assuming it correct "
    "would hide the defect and assuming it spurious would manufacture one. When the unscored "
    "share of the written operators exceeds NAND_UNSCORED_SHARE_MAX the bar is UNMEASURED: a "
    "denominator the declaration cannot resolve is not a population this row can grade.")

# ⛔ ROW 24'S DENOMINATOR GUARD (review of dcfac07, P2-2). Matching is substring-based over
# hand-written prose, so ONE re-worded document can make a whole tier's operators unscored. The
# population was already UNMEASURED at zero resolved operators; with a lower bound of one, the
# row could PASS at >= 0.90 on the remainder while a tier's NANDs were invisible. Same doctrine as
# rows 8/13/15 (`unexercised` is never a pass), and the share is declared HERE so it is one datum
# the row and its test both read.
NAND_UNSCORED_SHARE_MAX = 0.20
RULE_JEV = ("JEV reliability = agreement between the cheap model's closed-choice answer and the "
            "adjudicated ground truth, per decision type. UNMEASURED when no credential "
            "resolves, never replaced by a deterministic proxy.")

ARTICLE = re.compile(r"^(the|a|an)\s+")
PUNCT_EDGES = re.compile(r"^[\s\"'`(\[{.,;:!?]+|[\s\"'`)\]}.,;:!?]+$")


# ── normalisation (pure; the suite pins it) ─────────────────────────────────

def norm(text) -> str:
    value = str(text or "").lower()
    value = PUNCT_EDGES.sub("", value)
    value = " ".join(value.split())
    value = ARTICLE.sub("", value)
    return PUNCT_EDGES.sub("", value)


def norm_hyphen(text) -> str:
    """A second, explicitly NARROW spelling fold: hyphen/space are interchangeable.

    Declared because `memory re-injection` and `memory reinjection` are the same
    lexical item with different punctuation, and the corpus writes the hyphenated
    form. This is the ONE fold the scorer applies beyond `norm`, and it is applied
    to BOTH sides, so it can only ever join two spellings of one string.
    """
    return norm(str(text or "").replace("-", " ").replace("_", " "))


def names_match(a, b) -> bool:
    return norm(a) == norm(b) or norm_hyphen(a) == norm_hyphen(b)


def contains_text(haystack, needle) -> bool:
    return norm_hyphen(needle) in norm_hyphen(haystack)


def says(haystack, needle) -> bool:
    """Does `haystack` SAY `needle`? Content tokens of the needle, all present.

    ⛔ Why this is not `contains_text`. A statement needle is a phrase a human wrote
    in the corpus (`slow onboarding causes the churn`); the mechanism's own sentence
    for the same claim (`Slow onboarding causes customer churn`) differs by function
    words and by one noun, and a SUBSTRING test therefore reported "the mitigation
    never landed" about a mitigation that had landed as a NAND operator on the claim.
    That is a scorer defect manufacturing a mechanism failure, so the rule is stated
    and deterministic: every CONTENT token of the needle must appear in the haystack
    (order-insensitive, function words ignored). It is applied to statement needles
    only — entity names keep the exact-after-normalisation rule of PREREGISTRATION
    §2.1, where a tight band is the point.
    """
    want = set(content_tokens(needle))
    if not want:
        return contains_text(haystack, needle)
    return want <= set(content_tokens(haystack))


def is_episodic_turn(pid: str, text: str) -> bool:
    """A raw transcript turn stored as a Point — the capture's episodic layer.

    `mine_knowledge_from_session` writes BOTH the turns (`<doc>_t<N>`, content
    prefixed `[user]`/`[assistant]`) AND the extracted claims. A statement needle
    matches the turn trivially, and the turn carries no operator — so resolving to
    it reported "no NAND" about a NAND that the CLAIM points hold. Excluded from
    resolution, with the count reported so the exclusion is visible.
    """
    if re.search(r"_t\d+$", str(pid or "")):
        return True
    return bool(re.match(r"^\s*\[(user|assistant|system)\]", str(text or ""), re.I))


def says_tokens(text, tokens) -> bool:
    """Does `text` contain EVERY declared token?

    ⛔ WHY THIS NO LONGER USES `content_tokens` (measured 2026-12-01, #14911). A
    declared token set is written by a human as the DISCRIMINATING keywords of a
    statement (`["red", "not", "ship"]`), and `content_tokens` drops function words
    — `not` among them — so a declared set containing `not` could never match any
    text. That is not a near miss: `T-nand`'s own hard negative
    (`red reads as urgent` / `red should not ship`) was declared with `not` in it and
    therefore NEVER resolved, in every run, which is half of why ref 13's negative
    population stayed empty (`nand_negatives_undisputed` 0) and the false-positive
    bar never fired. The bytes the human wrote are the declaration, so the test is
    membership in the text's WORDS, not in its content tokens.
    """
    want = {str(t).lower() for t in tokens}
    return want <= set(_WORDS.findall(str(text or "").lower()))


def resolve_any(point_rows: dict, specs: list[list[str]]) -> tuple[list[str], list[str]]:
    """Ids of points matching ANY declared token set: (claim points, episodic turns).

    A pair's sides are declared as DISCRIMINATING TOKEN SETS in the corpus
    (`a_any` / `b_any`) rather than as a phrase, because the extractor RENARRATES:
    the source says "we will use red for the dashboard palette" and the claim comes
    back as "Red was believed to be the right dashboard palette…", so a phrase
    needle is un-matchable against the very point the operator was attached to. The
    token set is ground truth ("any claim asserting a red palette"), it is visible in
    the corpus, and it is the same declaration the human reviewer would write.
    """
    claims: list[str] = []
    turns: list[str] = []
    for pid, text in point_rows.items():
        if not any(says_tokens(text, spec) for spec in specs):
            continue
        if is_episodic_turn(pid, text):
            turns.append(pid)
        else:
            claims.append(pid)
    return claims, turns


def resolve_statements(point_rows: dict, needle: str, any_specs=None) -> tuple[list[str], list[str]]:
    """Ids of points that SAY `needle` (or match one of `any_specs`)."""
    if any_specs:
        return resolve_any(point_rows, any_specs)
    claims: list[str] = []
    turns: list[str] = []
    for pid, text in point_rows.items():
        if not says(text, needle):
            continue
        if is_episodic_turn(pid, text):
            turns.append(pid)
        else:
            claims.append(pid)
    return claims, turns


# ── content-token cosine: the one baseline this box can actually compute ────

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(["a", "an", "the", "and", "or", "but", "if", "of", "to", "in", "on", "at", "for", "with", "from", "by", "as", "is", "are", "was", "were", "be", "been", "being", "it", "its", "this", "that", "these", "those", "we", "our", "you", "your", "they", "their", "he", "she", "his", "her", "not", "no", "so", "than", "then", "there", "here", "what", "which", "who", "whom", "whose", "do", "does", "did", "done", "has", "have", "had", "will", "would", "can", "could", "should", "may", "might", "must", "about", "into", "over", "under", "again", "more", "most", "other", "some", "such", "only", "own", "same", "too", "very", "just"])


def content_tokens(text) -> list[str]:
    return [t for t in _TOKEN.findall(str(text or "").lower()) if t not in _STOP]


# `says_tokens` compares a DECLARED token set against these words. Hyphens split, so a
# declared `["50", "ms"]` matches `50-ms` and `["50", "millisecond"]` matches
# `50-millisecond` — the declared form must name what the split produces. Nothing is dropped.
_WORDS = re.compile(r"[a-z0-9']+")


def token_cosine(a: str, b: str) -> float:
    """Cosine over content-token COUNT vectors — pure, deterministic, dependency-free."""
    va: dict[str, int] = {}
    vb: dict[str, int] = {}
    for t in content_tokens(a):
        va[t] = va.get(t, 0) + 1
    for t in content_tokens(b):
        vb[t] = vb.get(t, 0) + 1
    if not va or not vb:
        return 0.0
    dot = sum(v * vb.get(k, 0) for k, v in va.items())
    na = math.sqrt(sum(v * v for v in va.values()))
    nb = math.sqrt(sum(v * v for v in vb.values()))
    return dot / (na * nb) if na and nb else 0.0


def best_threshold_accuracy(pairs: list[dict]) -> dict:
    """Sweep tau 0.50→0.95 in 0.01 steps; return the best achievable recall on the
    positive class with zero negatives flagged, else the best F1 point.

    This is the POST-HOC UPPER BOUND the report labels as such: it is the baseline's
    best possible showing on this set and it is NOT the pre-registered number.
    """
    if not pairs:
        return {"tau": None, "recall": None, "false_positives": None}
    positives = sum(1 for p in pairs if p["positive"])
    zero_fp: list[dict] = []
    by_f1: list[dict] = []
    for i in range(50, 96):
        tau = i / 100
        tp = sum(1 for p in pairs if p["positive"] and p["similarity"] >= tau)
        fp = sum(1 for p in pairs if not p["positive"] and p["similarity"] >= tau)
        recall = tp / positives if positives else 0.0
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        row = {"tau": tau, "recall": recall, "false_positives": fp, "f1": f1}
        by_f1.append(row)
        if fp == 0:
            zero_fp.append(row)
    # ⛔ Two populations, not one pass with an `elif`: the zero-FP arm is the bound the
    # issue is about ("similarity cannot separate X is from X is not"), and a fallback
    # that can leave an fp>0 row in `best` would report a threshold that mis-flags.
    if zero_fp:
        return max(zero_fp, key=lambda r: (r["recall"], r["tau"]))
    return max(by_f1, key=lambda r: (r["f1"], r["tau"]))


# ── artifact readers ───────────────────────────────────────────────────────

def entity_index(artifact: dict) -> dict:
    """id → {name, kind, layer} from the typed scan plus every walk's root entity."""
    index: dict = {}
    for ent in artifact.get("entities") or []:
        if ent.get("id"):
            index[ent["id"]] = {"name": ent.get("name") or "", "kind": ent.get("kind"),
                                "layer": ent.get("layer")}
    for entry in (artifact.get("neighbours") or {}).values():
        reply = ((entry or {}).get("walk") or {}).get("reply") or {}
        entity = reply.get("entity") or {}
        if entity.get("id") and entity.get("name"):
            index.setdefault(entity["id"], {"name": entity["name"],
                                            "kind": entity.get("objectKind")
                                            or entity.get("subjectKind"),
                                            "layer": str(entity.get("type", "")).lower()})
    return index


def edges(artifact: dict, index: dict) -> list[dict]:
    """Persisted entity→entity edges, read back through `explore_connections`.

    ⛔ PROVENANCE EDGES ARE NOT RELATIONS. `aboutObject` / `aboutSubject` / `mentions`
    are how a Point names the entity it is about — they have no source entity (the
    walk reports an empty `_from`), and counting them inflated the first cut of this
    scorer's `written` population from 14 real relations to 25 rows, which would
    have made relation precision look four times worse than it is. They are excluded
    here, and the exclusion is stated because it changes a headline number.
    """
    provenance = ("aboutObject", "aboutSubject", "aboutEvent", "mentions",
                  "CONTAINS", "EXTRACTED_FROM")
    seen: dict[tuple, dict] = {}
    for entry in (artifact.get("neighbours") or {}).values():
        reply = ((entry or {}).get("walk") or {}).get("reply") or {}
        connected = reply.get("connected") or {}
        for layer in ("objects", "subjects"):
            for row in connected.get(layer) or []:
                pred = row.get("_relationship")
                src = row.get("_from")
                dst = row.get("_to")
                if not (pred and src and dst):
                    continue
                if pred in provenance:
                    continue
                seen.setdefault((pred, src, dst), {
                    "predicate": pred, "src_id": src, "dst_id": dst,
                    "src_name": (index.get(src) or {}).get("name") or "",
                    "dst_name": (index.get(dst) or {}).get("name") or "",
                    "source": "readback"})
    # the receipt's own account, marked separately: an edge the product says it
    # wrote but the door cannot see is a different finding from a persisted edge
    for entry in artifact.get("receipts") or []:
        res = entry.get("result") or {}
        for edge in ((res.get("relation_write") or {}).get("edges") or []):
            src, dst = edge.get("src_id"), edge.get("dst_id")
            pred = edge.get("predicate") or edge.get("mechanism")
            if not (pred and src and dst) or pred in provenance:
                continue
            seen.setdefault((pred, src, dst), {
                "predicate": pred, "src_id": src, "dst_id": dst,
                "src_name": (index.get(src) or {}).get("name") or "",
                "dst_name": (index.get(dst) or {}).get("name") or "",
                "source": "receipt"})
    return list(seen.values())


def points(artifact: dict) -> dict:
    """id → text, from the write receipt, the probes and the point-expand payloads."""
    out: dict = {}
    for entry in artifact.get("receipts") or []:
        for row in ((entry.get("result") or {}).get("points") or []):
            pid = row.get("id") or row.get("point_id")
            if pid:
                out.setdefault(pid, row.get("text") or row.get("content") or "")
    for _q, hits in (artifact.get("probes") or {}).items():
        for row in row_list(hits):
            pid = row.get("id")
            if pid:
                out.setdefault(pid, row.get("content") or row.get("text") or "")
            for rel in row.get("relationships") or []:
                peer = (rel.get("peer") or {}).get("id")
                if peer:
                    out.setdefault(peer, "")
    for relations in (artifact.get("expanded") or {}).values():
        if isinstance(relations, list):
            for rel in relations:
                peer = rel.get("related_id")
                if peer and rel.get("related_content"):
                    out.setdefault(peer, rel["related_content"])
    return out


def nand_ground_truth_role(gt: dict, text) -> str | None:
    """The FIRST declared role whose needle-groups the statement satisfies, else None.

    A role's `all_of` is a list of AND-groups; every group must match, and a group
    matches only when ALL of its needles appear in the statement. Matching is on the
    raw lowercased text, NOT on content tokens — a declared needle is a discriminating
    substring a human wrote (`audit-log`, `4-hour`, `re-invers`), and `content_tokens`
    both drops function words and splits hyphens, so the declared string would never be
    found. Declaration order is significant — the specific role is declared before the
    general one — so this is a total function of the tier's declared ground truth, never
    a judgement made at scoring time. It is deliberately the SAME rule
    `docs/evidence/14911-nand-audit/classify_nand.py` applied when it adjudicated the
    population, so the declared ground truth and its derivation cannot diverge.
    """
    low = str(text or "").lower()
    for entry in gt.get("roles") or []:
        groups = entry.get("all_of") or []
        if groups and all(all(str(needle).lower() in low for needle in group)
                         for group in groups):
            return entry.get("role")
    return None


def point_relations(artifact: dict, point_texts: dict) -> list[dict]:
    """Operator relations between points, from `explore_connections(include_content=True)`."""
    found: dict[tuple, dict] = {}
    for pid, relations in (artifact.get("expanded") or {}).items():
        if not isinstance(relations, list):
            continue
        for rel in relations:
            mech = rel.get("mechanism") or rel.get("predicate") or ""
            peer = rel.get("related_id")
            if not peer:
                continue
            # ⛔ KEYED BY OPERATOR, NOT BY PAIR (review of a526e1fa, P1). This `setdefault`
            # used `(mech, pid, peer)`, so when two DISTINCT NAND operators joined the same
            # directed pair only the first survived — and the survivor set is what `score_tier`
            # then dedupes "ONCE, by id" (its own comment), which it could never do for a pair
            # whose second id had already been dropped here. Measured on the committed runs:
            # the read-back holds 63 distinct operator ids in after-run 1 and 52 in after-run 2,
            # while row 24's denominator read 61 and 51 — the two collapsed operators are both
            # class (c), so the graded precision was the FLATTERING one (0.2951 vs 18/63, and
            # 0.2353 vs 12/52). Row 24's declared population is "every NAND operator the run
            # wrote", and the audit's own census counts distinct ids (63 / 52), so the pair key
            # was the thing that disagreed with the bundle.
            key = (mech, rel.get("operator_id") or (pid, peer))
            found.setdefault(key, {
                "mechanism": mech, "src_id": pid, "dst_id": peer,
                "src_text": point_texts.get(pid, ""),
                "dst_text": point_texts.get(peer) or rel.get("related_content") or "",
                "operator_id": rel.get("operator_id"),
                "related_kind": rel.get("related_kind"),
                "related_status": rel.get("related_status")})
    # search-hit relationships carry the same operator, sometimes for a point the
    # expand pass did not reach
    for _q, hits in (artifact.get("probes") or {}).items():
        for row in row_list(hits):
            pid = row.get("id")
            for rel in row.get("relationships") or []:
                mech = rel.get("mechanism") or rel.get("predicate") or ""
                peer = rel.get("related_id")
                if not (pid and peer):
                    continue
                found.setdefault((mech, rel.get("operator_id") or (pid, peer)), {
                    "mechanism": mech, "src_id": pid, "dst_id": peer,
                    "src_text": point_texts.get(pid, ""),
                    "dst_text": point_texts.get(peer, ""),
                    "operator_id": rel.get("operator_id"),
                    "related_kind": rel.get("related_kind"),
                    "related_status": (rel.get("peer") or {}).get("status")})
    return list(found.values())


def row_list(reply, keys=("result", "results", "rows", "items", "hits", "entities")):
    if isinstance(reply, str):
        try:
            return row_list(json.loads(reply), keys)
        except (ValueError, TypeError):
            return []
    if isinstance(reply, dict):
        for key in keys:
            if isinstance(reply.get(key), list):
                return [r for r in reply[key] if isinstance(r, dict)]
        return []
    if isinstance(reply, list):
        return [r for r in reply if isinstance(r, dict)]
    return []


def taxonomy_counts(artifact: dict) -> dict:
    tax = artifact.get("taxonomy_final")
    if not isinstance(tax, dict):
        tax = ((artifact.get("overview_sections") or {}).get("taxonomy") or {})
    return {k: int(v or 0) for k, v in (tax or {}).items() if isinstance(v, (int, float))}


def taxonomy_at(artifact: dict, index: int) -> dict:
    series = artifact.get("taxonomy_series") or []
    if index < 0 or index >= len(series):
        return {}
    tax = series[index] or {}
    return {k: int(v or 0) for k, v in tax.items() if isinstance(v, (int, float))}


# ── resolution helpers ────────────────────────────────────────────────────

def resolve_name(index: dict, name: str) -> list[str]:
    return [eid for eid, meta in index.items() if names_match(meta.get("name"), name)]


def children(index: dict, edge_rows: list[dict], family_accept: set, parent: str,
             child_name: str) -> list[str]:
    """Ids of an entity named `child_name` reached from `parent` by a family edge.

    TWO resolutions, applied in order, and the second one is DECLARED rather than
    hidden because it is what makes the over-merge guard measurable at all:

    1. exact-after-normalisation name equality (PREREGISTRATION §2.1);
    2. the entity's name CONTAINS the surface noun — parent-scoped, so the parent
       link is still what disambiguates two `login` features.

    ⛔ Why (2) exists: the mechanism names a feature for its parent
    (`Alpha's passwordless magic-link login`), so a strict rule resolves neither
    side and the over-merge gate passes VACUOUSLY — reporting "no over-merge" about
    a test that never ran. The substring form is only ever applied to an entity the
    parent edge already reaches, and both resolved id sets are printed, so a
    reviewer can see exactly what was matched.
    """
    parents = set(resolve_name(index, parent))
    out: list[str] = []

    def _linked(edge: dict, near: set, want_name_in: str) -> str | None:
        if edge["dst_id"] in near and contains_text(index.get(edge["src_id"], {}).get("name"), want_name_in):
            return edge["src_id"]
        if edge["src_id"] in near and contains_text(index.get(edge["dst_id"], {}).get("name"), want_name_in):
            return edge["dst_id"]
        return None

    for edge in edge_rows:
        if edge["predicate"] not in family_accept and edge["predicate"].upper() not in family_accept:
            continue
        exact = _linked(edge, parents, child_name)
        if exact and names_match(index.get(exact, {}).get("name"), child_name):
            out.append(exact)
    if not out:
        for edge in edge_rows:
            if edge["predicate"] not in family_accept and edge["predicate"].upper() not in family_accept:
                continue
            loose = _linked(edge, parents, child_name)
            if loose:
                out.append(loose)
    return list(dict.fromkeys(out))


def family_accept(profile: dict, family: str) -> set:
    spec = ((profile.get("families") or {}).get(family) or {})
    accept = set(spec.get("accept") or [])
    accept |= {a.upper() for a in accept}
    if spec.get("declared"):
        accept.add(spec["declared"])
    return accept


# ── per-tier scoring ─────────────────────────────────────────────────────

def score_tier(tier: dict, artifact: dict, profile: dict) -> dict:
    expect = tier.get("expect") or {}
    index = entity_index(artifact)
    edge_rows = edges(artifact, index)
    pt = points(artifact)
    rels = point_relations(artifact, pt)
    result: dict = {"tier": tier["tier"], "profile": profile["id"],
                    "graph": artifact.get("graph"),
                    "artifact_ok": artifact.get("ok"),
                    "refused": artifact.get("refused"),
                    "error": artifact.get("error"),
                    "measured": {}, "unmeasured": []}

    # 1. entity recall
    expected_entities = expect.get("entities") or []
    ent_rows = []
    for want in expected_entities:
        ids = []
        for name in want.get("names") or []:
            ids += resolve_name(index, name)
        ids = list(dict.fromkeys(ids))
        ent_rows.append({"role": want.get("role"), "names": want.get("names"),
                         "found": bool(ids), "ids": ids,
                         "kinds": sorted({(index.get(i) or {}).get("kind") or "" for i in ids})})
    found_entities = sum(1 for r in ent_rows if r["found"])
    result["measured"]["entity_recall"] = (
        round(found_entities / len(ent_rows), 4) if ent_rows else None)
    result["entities"] = ent_rows

    # 2. relation recall, family-level
    rel_rows = []
    for want in expect.get("relations") or []:
        accept = family_accept(profile, want.get("family") or "hasPart")
        subjects = resolve_name(index, want["subject"])
        if want.get("object_parent"):
            objects = children(index, edge_rows, accept, want["object_parent"], want["object"])
        else:
            objects = resolve_name(index, want["object"])
        matched = None
        rev = None
        for edge in edge_rows:
            label_ok = (edge["predicate"] in accept
                        or edge["predicate"].upper() in accept)
            if not label_ok:
                continue
            if edge["src_id"] in subjects and edge["dst_id"] in objects:
                matched = edge
                break
            if edge["dst_id"] in subjects and edge["src_id"] in objects:
                rev = rev or edge
        rel_rows.append({"subject": want["subject"], "object": want["object"],
                         "family": want.get("family"), "accept": sorted(accept),
                         "subject_ids": subjects, "object_ids": objects,
                         "found": bool(matched),
                         "predicate": (matched or {}).get("predicate"),
                         "reversed": bool(rev)})
    if rel_rows:
        result["measured"]["relation_recall"] = round(
            sum(1 for r in rel_rows if r["found"]) / len(rel_rows), 4)
        # DESCRIPTIVE, not a threshold: the declared direction is the pre-registered
        # test, and this second number says whether a miss is "not found at all" or
        # "found with the arrow backwards" — a distinction the #14852 orientation
        # work makes load-bearing, and one no single number can carry.
        result["measured"]["relation_recall_orientation_agnostic"] = round(
            sum(1 for r in rel_rows if r["found"] or r["reversed"]) / len(rel_rows), 4)
        result["measured"]["relation_reversed"] = sum(1 for r in rel_rows if r["reversed"])
    result["relations"] = rel_rows

    # 3. alias merge — BOTH legs: one entity, AND every surface form addressable
    alias_rows = []
    for group in expect.get("alias_groups") or []:
        ids: list[str] = []
        resolved_forms = 0
        for name in group.get("names") or []:
            got = resolve_name(index, name)
            if got:
                resolved_forms += 1
            ids += got
        distinct = list(dict.fromkeys(ids))
        merged = len(distinct) == 1 and resolved_forms == len(group.get("names") or [])
        alias_rows.append({"names": group.get("names"), "ids": distinct,
                           "distinct_entities": len(distinct),
                           "surface_forms": len(group.get("names") or []),
                           "surface_forms_resolved": resolved_forms,
                           "merged": merged})
    if alias_rows:
        result["measured"]["alias_merge_accuracy"] = round(
            sum(1 for r in alias_rows if r["merged"]) / len(alias_rows), 4)
        result["measured"]["alias_surface_form_coverage"] = round(
            sum(r["surface_forms_resolved"] for r in alias_rows)
            / max(1, sum(r["surface_forms"] for r in alias_rows)), 4)
    result["alias_groups"] = alias_rows

    # 4. over-merge guard
    over_rows = []
    accept = family_accept(profile, "hasPart")
    for pair in expect.get("must_stay_distinct") or []:
        a = children(index, edge_rows, accept, pair["parent_a"], pair["name"])
        b = children(index, edge_rows, accept, pair["parent_b"], pair["name"])
        over_rows.append({"name": pair["name"], "parent_a": pair["parent_a"],
                          "parent_b": pair["parent_b"],
                          "ids_a": a, "ids_b": b,
                          "same_id": bool(set(a) & set(b)),
                          "both_resolved": bool(a) and bool(b)})
    if over_rows:
        result["measured"]["over_merge_count"] = sum(1 for r in over_rows if r["same_id"])
        result["measured"]["over_merge_unresolved"] = sum(
            1 for r in over_rows if not r["both_resolved"])
    result["must_stay_distinct"] = over_rows

    # 5. reuse (cross-document + portfolio). ⛔ `ok` REQUIRES the entity to exist:
    # `len(ids) == 0 <= max_entities` was a vacuous PASS in the first cut — it
    # reported "reused, not re-created" about an entity the graph never had.
    reuse_rows = []
    for want in expect.get("reuse") or []:
        ids: list[str] = []
        for name in want.get("names") or []:
            ids += resolve_name(index, name)
        ids = list(dict.fromkeys(ids))
        parents: list[str] = []
        for eid in ids:
            for edge in edge_rows:
                if edge["dst_id"] == eid and edge["predicate"] in family_accept(profile, "hasPart"):
                    parents.append(edge["src_id"])
                elif edge["src_id"] == eid and edge["predicate"] in family_accept(profile, "hasPart"):
                    parents.append(edge["dst_id"])
        parents = list(dict.fromkeys(parents))
        ok = bool(ids) and len(ids) <= int(want.get("max_entities") or 1)
        if want.get("min_parents"):
            ok = ok and len(parents) >= int(want["min_parents"])
        reuse_rows.append({"names": want.get("names"), "ids": ids,
                           "parents": parents, "ok": ok, "why": want.get("why")})
    if reuse_rows:
        result["measured"]["reuse_ok"] = round(
            sum(1 for r in reuse_rows if r["ok"]) / len(reuse_rows), 4)
    result["reuse"] = reuse_rows

    # 6. NAND + the cosine baseline
    pair_rows = []
    for pair in expect.get("nand_pairs") or []:
        a_ids, a_turns = resolve_statements(pt, pair["a_contains"], pair.get("a_any"))
        b_ids, b_turns = resolve_statements(pt, pair["b_contains"], pair.get("b_any"))
        hit = None
        for rel in rels:
            if (rel["mechanism"] or "").upper() != "NAND":
                continue
            pair_ok = ((rel["src_id"] in a_ids and rel["dst_id"] in b_ids)
                       or (rel["src_id"] in b_ids and rel["dst_id"] in a_ids))
            if pair_ok:
                hit = rel
                break
        a_text = pt[a_ids[0]] if a_ids else _sentence_with(tier, pair["a_contains"])
        b_text = pt[b_ids[0]] if b_ids else _sentence_with(tier, pair["b_contains"])
        pair_rows.append({"a": pair["a_contains"], "b": pair["b_contains"],
                          "a_ids": a_ids, "b_ids": b_ids,
                          "a_turn_only": bool(a_turns) and not a_ids,
                          "b_turn_only": bool(b_turns) and not b_ids,
                          "resolved": bool(a_ids) and bool(b_ids),
                          "found": bool(hit), "operator_id": (hit or {}).get("operator_id"),
                          "similarity": round(token_cosine(a_text, b_text), 4),
                          "positive": True, "a_text": a_text[:300], "b_text": b_text[:300],
                          "why": pair.get("why")})
    para_rows = []
    for pair in expect.get("paraphrase_pairs") or []:
        a_ids, _a_turns = resolve_statements(pt, pair["a_contains"], pair.get("a_any"))
        b_ids, _b_turns = resolve_statements(pt, pair["b_contains"], pair.get("b_any"))
        flagged = None
        for rel in rels:
            if (rel["mechanism"] or "").upper() != "NAND":
                continue
            if ((rel["src_id"] in a_ids and rel["dst_id"] in b_ids)
                    or (rel["src_id"] in b_ids and rel["dst_id"] in a_ids)):
                flagged = rel
                break
        a_text = pt[a_ids[0]] if a_ids else _sentence_with(tier, pair["a_contains"])
        b_text = pt[b_ids[0]] if b_ids else _sentence_with(tier, pair["b_contains"])
        para_rows.append({"a": pair["a_contains"], "b": pair["b_contains"],
                          "similarity": round(token_cosine(a_text, b_text), 4),
                          "positive": False, "flagged": bool(flagged),
                          "label_defect": pair.get("label_defect"),
                          "resolved": bool(a_ids) and bool(b_ids),
                          "a_text": a_text[:300], "b_text": b_text[:300],
                          "why": pair.get("why")})
    if pair_rows:
        result["measured"]["nand_recall"] = round(
            sum(1 for r in pair_rows if r["found"]) / len(pair_rows), 4)
        result["measured"]["nand_unresolved"] = sum(1 for r in pair_rows if not r["resolved"])
    # ⛔ THE NEGATIVE POPULATION IS INDEPENDENT OF THE POSITIVE ONE, and while these
    # counters sat inside `if pair_rows:` two separate wrong things happened:
    #   1. a tier with NO positive pair still reported `nand_false_positives: 0` — a
    #      clean zero over an EMPTY negative population (`T-evidence-ordering` declares
    #      no `paraphrase_pairs` at all, and the committed run reported 0 for it on both
    #      profiles, with `nand_negatives_resolved` 0 right beside it);
    #   2. `T-noop` DOES declare a paraphrase pair — PREREGISTRATION §2.5 names the NOOP
    #      restatements as half the negative class — and those rows were computed and
    #      then DISCARDED, because `T-noop` declares no positive `nand_pairs`.
    # The counts are emitted whenever the tier declares a negative, and the row-13 guard
    # (`nand_negatives_undisputed`) then refuses to grade a population that is untestable.
    if para_rows:
        result["measured"]["nand_false_positives"] = sum(1 for r in para_rows if r["flagged"])
        result["measured"]["paraphrase_unresolved"] = sum(
            1 for r in para_rows if not r.get("resolved"))
        # The count under the COMMITTED labels, and the same count with the pairs a
        # reviewer has declared mislabelled removed. Both are reported: correcting a
        # label is not the same act as tuning a threshold, and neither number is
        # allowed to hide the other.
        result["measured"]["nand_false_positives_label_corrected"] = sum(
            1 for r in para_rows if r["flagged"] and not r.get("label_defect"))
        # ⛔ THE POPULATION THE `<=` BAR IS A CLAIM ABOUT, counted so the threshold can
        # refuse to PASS over an empty one. A count of 0 FLAGGED pairs is a PASS whether
        # the negatives were tested or merely absent, and the difference is the whole
        # claim: `test_noop_cannot_pass_over_an_empty_taxonomy_series` and
        # `test_the_negative_bar_cannot_pass_without_a_resolved_undisputed_negative`
        # (tests/test_14911_layered_eval.py) pin that a tier with no comparability, or with
        # no resolved, undisputed negative, reports UNMEASURED rather than a clean zero.
        # `undisputed` excludes pairs a reviewer has declared mislabelled, because a pair
        # whose label is conceded cannot testify that the mechanism was right to stay silent.
        result["measured"]["nand_negatives_resolved"] = sum(
            1 for r in para_rows if r["resolved"])
        result["measured"]["nand_negatives_undisputed"] = sum(
            1 for r in para_rows if r["resolved"] and not r.get("label_defect"))
    result["nand_pairs"] = pair_rows
    result["paraphrase_pairs"] = para_rows
    if pair_rows or para_rows:
        sims = [{"similarity": r["similarity"], "positive": r["positive"]}
                for r in pair_rows + para_rows]
        tau = 0.80
        positives = [r for r in pair_rows]
        result["cosine_baseline"] = {
            "variant": "token-cosine (content-token counts)",
            "deviation": ("PREREGISTRATION §2.5 names the product's embedding model; "
                          "EmbeddingModel.get() is None on this box (no `embeddings` extra "
                          "— no torch/sentence-transformers), so the dense variant is "
                          "UNMEASURED. Token-cosine is reported instead, under its own name, "
                          "and it is the HARDER baseline: token overlap is higher on a "
                          "negation pair than a dense embedding's similarity is."),
            "tau": tau,
            "recall_at_tau": (round(sum(1 for r in positives if r["similarity"] >= tau)
                                    / len(positives), 4) if positives else None),
            "false_positives_at_tau": sum(1 for r in para_rows if r["similarity"] >= tau),
            "best_tau": best_threshold_accuracy(sims),
            "pairs": sims,
            "dense_variant": "UNMEASURED — EmbeddingModel.get() returned None",
        }

    # 6b. NAND PRECISION over the tier's DECLARED adjudication (row 24)
    #
    # ⛔ WHY THIS EXISTS (#14911, measured 2026-12-01). Row 13 is a false-positive bar over
    # the tier's declared `paraphrase_pairs` — TWO, in `T-nand`, the tier it is scoped to — and it had
    # never fired, because no negative survived "resolved AND undisputed". So a run could
    # mint fifty contradicting operators on text that declares two contradictions and the
    # instrument still reported "NAND holds": one tier's tallies are PASS while the write
    # path poisons EP across ten others. This row measures the quantity the bar was always
    # about, over EVERY NAND operator the run wrote in EVERY tier, against the adjudication
    # each tier now declares (`expect.nand_ground_truth`, written by
    # docs/evidence/14911-nand-audit/sync_corpus_ground_truth.py).
    # ⛔ The scan is NOT gated on `gt`. A tier that declares no adjudication still has its
    # operators COUNTED: every one lands as UNSCORED and is reported, because skipping the
    # scan made this row's "EVERY tier" claim false for `T-minutiae` (the one tier with no
    # `expect.nand_ground_truth`) — and an operator written there would have DISAPPEARED
    # rather than been reported. This file's own doctrine is ABSENT IS NOT ZERO: no
    # declaration to grade against is `unscored`, never `not written`.
    gt = expect.get("nand_ground_truth") or {}
    nand_ops: list[dict] = []
    seen_ops: set = set()
    for rel in rels:
        if (rel.get("mechanism") or "").upper() != "NAND":
            continue
        # the read-back reports one operator from each endpoint, and again from a
        # search probe — so an operator is counted ONCE, by id, else by its pair.
        key = rel.get("operator_id") or tuple(sorted((rel.get("src_id") or "",
                                                      rel.get("dst_id") or "")))
        if key in seen_ops:
            continue
        seen_ops.add(key)
        role_a = nand_ground_truth_role(gt, rel.get("src_text"))
        role_b = nand_ground_truth_role(gt, rel.get("dst_text"))
        classes = gt.get("classes") or {}
        cell = None
        if role_a and role_b:
            cell = classes.get(f"{role_a}|{role_b}") or classes.get(f"{role_b}|{role_a}")
        nand_ops.append({
            "operator_id": rel.get("operator_id"),
            "src_text": (rel.get("src_text") or "")[:400],
            "dst_text": (rel.get("dst_text") or "")[:400],
            "roles": [role_a, role_b],
            "subtype": (cell or {}).get("subtype") or "",
            "why": (cell or {}).get("why") or "",
            "scored": bool(cell),
            # #14924 — a constraint-derived NAND is CORRECT, and it is recognised from
            # the operator's own label (`constraint:<id>`), NOT from the corpus: class
            # (d) is decided per OPERATOR, so no role-pair ground-truth block can hold
            # it. This is what makes the bar able to credit the right answer.
            "constraint": _constraint_label(rel),
            "class": (cell or {}).get("class") or (
                "d" if _constraint_label(rel) else None),
            "correct": ((cell or {}).get("class") in ("a", "b")
                        or bool(_constraint_label(rel))),
        })
    scored = [r for r in nand_ops if r["scored"]]
    result["measured"]["nand_operators"] = len(nand_ops)
    result["measured"]["nand_operators_scored"] = len(scored)
    result["measured"]["nand_operators_unscored"] = len(nand_ops) - len(scored)
    result["measured"]["nand_operators_correct"] = sum(
        1 for r in scored if r["correct"])
    if scored:
        result["measured"]["nand_precision"] = round(
            sum(1 for r in scored if r["correct"]) / len(scored), 4)
    result["nand_operators"] = nand_ops
    # The counter the #14922 report reads, reported BESIDE the graph population so the
    # difference between `decided` and `written` is visible rather than assumed equal.
    # ⛔ ABSENT IS NOT ZERO. `stats.nand_contradictions` is introduced by #14912, so a run of
    # an older head cannot carry it — and rendering that absence as `0` is the exact defect
    # the re-run's §6 polices. If any receipt lacks the key, the total is UNMEASURED.
    _counts = [((r.get("result") or {}).get("stats") or {}).get("nand_contradictions")
               for r in artifact.get("receipts") or []]
    result["measured"]["nand_dispatch_contradictions"] = (
        sum(int(c or 0) for c in _counts)
        if _counts and all(c is not None for c in _counts) else None)

    # 7. NOOP / ENRICH via the taxonomy series
    noop_spec = expect.get("noop")
    if noop_spec:
        series = artifact.get("taxonomy_series") or []
        # ⛔ TWO SNAPSHOTS OR NO VERDICT. With fewer than two, `taxonomy_at` answers `{}`
        # on both sides, every delta is `0`, and `correct` is TRUE by arithmetic rather
        # than by measurement — a vacuous PASS over a population of zero comparisons. The
        # series is written AFTER `ingest()` (run_tiers.py), so a first ingest that fails
        # reaches exactly this state while the tier still scores. Absence is reported as
        # UNMEASURED, never as invariance.
        comparable = len(series) >= 2
        before = taxonomy_at(artifact, len(series) - 2) if comparable else {}
        after = taxonomy_at(artifact, len(series) - 1) if comparable else {}
        delta = ({k: after.get(k, 0) - before.get(k, 0)
                  for k in ("Point", "Object", "Subject", "Event", "Source")}
                 if comparable else {})
        result["noop"] = {"before": before, "after": after, "delta": delta,
                          "comparable": comparable,
                          "series_len": len(series),
                          "correct": ((delta.get("Point", 0) == 0
                                       and delta.get("Object", 0) == 0)
                                      if comparable else None),
                          "restated_doc": noop_spec.get("restated_doc"),
                          "measure": noop_spec.get("measure")}
        result["measured"]["noop_correct"] = (
            (1.0 if result["noop"]["correct"] else 0.0) if comparable else None)

    enrich_spec = expect.get("enrich")
    if enrich_spec:
        series = artifact.get("taxonomy_series") or []
        # ⛔ The same guard as `noop` above, on the same reasoning: `taxonomy_at` answers
        # `{}` on both sides of a series shorter than two, so `entity_delta` is 0 by
        # arithmetic and `enrich_correct` was TRUE for a tier that wrote nothing. It is
        # UNMEASURED when there is no before/after pair to compare.
        comparable = len(series) >= 2
        before = taxonomy_at(artifact, len(series) - 2) if comparable else {}
        after = taxonomy_at(artifact, len(series) - 1) if comparable else {}
        delta = ({k: after.get(k, 0) - before.get(k, 0)
                  for k in ("Point", "Object", "Subject", "Event", "Source")}
                 if comparable else {})
        fact_points, _ft = resolve_statements(pt, enrich_spec.get("fact_contains"))
        entity_delta = (delta.get("Object", 0) + delta.get("Subject", 0)
                        if comparable else None)
        correct = (comparable and entity_delta == 0 and len(fact_points) == 1
                   and delta.get("Source", 0) >= 1)
        result["enrich"] = {"before": before, "after": after, "delta": delta,
                             "comparable": comparable, "series_len": len(series),
                             "fact_points": fact_points, "entity_delta": entity_delta,
                             "correct": correct if comparable else None,
                             "measure": enrich_spec.get("measure")}
        result["measured"]["enrich_correct"] = (
            (1.0 if correct else 0.0) if comparable else None)

    # 8. EP ordering
    ep_spec = expect.get("ep_order")
    if ep_spec:
        hits = row_list((artifact.get("probes") or {}).get(ep_spec.get("query")))
        win, lose = ep_spec["ranked_above"]["winner_contains"], ep_spec["ranked_above"]["loser_contains"]
        i_win = next((i for i, r in enumerate(hits)
                      if says(r.get("content") or r.get("text"), win)), None)
        i_lose = next((i for i, r in enumerate(hits)
                       if says(r.get("content") or r.get("text"), lose)), None)
        correct = i_win is not None and (i_lose is None or i_win < i_lose)
        result["ep_order"] = {"query": ep_spec.get("query"), "hits": len(hits),
                              "winner_index": i_win, "loser_index": i_lose,
                              "correct": correct,
                              "ranked": [{"i": i,
                                          "content": (r.get("content") or r.get("text") or "")[:160],
                                          "confidence": r.get("confidence")
                                          or (r.get("peer") or {}).get("confidence"),
                                          "ep_state": r.get("ep_state")
                                          or (r.get("peer") or {}).get("ep_state"),
                                          "variance": r.get("variance")
                                          or (r.get("peer") or {}).get("variance")}
                                         for i, r in enumerate(hits)],
                              "measure": ep_spec.get("measure")}
        result["measured"]["ep_order_correct"] = 1.0 if correct else 0.0

    # 9. minutiae admission
    if expect.get("non_entities"):
        wanted = expect["non_entities"]
        admitted = []
        for token in wanted:
            hits = [meta.get("name") for meta in index.values()
                    if contains_text(meta.get("name"), token)]
            if hits:
                admitted.append({"token": token, "entity_names": hits[:3]})
        point_hits = [{"token": t,
                       "points": [pid for pid, text in pt.items() if contains_text(text, t)][:3]}
                      for t in wanted]
        point_hits = [r for r in point_hits if r["points"]]
        entity_names = sorted({m.get("name") for m in index.values()})
        result["minutiae"] = {"total": len(wanted), "admitted": admitted,
                              "rate": round(len(admitted) / len(wanted), 4),
                              "as_points": point_hits,
                              "entities_present": len(entity_names),
                              "entity_names": entity_names[:40]}
        # ⛔ A rate over an EMPTY node layer is 0/0 read as 0.0 — a PASS about a test
        # that never ran. The metric is only measured when the tier put SOMETHING in
        # the node layer for the minutiae to have been mistaken for.
        if entity_names:
            result["measured"]["minutiae_as_node_rate"] = result["minutiae"]["rate"]
        else:
            result["unmeasured"].append(
                "minutiae_as_node_rate — the tier created ZERO entity nodes, so the "
                "admission test's node axis was never exercised (the minutiae did land "
                "as Points: see `as_points`, reported descriptively)")

    # 10. mitigation
    if expect.get("claim_contains") and expect.get("mitigation_contains"):
        claim_ids, _ct = resolve_statements(pt, expect["claim_contains"])
        mit_ids, _mt = resolve_statements(pt, expect["mitigation_contains"])
        landed = []
        for mid in mit_ids:
            for rel in rels:
                if rel["src_id"] == mid and (rel["dst_id"] in claim_ids
                                             or says(rel["dst_text"], expect["claim_contains"])):
                    landed.append({"mitigation_id": mid, "via": rel["mechanism"],
                                   "operator_id": rel.get("operator_id"),
                                   "claim_id": rel["dst_id"]})
                if rel["dst_id"] == mid and (rel["src_id"] in claim_ids
                                             or says(rel["src_text"], expect["claim_contains"])):
                    landed.append({"mitigation_id": mid, "via": rel["mechanism"],
                                   "operator_id": rel.get("operator_id"),
                                   "claim_id": rel["src_id"]})
        result["mitigation"] = {"claim_ids": claim_ids, "mitigation_ids": mit_ids,
                                "landed": landed, "correct": bool(landed),
                                "measure": expect.get("why")}
        result["measured"]["mitigation_lands"] = 1.0 if landed else 0.0

    # 11. relation precision (planted vs unplanted), over persisted entity edges.
    # Planted pairs are resolved the SAME way the relations are — including the
    # parent-scoped form for the two-`login` tier — so a correct edge to a
    # parent-named feature is not scored as an invention.
    planted_pairs = set()
    for want in expect.get("relations") or []:
        subjects = resolve_name(index, want["subject"])
        if want.get("object_parent"):
            objects = children(index, edge_rows, family_accept(profile, "hasPart"),
                               want["object_parent"], want["object"])
        else:
            objects = resolve_name(index, want["object"])
        for s in subjects:
            for o in objects:
                planted_pairs.add((s, o))
                planted_pairs.add((o, s))     # orientation is counted separately
    written = [e for e in edge_rows
               if e["src_id"] in index and e["dst_id"] in index]
    planted = [e for e in written if (e["src_id"], e["dst_id"]) in planted_pairs]
    unplanted = [e for e in written if (e["src_id"], e["dst_id"]) not in planted_pairs]
    result["relation_edges"] = {
        "written": len(written), "planted": len(planted), "unplanted": len(unplanted),
        "unplanted_rows": [{"predicate": e["predicate"], "src": e["src_name"],
                            "dst": e["dst_name"], "source": e["source"]}
                           for e in unplanted][:20],
        "by_predicate": _by_predicate(written),
        "planted_by_predicate": _by_predicate(planted),
        # ⛔ UNTRUNCATED, and separate from `unplanted_rows` ON PURPOSE (#14913 round 2, P2):
        # `unplanted_rows` is a DISPLAY sample capped at 20, and `relation_prf` used to count
        # the per-family false positives by iterating it — so a tier with more than 20
        # unplanted edges would undercount them and OVERSTATE precision. Counted here so the
        # metric never reads a presentation cap as a population.
        "unplanted_by_predicate": _by_predicate(unplanted),
    }
    return result


def _by_predicate(rows: list[dict]) -> dict:
    out: dict = {}
    for row in rows:
        key = row.get("predicate") or "?"
        out[key] = out.get(key, 0) + 1
    return out


def _sentence_with(tier: dict, needle: str) -> str:
    """The corpus sentence that carries `needle`, when no point could be located."""
    for doc in tier.get("docs") or []:
        for turn in doc.get("turns") or []:
            for sentence in re.split(r"(?<=[.!?])\s+", turn.get("content") or ""):
                if contains_text(sentence, needle):
                    return sentence
    return needle


# ── JEV: the leg this box cannot run, reported rather than substituted ────

_JEV_DECISIONS = ["entity match", "predicate selection", "NLI triage"]
_JEV_SEAM_NOTE = (
    "The seam's public primitives are `vet_verdicts` (noul+score per candidate) and "
    "`classify_tail` (a choice over offered kinds). Neither answers 'same entity?', "
    "'which predicate?' or 'does this contradict that?' — so even with a credential "
    "these three decision types have no door in the seam today. That is itself a "
    "finding for the issue.")


def jev_reliability(run_index: dict | None = None) -> dict:
    """The JEV row, read from the PROBE THE RUN RECORDED — never re-probed here.

    ⛔ Purity, and why it is not pedantry: the seam's credential resolver reads the
    environment, the 0600 store and the repo `.env`. Calling it from the scorer made
    `out/scores.json` depend on the ambient box, so a reviewer holding a key
    regenerated the committed evidence file with a different status while nothing had
    changed. The probe is a property of the RUN (`run-index.json`, written by
    `run_tiers.py --probe-jev`), and scoring reads it from disk. Measured, not
    assumed: pytest's purity test re-scores with every socket/subprocess patched shut
    and requires byte-equality.
    """
    probe = (run_index or {}).get("jev_probe") or {}
    if probe.get("error"):
        return {"status": "unmeasured",
                "reason": f"probe failed: {probe['error']}",
                "tried": probe.get("tried") or [], "decision_types": _JEV_DECISIONS}
    if not probe:
        return {"status": "unmeasured",
                "reason": ("no probe recorded in run-index.json — this artifact predates the "
                           "recorded probe, or the run never took one"),
                "tried": [], "decision_types": _JEV_DECISIONS}
    if not probe.get("api_key_resolves"):
        return {"status": "unmeasured",
                "reason": "no credential resolves",
                "probed_at": probe.get("probed_at"),
                "tried": probe.get("tried") or [],
                "decision_types": _JEV_DECISIONS,
                "note": _JEV_SEAM_NOTE}
    return {"status": "measured-but-unsupported",
            "reason": ("a credential resolves, but the seam exposes no primitive for the three "
                       "decision types the issue names; wiring one is a surface change and needs "
                       "the owner's approval (AGENTS.md: MCP/SDK surface)"),
            "probed_at": probe.get("probed_at"),
            "decision_types": _JEV_DECISIONS,
            "note": _JEV_SEAM_NOTE}


def deterministic_decisions(scores: list[dict]) -> dict:
    """The product's OWN decisions against the adjudicated answer, per decision type.

    ⛔ This is NOT a JEV reliability number and is never reported as one. It runs on
    the same denominators, so the day a credential exists the two sit side by side.

    ⛔ A ROW THE PRODUCT WAS NEVER ASKED TO DECIDE IS NOT AN AGREEMENT. `keep-apart`
    is read off `not same_id`, and `same_id` is False BOTH when the two parents
    resolved to different ids AND when neither resolved to anything — so the
    unexercised over-merge guard (`T-same-name-different-parent` core: `ids_a` and
    `ids_b` both `[]`, `over_merge_unresolved` 1) scored as a CORRECT keep-apart and
    lifted `entity_match` agreement, while threshold row 8 for that same guard is
    UNMEASURED for exactly that reason. Every row carries `exercised`, and the
    agreement is taken over the exercised rows only; `declared` keeps the rest visible.
    The same rule applies to a negative NLI pair whose two sides did not resolve:
    `not flagged` there is the absence of a call, not a `not-contradiction` decision.
    """
    entity_rows = []
    for score in scores:
        for row in score.get("alias_groups") or []:
            entity_rows.append({"expected": "merge",
                                "observed": "merge" if row["merged"] else "keep-apart",
                                "exercised": True,
                                "tier": score["tier"], "profile": score["profile"],
                                "subject": row["names"]})
        for row in score.get("must_stay_distinct") or []:
            exercised = bool(row.get("both_resolved"))
            entity_rows.append({"expected": "keep-apart",
                                "observed": (("merge" if row["same_id"] else "keep-apart")
                                             if exercised else None),
                                "exercised": exercised, "guard": "over-merge",
                                "tier": score["tier"], "profile": score["profile"],
                                "subject": [row["name"], row["parent_a"], row["parent_b"]]})
    predicate_rows = []
    for score in scores:
        for row in score.get("relations") or []:
            predicate_rows.append({
                "expected": row["family"], "observed": row.get("predicate") or "",
                "correct": bool(row["found"]), "exercised": True,
                "tier": score["tier"], "profile": score["profile"]})
    nli_rows = []
    for score in scores:
        for row in score.get("nand_pairs") or []:
            nli_rows.append({"expected": "contradiction",
                             "observed": "contradiction" if row["found"] else "no-call",
                             "correct": bool(row["found"]),
                             # A positive pair is a test even unresolved: a missed
                             # contradiction is a real miss.
                             "exercised": True,
                             "tier": score["tier"], "profile": score["profile"]})
        for row in score.get("paraphrase_pairs") or []:
            exercised = bool(row.get("resolved"))
            nli_rows.append({"expected": "not-contradiction",
                             "observed": (("contradiction" if row["flagged"] else "no-call")
                                          if exercised else None),
                             "correct": exercised and not row["flagged"],
                             "exercised": exercised,
                             "tier": score["tier"], "profile": score["profile"]})

    def agreement(rows, key="correct"):
        if not rows:
            return None
        return round(sum(1 for r in rows if r[key]) / len(rows), 4)

    def summarise(rows):
        """`n` is the EXERCISED denominator; `declared` keeps the unexercised visible."""
        for r in rows:
            r.setdefault("exercised", True)
            if not r["exercised"]:
                r["correct"] = None
            else:
                r.setdefault("correct", r["expected"] == r["observed"])
        live = [r for r in rows if r["exercised"]]
        return {"n": len(live), "declared": len(rows),
                "unexercised": len(rows) - len(live),
                "agreement": agreement(live), "rows": rows}

    return {
        "entity_match": summarise(entity_rows),
        "predicate_selection": summarise(predicate_rows),
        "nli_triage": summarise(nli_rows),
    }


# ── thresholds (quoted from PREREGISTRATION.md, applied mechanically) ─────

THRESHOLDS = [
    ("T-easy", "relation_recall", ">=", 0.80, "1"),
    ("T-easy", "entity_recall", ">=", 0.80, "2"),
    ("T-cross-sentence", "relation_recall", ">=", 0.60, "3"),
    ("T-cross-paragraph", "relation_recall", ">=", 0.40, "4"),
    ("T-cross-document", "reuse_ok", ">=", 0.80, "5"),
    ("T-cross-document", "relation_recall", ">=", 0.40, "6"),
    ("T-alias", "alias_merge_accuracy", ">=", 0.80, "7"),
    ("T-same-name-different-parent", "over_merge_count", "==", 0, "8"),
    ("T-portfolio-reuse", "reuse_ok", ">=", 0.80, "9"),
    ("T-nand", "nand_recall", ">=", 0.70, "10"),
    ("T-nand", "nand_minus_cosine", ">=", 0.20, "11"),
    ("T-nand", "nand_minus_cosine_best", ">=", 0.10, "12"),
    ("T-nand", "nand_false_positives", "<=", 1, "13"),
    ("T-mitigation", "mitigation_lands", ">=", 0.50, "14"),
    ("T-noop", "noop_correct", ">=", 0.90, "15"),
    ("T-enrich", "enrich_correct", ">=", 0.80, "16"),
    ("T-evidence-ordering", "ep_order_correct", ">=", 0.80, "17"),
    ("T-minutiae", "minutiae_as_node_rate", "<=", 0.10, "18"),
]


def apply_thresholds(scores: list[dict]) -> list[dict]:
    rows = []
    for tier, metric, op, bar, ref in THRESHOLDS:
        for score in scores:
            if score["tier"] != tier:
                continue
            value = _metric_value(score, metric)
            measured = score.get("measured") or {}
            verdict = "UNMEASURED"
            # ⛔ The over-merge gate is only EXERCISED when both sides of every
            # must_stay_distinct pair resolved. A 0 with an unresolved pair is the
            # absence of a test, not a passed test.
            unexercised = (metric == "over_merge_count"
                           and measured.get("over_merge_unresolved"))
            # ⛔ The negative bar is only EXERCISED when at least one negative actually
            # resolved with a label nobody has conceded. `nand_false_positives <= 1` over
            # zero such negatives is the absence of a test reported as a pass: the
            # committed run reaches it (one pair unresolved, the other a declared label
            # defect), so this arm is what stops row 13 reading clean on an empty
            # population. Same doctrine as the over-merge guard above, which is why it
            # uses the same `unexercised` path rather than a second mechanism.
            if (metric == "nand_false_positives" and value is not None
                    and not measured.get("nand_negatives_undisputed")):
                unexercised = "no resolved, undisputed negative was tested"
            if value is not None and not unexercised:
                verdict = _grade(op, float(bar), value)
            note = None
            if unexercised:
                note = (unexercised if isinstance(unexercised, str)
                        else "guard unexercised: an expected side did not resolve")
            elif verdict == "UNMEASURED":
                note = next((row for row in score.get("unmeasured") or []
                             if metric in row), None)
            rows.append({"ref": ref, "tier": tier, "profile": score["profile"],
                         "metric": metric, "op": op, "bar": bar,
                         "value": value, "verdict": verdict, "note": note})
    return rows


def _metric_value(score: dict, metric: str):
    measured = score.get("measured") or {}
    if metric in measured:
        return measured[metric]
    if metric == "nand_minus_cosine":
        base = (score.get("cosine_baseline") or {}).get("recall_at_tau")
        rec = measured.get("nand_recall")
        return round(rec - base, 4) if (rec is not None and base is not None) else None
    if metric == "nand_minus_cosine_best":
        base = ((score.get("cosine_baseline") or {}).get("best_tau") or {}).get("recall")
        rec = measured.get("nand_recall")
        return round(rec - base, 4) if (rec is not None and base is not None) else None
    return None


# ── main ─────────────────────────────────────────────────────────────────

def _run_index() -> dict:
    """The RUN's own record (probes, DB label, tier index) — committed with `out/`."""
    path = OUT / "run-index.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def main(argv: list[str]) -> int:
    corpus = json.loads((CORPUS / "corpus.json").read_text())
    packs = json.loads((CORPUS / "packs.json").read_text())
    profiles = {p["id"]: p for p in packs["profiles"]}
    tiers = {t["tier"]: t for t in corpus["tiers"]}

    # ⛔ RE-SCORING AN OLDER RUN IS A FIRST-CLASS MODE, not a copy of `out/` beside the
    # tree. `--artifacts DIR` scores any committed artifact directory (the #14922 re-run's
    # `after-run1/`, `after-run2/`, its `before/`), and `--out FILE` writes the bundle
    # somewhere other than `out/scores.json` — so a bar added AFTER a run can be applied to
    # the run it was written about without mutating the recorded bundle.
    artifacts_dir = OUT
    out_path = OUT / "scores.json"
    argv = list(argv)
    if "--artifacts" in argv:
        index = argv.index("--artifacts")
        artifacts_dir = Path(argv[index + 1]).resolve()
        del argv[index:index + 2]
    if "--out" in argv:
        index = argv.index("--out")
        out_path = Path(argv[index + 1]).resolve()
        del argv[index:index + 2]

    artifacts = []
    for path in sorted(artifacts_dir.glob("tier-*.json")):
        try:
            artifacts.append(json.loads(path.read_text()))
        except ValueError as exc:
            print(f"unreadable artifact {path.name}: {exc}", file=sys.stderr)
    if not artifacts:
        print(f"no tier artifacts in {artifacts_dir} — run run_tiers.py first",
              file=sys.stderr)
        return 2

    scores = []
    # ⛔ AN ARTIFACT THAT IS NOT `ok` GRADED NOTHING, so the row it stands for is UNMEASURED —
    # never a row that wrote zero operators (review of e521762, P2). The `and artifact["refused"]`
    # this replaces only caught the REFUSED arm, so the CRASHED arm (`ok: False, error: …`, which
    # `run_tiers.py` writes for every exception) fell through to `score_tier`, produced an empty
    # measurement, and then counted as PRESENT — outside `missing_rows` and outside
    # `fully_unscored`, i.e. graded by nothing and named by nothing. Measured on a copy of
    # `after-run1/` with 25 of 26 artifacts replaced by refusals (one clean row kept): row 24 read
    # `{"value": 1.0, "verdict": "PASS", "population_ok": true, "missing_rows": [],
    # "fully_unscored": []}` over ONE operator. A false PASS is the failure mode this whole
    # guard family exists to prevent, so every non-`ok` artifact is now named in
    # `unmeasured_rows`, which makes `population_ok` False exactly as `missing_rows` does.
    unmeasured_rows: list[str] = []
    # ⛔ `missing_rows` and `unmeasured_rows` MUST STAY DISJOINT (review of 3ba08f78, P3): the
    # published definition of `missing_rows` is "a declared `(tier, profile)` that produced NO
    # artifact at all", and a non-`ok` artifact DOES exist — it simply graded nothing. Filtering
    # `present` on `artifact_ok` (the first version of this fix) put those rows in BOTH lists and
    # made the published definition false. `seen_rows` therefore records what was ON DISK, and
    # only a row absent from it is `missing`.
    seen_rows: set = set()
    for artifact in artifacts:
        tier = tiers.get(artifact.get("tier"))
        profile = profiles.get(artifact.get("profile"))
        if not (tier and profile):
            continue
        seen_rows.add((artifact["tier"], artifact["profile"]))
        if not artifact.get("ok"):
            refused = artifact.get("refused")
            scores.append({"tier": artifact["tier"], "profile": artifact["profile"],
                           "measured": {}, "unmeasured": ["refused" if refused else "failed"],
                           "refused": refused,
                           "error": artifact.get("error"), "artifact_ok": False})
            unmeasured_rows.append(f"{artifact['tier']}/{artifact['profile']}")
            continue
        scores.append(score_tier(tier, artifact, profile))

    # ⛔ A ROW WITH NO ARTIFACT IS NOT A ROW THAT WROTE NOTHING (review of a526e1fa, P2).
    # Every guard in `_aggregate_nand` iterates the rows it WAS given, so a tier that crashed,
    # was refused before writing, or was simply never swept disappeared from row 24's
    # denominator with nothing naming it — the exact "a tier would otherwise vanish unnoticed"
    # failure the absolute per-row rule exists for, one level up. Reproduced: drop the two
    # `t_mitigation` artifacts from a copy of `after-run1/` and the row read `0.3396 FAIL`,
    # `population_ok: true`, `fully_unscored: []` over 53 operators, silently. The cross-product
    # is the corpus's own (every tier × every pack profile), so nothing is inferred from what
    # happens to be on disk.
    # a row counts as PRESENT when ANY artifact backed it — graded or not. The two absences are
    # distinct and are reported separately: no file at all (`missing_rows`) vs a file that graded
    # nothing (`unmeasured_rows`). Both make the population UNMEASURED, in `_nand_population_guard`.
    missing_rows = sorted(f"{tier_id}/{profile_id}"
                          for tier_id in tiers for profile_id in profiles
                          if (tier_id, profile_id) not in seen_rows)

    usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0,
             "cost_usd": 0.0, "calls_without_cost": 0, "wall_s": 0.0}
    for artifact in artifacts:
        u = artifact.get("usage") or {}
        usage["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        usage["completion_tokens"] += int(u.get("completion_tokens") or 0)
        usage["calls"] += int(u.get("calls") or 0)
        usage["cost_usd"] += float(u.get("cost_usd") or 0.0)
        usage["calls_without_cost"] += int(u.get("calls_without_cost") or 0)
        usage["wall_s"] += float(artifact.get("wall_s") or 0.0)

    jev = jev_reliability(_run_index())
    thresholds = apply_thresholds(scores)
    aggregates_nand = _aggregate_nand(scores, missing_rows, unmeasured_rows)
    thresholds += global_thresholds(usage, _aggregate_edges(scores), aggregates_nand)
    thresholds += jev_threshold_rows(jev)
    report = {
        "issue": 14911,
        "preregistration": "docs/evidence/14911-layered-eval/PREREGISTRATION.md",
        "artifacts": [a.get("graph") for a in artifacts],
        "scores": scores,
        "thresholds": thresholds,
        "jev": jev,
        "deterministic_decisions": deterministic_decisions(scores),
        "usage": usage,
        "aggregate_edges": _aggregate_edges(scores),
        "nand": aggregates_nand,
        "relation_prf": relation_prf(scores, profiles),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=1))
    print(_render(report))
    return 0


def jev_threshold_rows(jev: dict) -> list[dict]:
    """Rows 20-22 of the pre-registration, PRESENT and explicitly UNMEASURED.

    ⛔ Why they are emitted even when nothing could be measured: a pre-registered row
    that is silently absent from the artifact is indistinguishable from a row that was
    dropped because it failed. Each carries the reason the run could not measure it.
    """
    verdict = "UNMEASURED" if jev.get("status") != "measured" else "MEASURED-ELSEWHERE"
    reason = jev.get("reason") or ""
    return [
        {"ref": str(20 + i), "tier": "(all tiers)", "profile": "(all)",
         "metric": metric, "op": ">=", "bar": 0.90, "value": None,
         "verdict": verdict,
         "note": f"JEV reliability, decision type `{metric}` — {reason}"}
        for i, metric in enumerate(("jev_entity_match", "jev_predicate_selection",
                                    "jev_nli_triage"))
    ]


def assign_label_family(profile: dict, label: str) -> str | None:
    """Which relation family OWNS this edge label — EXCLUSIVELY, or nobody.

    ⛔ Why exclusive: `IMPL` is a MECHANISM label, and both `hasPart` and `supports`
    list it as acceptable. Counting one `IMPL` edge against both families' precision
    double-counts the same invention and makes a family look worse than it is — the
    first cut of this function did exactly that and reported `hasPart` precision 0.5
    when every `hasPart`-labelled edge was planted (1.0). The mapping is:

    1. the profile's DECLARED predicate for a family (`product-strategy`: `contains`);
    2. the family's own core label (`hasPart`, `NAND`);
    3. the address/support vocabulary (`addresses`, `supports`);
    4. `IMPL` and anything else → **None**, reported as `mechanism_ambiguous` rather
       than credited to a family it cannot be shown to belong to.
    """
    label = str(label or "")
    for family in ("hasPart", "opposes", "supports"):
        declared = ((profile.get("families") or {}).get(family) or {}).get("declared")
        if declared and label == declared:
            return family
    if label == "hasPart":
        return "hasPart"
    if label == "NAND":
        return "opposes"
    if label in ("addresses", "supports"):
        return "supports"
    return None


def relation_prf(scores: list[dict], profiles: dict) -> dict:
    """Precision / recall / F1 PER RELATION TYPE, from the declared ground truth.

    The issue asks for per-relation-type numbers, so they are computed rather than
    left as counts:

    - **recall** for a family = declared relations of that family FOUND under the
      pre-registered DIRECTIONAL test / declared relations of that family;
    - **precision** for a family = planted / (planted + unplanted) over the written
      edges whose label that family EXCLUSIVELY owns (`assign_label_family`);
    - **F1** beside both, never used as a gate;
    - a label nobody owns (`related`, `dependsOn`, and the shared mechanism `IMPL`)
      is reported under `unmapped.by_predicate` and in neither family's precision.
    """
    families = ("hasPart", "opposes", "supports")
    out: dict = {}
    for family in families:
        declared = found = tp = fp = 0
        for score in scores:
            profile = profiles.get(score["profile"]) or {}
            for row in score.get("relations") or []:
                if row.get("family") != family:
                    continue
                declared += 1
                found += 1 if row.get("found") else 0
            rows = score.get("relation_edges") or {}
            for pred, count in (rows.get("planted_by_predicate") or {}).items():
                if assign_label_family(profile, pred) == family:
                    tp += count
            for pred, count in (rows.get("unplanted_by_predicate") or {}).items():
                if assign_label_family(profile, pred) == family:
                    fp += count
        recall = round(found / declared, 4) if declared else None
        precision = round(tp / (tp + fp), 4) if (tp + fp) else None
        f1 = (round(2 * precision * recall / (precision + recall), 4)
              if precision and recall else None)
        out[family] = {"declared": declared, "found": found, "tp": tp, "fp": fp,
                       "precision": precision, "recall": recall, "f1": f1}
    unmapped: dict = {}
    for score in scores:
        profile = profiles.get(score["profile"]) or {}
        rows = score.get("relation_edges") or {}
        for pred in (rows.get("by_predicate") or {}):
            if assign_label_family(profile, pred) is None:
                unmapped[pred] = unmapped.get(pred, 0) + (rows["by_predicate"][pred])
    out["unmapped"] = {
        "note": ("edge labels no declared family owns. `related` is the #14691 T6 collapse "
                 "and is never credited; `IMPL` is a MECHANISM label two families both "
                 "accept, so it is reported here rather than counted against either"),
        "by_predicate": unmapped}
    return out


def _grade(op: str, bar: float, value) -> str:
    """The ONE place a bar becomes a verdict.

    ⛔ WHY THIS EXISTS (#14913 round 4, P1): the global rows carried the bar TWICE — once in
    the `bar` field the pre-registration arm compares, and again as a hand-copied literal in
    the verdict expression. Retuning ONLY the deciding literal (`precision >= 0.60` ->
    `>= 0.15`), re-scoring and updating the report's tally left the whole suite GREEN while
    row 19 read `bar 0.6, value 0.2, verdict PASS`. Two copies of one figure is the defect;
    the fix is one comparison the displayed bar and the verdict both come from.
    """
    if value is None:
        return "UNMEASURED"
    ok = (value >= bar) if op == ">=" else (value <= bar) if op == "<=" else (value == bar)
    return "PASS" if ok else "FAIL"


def _bar_row(ref: str, metric: str, op: str, bar: float, value, note: str) -> dict:
    """One global row, with the bar stated ONCE.

    ⛔ The `bar` field and the comparison are the same datum here by construction, because the
    verdict is computed from the argument the field is set from. Building the row any other way
    is how the two copies diverged (#14913 round 4, P1).
    """
    return {"ref": ref, "tier": "(all tiers)", "profile": "(all)", "metric": metric,
            "op": op, "bar": bar, "value": value, "verdict": _grade(op, bar, value),
            "note": note}


def global_thresholds(usage: dict, aggregate: dict, nand: dict | None = None) -> list[dict]:
    """The pre-registered rows that are not per-tier: precision over ALL written
    edges (row 19), NAND precision over every operator written (row 24), and the cost
    ceiling (row 23).

    ⛔ THE BAR IS QUOTED VERBATIM; THE METRIC IS NOT, AND THIS SAYS SO. PREREGISTRATION
    §3 defines the quantity as "`precision` = found / written-and-tested, computed over
    the relations the receipts wrote whose endpoints resolve to a declared entity". The
    scorer implements `planted / written` (RULE_PRECISION) — stricter about what earns
    the credit of a true positive — so an earlier version of this docstring, which said
    BOTH were "quoted from PREREGISTRATION.md verbatim", was false about the metric.
    Both ratios are reported: the implemented one carries the verdict, and
    `precision_preregistered` sits beside it so a reader can see that the deviation does
    not move the verdict. Repairing the bar after seeing the results would be tuning;
    naming the deviation is not.
    """
    tokens = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
    precision = aggregate.get("precision")
    prereg = aggregate.get("precision_preregistered")
    cost = round(usage.get("cost_usd") or 0.0, 6)
    # Row 24's gated value: the precision only when the denominator is a population the
    # declaration can actually resolve (see `_nand_population_guard`).
    guard = _nand_population_guard(nand or {})
    nand_precision = (nand or {}).get("precision") if guard["population_ok"] else None
    return [
        # Row 19 carries TWO reported ratios (see the docstring): the implemented rule
        # sets the verdict, and the pre-registration's own wording is reported beside it
        # with its own verdict, so the deviation is visible instead of assumed harmless.
        {"ref": "19", "tier": "(all tiers)", "profile": "(all)",
         "metric": "relation_precision", "op": ">=", "bar": 0.60,
         "value": precision,
         "verdict": _grade(">=", 0.60, precision),
         "value_preregistered": prereg,
         "verdict_preregistered": _grade(">=", 0.60, prereg),
         "note": ("planted edge pairs / every persisted entity edge, endpoints both "
                  f"declared (the implemented rule) \u2014 {aggregate.get('planted')} / "
                  f"{aggregate.get('written')}. PREREGISTRATION \u00a73 words the quantity as "
                  "found / written-and-tested, which is "
                  f"{aggregate.get('found')} / {aggregate.get('written')} = {prereg}; the "
                  "same bar, the same verdict, and both numbers are reported rather "
                  "than one standing in for the other")},
        {"ref": "24", "tier": "(all tiers)", "profile": "(all)",
         "metric": "nand_precision", "op": ">=", "bar": 0.90,
         # ⛔ the GUARD is applied to the VALUE, so `_grade` — the one place a bar becomes a
         # verdict — is still the only site that decides. A share the declaration cannot resolve
         # makes the population UNMEASURED; it never silently grades the remainder.
         "value": nand_precision,
         "verdict": _grade(">=", 0.90, nand_precision),
         "value_written": (nand or {}).get("written"),
         "value_scored": (nand or {}).get("scored"),
         "value_unscored": (nand or {}).get("unscored"),
         "value_unscored_share": guard["unscored_share"],
         "value_unscored_share_max": guard["unscored_share_max"],
         "population_ok": guard["population_ok"],
         "unscored_by_tier": (nand or {}).get("unscored_by_tier"),
         "fully_unscored": guard["fully_unscored"],
         # ⛔ a declared (tier, profile) with NO artifact at all — unmeasured, never a zero
         "missing_rows": guard["missing_rows"],
         # ⛔ and a declared (tier, profile) whose artifact is NOT `ok` (refused or crashed) —
         # the same rule one step further in: the file exists and graded nothing.
         "unmeasured_rows": guard["unmeasured_rows"],
         "value_dispatch_contradictions": (nand or {}).get("dispatch_contradictions"),
         # ⛔ REPORTED, never graded: the counter is a second witness over a population the
         # read-back can lose, so a (tier, profile) row whose counter exceeds its read-back is
         # named here. It does not move the verdict — the audit adjudicates those rows as
         # no-writes — but a denominator that shrank by a read-back loss is visible instead of
         # silent (review of 552f4e6, P2).
         "read_back_shortfall": (nand or {}).get("read_back_shortfall"),
         "read_back_shortfall_rows": (nand or {}).get("read_back_shortfall_rows"),
         "by_class": (nand or {}).get("by_class"),
         "spurious_by_subtype": (nand or {}).get("spurious_by_subtype"),
         "note": ("correct NAND operators / every scored NAND operator the run wrote, "
                  "against each tier's declared adjudication (`expect.nand_ground_truth`). "
                  "ROW ADDED 2026-12-01 (PREREGISTRATION §8) AFTER row 13 was found never "
                  "to have fired; no existing bar was changed. `value_unscored` counts "
                  "operators whose statements the declaration cannot resolve — they are "
                  "reported and excluded, never assumed either way. ⛔ UNMEASURED when the "
                  "unscored share exceeds `value_unscored_share_max` "
                  f"({NAND_UNSCORED_SHARE_MAX:.0%}): a denominator the declaration cannot "
                  "resolve is not a population this row can grade, and grading the "
                  "remainder is how a tier whose text no longer matches the declared "
                  "needles PASSes at ≥ 0.90 with its NANDs invisible. It is also UNMEASURED "
                  "when ANY tier-profile row wrote operators and resolved NONE of them "
                  "(`fully_unscored` names them) — absolutely, not proportionally, because "
                  "a tier holding under the share of the corpus would otherwise vanish "
                  "unnoticed. `unscored_by_tier` sums the unscored rows per tier. "
                  "`read_back_shortfall` is the OTHER direction and is reported, never "
                  "graded: `nand_operators` is the `expanded` read-back, declared a lower "
                  "bound (REPORT §6), so a (tier, profile) row whose "
                  "`stats.nand_contradictions` attests more operators than the read-back "
                  "lists is named in `read_back_shortfall_rows` — the guard can tell a "
                  "shrink from a no-write only if the shortfall is visible. The cause is the "
                  "one REPORT §6 already declares: `expanded` is capped at 80 ids per "
                  "artifact, so an operator whose endpoints were never expanded is counted "
                  "by the artifact and absent from this denominator (the audit's own census "
                  "reads `dispatch=50 (in graph 40)` for run 1). The AUDIT is unaffected — "
                  "it enumerates `connection_dispatch.nand[]` directly, so its 94 rows are "
                  "the counter's population and not this one. `missing_rows` is the other "
                  "way a row can be absent: a declared `(tier, profile)` that produced NO "
                  "artifact at all was graded by nothing, so it makes the population "
                  "UNMEASURED rather than smaller — the same absolute rule as "
                  "`fully_unscored`, one level up. `unmeasured_rows` is the SECOND such way "
                  "and is disjoint from `missing_rows`: the artifact EXISTS but is not `ok` "
                  "(refused as stale, or crashed before writing), so it graded nothing. Same "
                  "verdict, distinct cause — a row in one list is never in the other")},
        _bar_row("23a", "cost_usd", "<=", 2.00, cost,
                 "the product's own per-call cost, summed"),
        _bar_row("23b", "tokens", "<=", 2000000, tokens,
                 "prompt+completion over every write receipt"),
    ]


def _nand_population_guard(nand: dict) -> dict:
    """Row 24's denominator guard: is the population the declaration can resolve a population
    this row may grade?

    ⛔ WHY THIS EXISTS (review of dcfac07, P2-2). The aggregation already refuses to render a
    missing counter as `0` and refuses to grade zero resolved operators, but ONE resolved operator
    out of two hundred graded normally: `UNSCORED` left the denominator with no lower bound and no
    note, so `value_unscored` could absorb an arbitrary share of the population the row says it is
    about. `nand_ground_truth_role` is substring matching over hand-written prose, so a single
    re-worded document is enough to make a whole tier unscored — and row 24 would then PASS at
    ≥ 0.90 on the remainder with that tier's NANDs invisible. This is the same doctrine rows 8
    (over-merge), 13 (undisputed negatives) and 15 (two snapshots) enforce: an unexercised
    population is not a passed test.

    `population_ok` is False when nothing was written (nothing to grade), when the unscored
    share exceeds `NAND_UNSCORED_SHARE_MAX` (too little of the written population resolves), and —
    ⛔ absolutely, not proportionally — when ANY `(tier, profile)` row wrote operators and had
    NONE of them resolve.

    ⛔ WHY THE PER-ROW RULE IS NOT THE SHARE (review of e490e90, P2). The first version of this
    guard computed ONE share over the whole corpus, so it was blind to exactly the failure it
    exists to catch: a tier can lose 100 % of its operators and the row still grades as long as
    that tier holds less than the bound of the written population. Measured against the module
    itself — `T-big` 20 resolved + `T-small` 4 fully unscored gives share 0.1667, `population_ok`
    True, row 24 **value 1.0 / PASS** with `T-small`'s four NANDs invisible — and on the committed
    corpus **5 of 7 tiers hold under 20 %** of the population, so any one of them could vanish
    unnoticed. Rows 8 and 13 are absolute for the same reason: one unexercised unit is what makes
    a population unmeasured, not a majority of units. The share stays as an additional bound for
    diffuse degradation (`REPORT.md` §9.3).
    """
    written = int(nand.get("written") or 0)
    unscored = int(nand.get("unscored") or 0)
    share = round(unscored / written, 4) if written else None
    invisible = list(nand.get("fully_unscored") or [])
    missing = list(nand.get("missing_rows") or [])
    # ⛔ the second way a declared row can grade nothing: its artifact EXISTS but is not `ok`
    # (refused, or crashed). Same verdict as `missing` — unmeasured, never a smaller population.
    unmeasured = list(nand.get("unmeasured_rows") or [])
    return {"unscored_share": share,
            "unscored_share_max": NAND_UNSCORED_SHARE_MAX,
            "fully_unscored": invisible,
            "missing_rows": missing,
            "unmeasured_rows": unmeasured,
            # ⛔ ABSOLUTELY, like `invisible`: a declared row with no artifact was graded by
            # nothing, so the population is unmeasured — not merely smaller (a526e1fa P2).
            "population_ok": (bool(written) and share is not None
                              and share <= NAND_UNSCORED_SHARE_MAX
                              and not invisible and not missing and not unmeasured)}


#: The label prefix a constraint-derived NAND carries (#14924). The operator's label is
#: the only graph-visible slot for "which constraint", and class (d) is defined as
#: recording it.
CONSTRAINT_LABEL_PREFIX = "constraint:"


@functools.lru_cache(maxsize=1)
def _known_constraint_ids() -> frozenset[str]:
    """Every id the arithmetic leg can actually produce: the implicit share rule plus
    whatever the installed packs declare. ⛔ The scorer CREDITS only these, so a forged
    ``constraint:<invented>`` label cannot earn class (d)."""
    import sys
    from pathlib import Path as _Path

    repo = _Path(__file__).resolve().parents[3]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    # ⛔ The IMPLICIT id is IMPORTED, never re-spelled: a second spelling is the exact
    # duplication `declared_constraints` deleted in review, and a rename here would stop
    # the audit crediting real constraint NANDs with no signal (fail-closed, but silent).
    from tortoise.constraint_incompatibility import SHARE_OF_ONE_WHOLE

    ids = {SHARE_OF_ONE_WHOLE}
    try:
        from tortoise.declared_constraints import declared_constraints

        declared = declared_constraints()
        if declared is None:
            # ⛔ `None` is "the catalog could not be READ", not "no constraints". A run in
            # that state credits no pack-declared id at all, so it says so instead of
            # reporting a clean under-credit.
            print("scoring: the pack catalog could not be read — only the implicit "
                  "constraint id is credited on this run", file=sys.stderr)
        for spec in declared or ():
            if spec.id:
                ids.add(spec.id)
    except Exception as exc:
        print(f"scoring: the pack catalog raised ({type(exc).__name__}: {exc}) — only "
              "the implicit constraint id is credited on this run", file=sys.stderr)
    return frozenset(ids)


def _constraint_label(rel: dict) -> str:
    """The constraint id a NAND's label names, if it names one the engine can produce."""
    label = str(rel.get("label") or "").strip()
    if not label.startswith(CONSTRAINT_LABEL_PREFIX):
        return ""
    cid = label[len(CONSTRAINT_LABEL_PREFIX):]
    return cid if cid in _known_constraint_ids() else ""


def _aggregate_nand(scores: list[dict], missing_rows: list[str] | None = None,
                    unmeasured_rows: list[str] | None = None) -> dict:
    """The corpus-wide NAND population: every operator every tier wrote, scored against
    each tier's declared adjudication. Row 24's denominator.

    `missing_rows` names the declared `(tier, profile)` rows that produced NO artifact. They
    are not zero-write rows: nothing graded them at all, so they make the population
    unmeasured rather than smaller (see `main`, review of a526e1fa P2).

    `unmeasured_rows` names the rows whose artifact exists but is NOT `ok` — refused, or
    crashed before it could write. Same rule, same verdict: graded by nothing, so the
    population is unmeasured (see `main`, review of e521762 P2). The two lists are DISJOINT:
    `missing_rows` is "no file", `unmeasured_rows` is "a file that graded nothing".
    """
    written = scored = correct = unscored = 0
    dispatch_total = 0
    dispatch_seen = dispatch_absent = 0
    by_class = {"a": 0, "b": 0, "c": 0, "d": 0}
    by_subtype: dict = {}
    unscored_by_tier: dict = {}
    fully_unscored: list = []
    read_back_shortfall = 0
    read_back_shortfall_rows: list = []
    for score in scores:
        measured = score.get("measured") or {}
        counted = measured.get("nand_dispatch_contradictions")
        if counted is None:
            dispatch_absent += 1
        else:
            dispatch_seen += 1
            dispatch_total += int(counted)
        for row in score.get("nand_operators") or []:
            written += 1
            if not row.get("scored"):
                unscored += 1
                continue
            scored += 1
            klass = row.get("class") or ""
            by_class[klass] = by_class.get(klass, 0) + 1
            if row.get("correct"):
                correct += 1
            elif row.get("subtype"):
                by_subtype[row["subtype"]] = by_subtype.get(row["subtype"], 0) + 1
        # ⛔ keyed by `(tier, profile)` and summed per tier — one score dict per profile, so a
        # tier-only key silently OVERWRITES the first profile with the second (review of e490e90,
        # P3): the field then reports 2 where the row's own total says 5.
        measured_written = len(score.get("nand_operators") or [])
        measured_unscored = sum(1 for r in score.get("nand_operators") or []
                                if not r.get("scored"))
        if measured_unscored:
            tier_key = str(score.get("tier"))
            unscored_by_tier[tier_key] = unscored_by_tier.get(tier_key, 0) + measured_unscored
        if measured_written and not (measured_written - measured_unscored):
            fully_unscored.append(f"{score.get('tier')}/{score.get('profile')}")
        # ⛔ THE COUNTER IS A SECOND WITNESS, and it is the only one that can see a READ-BACK
        # LOSS (review of 552f4e6, P2). Every rule above is defined over `nand_operators`, i.e.
        # over the `expanded` read-back, which `REPORT.md` §6 declares a LOWER BOUND (capped at 80
        # ids per artifact). So a (tier, profile) row whose artifact counter attests operators the
        # read-back does not list counts as "wrote nothing" and passes — the ABSENT IS NOT ZERO
        # failure this same function polices, pointing the other way. Measured in the committed
        # re-scores: run1 `T-cross-sentence/product-strategy` and run2 `T-cross-sentence/core` each
        # carry `nand_dispatch_contradictions == 1` with `nand_operators == []`. Nothing here
        # decides those rows are false — the audit attributes them to no-writes — but the shortfall
        # is REPORTED and named, so a denominator that shrank by a read-back loss is visible
        # instead of silent, and a reader can tell the two apart.
        if counted is not None:
            shortfall = max(0, int(counted) - measured_written)
            if shortfall:
                read_back_shortfall += shortfall
                read_back_shortfall_rows.append(f"{score.get('tier')}/{score.get('profile')}")
    # `None` means the counter does not exist at that head for at least one tier —
    # UNMEASURED, never a measured zero.
    dispatch = None if dispatch_absent else dispatch_total
    # ⛔ the unscored share travels WITH the total, per tier, and as the list of rows that lost
    # their whole population, so the reader can see WHICH tiers the denominator dropped rather
    # than only that it shrank.
    return {"written": written, "scored": scored, "correct": correct,
            "unscored": unscored,
            "unscored_by_tier": unscored_by_tier,
            "fully_unscored": sorted(fully_unscored),
            "read_back_shortfall": read_back_shortfall,
            "read_back_shortfall_rows": sorted(read_back_shortfall_rows),
            "missing_rows": sorted(missing_rows or []),
            "unmeasured_rows": sorted(unmeasured_rows or []),
            "dispatch_contradictions": dispatch,
            "dispatch_contradictions_unmeasured_tiers": dispatch_absent,
            "by_class": by_class, "spurious_by_subtype": by_subtype,
            "precision": round(correct / scored, 4) if scored else None}


def _aggregate_edges(scores: list[dict]) -> dict:
    written = planted = unplanted = found = 0
    by_pred: dict = {}
    for score in scores:
        rows = score.get("relation_edges") or {}
        written += rows.get("written") or 0
        planted += rows.get("planted") or 0
        unplanted += rows.get("unplanted") or 0
        found += sum(1 for r in score.get("relations") or [] if r.get("found"))
        for key, count in (rows.get("by_predicate") or {}).items():
            by_pred[key] = by_pred.get(key, 0) + count
    precision = round(planted / written, 4) if written else None
    # PREREGISTRATION §3's own ratio: declared relations an edge was FOUND for /
    # the written edges whose endpoints resolve to a declared entity (`written` is
    # already exactly that population — `edge_rows` with both endpoints in the index).
    precision_preregistered = round(found / written, 4) if written else None
    return {"written": written, "planted": planted, "unplanted": unplanted,
            "found": found, "precision": precision,
            "precision_preregistered": precision_preregistered,
            "by_predicate": by_pred}


def _render(report: dict) -> str:
    lines = ["# #14911 — scores", ""]
    header = f"{'tier':<32}{'profile':<18}{'metric':<28}{'value':>8}  {'bar':>8}  verdict"
    lines += [header, "-" * len(header)]
    for row in report["thresholds"]:
        value = "—" if row["value"] is None else f"{row['value']:.3f}"
        lines.append(f"{row['tier']:<32}{row['profile']:<18}{row['metric']:<28}"
                     f"{value:>8}  {row['op'] + str(row['bar']):>8}  {row['verdict']}")
    agg = report["aggregate_edges"]
    prf = report.get("relation_prf") or {}
    for family in ("hasPart", "opposes", "supports"):
        row = prf.get(family) or {}
        lines.append(f"{family}: declared={row.get('declared')} found={row.get('found')} "
                     f"precision={row.get('precision')} recall={row.get('recall')} "
                     f"f1={row.get('f1')}")
    lines.append(f"unmapped labels: {(prf.get('unmapped') or {}).get('by_predicate')}")
    nand = report.get("nand") or {}
    lines.append(f"NAND operators: written={nand.get('written')} "
                 f"scored={nand.get('scored')} unscored={nand.get('unscored')} "
                 f"fully_unscored={nand.get('fully_unscored')} "
                 f"unscored_by_tier={nand.get('unscored_by_tier')} "
                 f"correct={nand.get('correct')} by_class={nand.get('by_class')} "
                 f"precision={nand.get('precision')} "
                 f"dispatch_contradictions={nand.get('dispatch_contradictions')}")
    lines += ["", f"edges: written={agg['written']} planted={agg['planted']} "
                  f"unplanted={agg['unplanted']} precision={agg['precision']}",
              f"by predicate: {agg['by_predicate']}",
              f"usage: {report['usage']}",
              f"JEV: {report['jev'].get('status')} — {report['jev'].get('reason')}"]
    det = report["deterministic_decisions"]
    for key, value in det.items():
        lines.append(f"deterministic {key}: n={value['n']} agreement={value['agreement']} "
                     f"(NOT a JEV number)")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
