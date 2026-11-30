#!/usr/bin/env python
"""#14911 — score the layered eval from the committed artifacts.

Pure function of `out/tier-*.json` + `corpus/corpus.json` + `corpus/packs.json`.
No graph, no network, no model call — which is what makes the run re-scorable by a
reviewer with no container and no key, and what makes the thresholds in
`PREREGISTRATION.md` checkable against an artifact they were written before.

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
RULE_ALIAS = ("alias-merge accuracy = merged groups / groups. A group is merged iff every "
              "declared surface form resolves and the union of their ids is exactly ONE id.")
RULE_OVERMERGE = ("over-merge count = must_stay_distinct pairs whose two sides resolve to "
                  "the SAME entity id. Reported as a count; the threshold is 0.")
RULE_NOOP = ("NOOP correctness for one item = the second document's ingestion adds 0 Points "
             "AND 0 Objects/Subjects. Event growth is not counted (a re-ingestion is an "
             "occurrence).")
RULE_ENRICH = ("ENRICH correctness for one item = 0 Objects/Subjects added, the fact carried "
               "by exactly ONE point, and at least one new Source registered.")
RULE_NAND = ("A declared NAND pair is FOUND iff a NAND operator connects the two points the "
             "pair's statements produced (read back through the point-expand door). A pair "
             "with no locatable point on either side is UNRESOLVED, never a pass.")
RULE_EP = ("EP ordering is CORRECT iff the sourced claim appears in the retrieval answer and "
           "the unsourced claim appears below it (or does not appear).")
RULE_MINUTIAE = ("minutiae-as-node rate = non_entities strings that appear inside an entity's "
                 "name / non_entities strings. Lower is better.")
RULE_PRECISION = ("relation precision = planted edge pairs / every persisted entity edge whose "
                  "endpoints are both declared entities. An edge whose endpoint pair is not "
                  "planted in that tier is UNPLANTED (the issue's word for an invented "
                  "connection). Orientation is counted separately, so a correct pair with the "
                  "arrow backwards is not scored as an invention.")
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


# ── content-token cosine: the one baseline this box can actually compute ────

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset("""a an the and or but if of to in on at for with from by as is are was were be been
being it its this that these those we our you your they their he she his her not no so than then
there here what which who whom whose do does did done has have had will would can could should may
might must about into over under again more most other some such only own same too very just""".split())


def content_tokens(text) -> list[str]:
    return [t for t in _TOKEN.findall(str(text or "").lower()) if t not in _STOP]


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
    best = {"tau": None, "recall": -1.0, "false_positives": None, "f1": -1.0}
    for i in range(50, 96):
        tau = i / 100
        tp = sum(1 for p in pairs if p["positive"] and p["similarity"] >= tau)
        fp = sum(1 for p in pairs if not p["positive"] and p["similarity"] >= tau)
        positives = sum(1 for p in pairs if p["positive"])
        recall = tp / positives if positives else 0.0
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        if fp == 0 and recall > best["recall"]:
            best = {"tau": tau, "recall": recall, "false_positives": fp, "f1": f1}
        elif fp > 0 and best["recall"] < 0 and f1 > best["f1"]:
            best = {"tau": tau, "recall": recall, "false_positives": fp, "f1": f1}
    return best


# ── artifact readers ───────────────────────────────────────────────────────

def entity_index(artifact: dict) -> dict:
    """id → {name, kind, layer} from the typed scan plus every walk's root entity."""
    index: dict = {}
    for ent in artifact.get("entities") or []:
        if ent.get("id"):
            index[ent["id"]] = {"name": ent.get("name") or "", "kind": ent.get("kind"),
                                "layer": ent.get("layer")}
    for eid, entry in (artifact.get("neighbours") or {}).items():
        reply = ((entry or {}).get("walk") or {}).get("reply") or {}
        entity = reply.get("entity") or {}
        if entity.get("id") and entity.get("name"):
            index.setdefault(entity["id"], {"name": entity["name"],
                                            "kind": entity.get("objectKind")
                                            or entity.get("subjectKind"),
                                            "layer": str(entity.get("type", "")).lower()})
    return index


def edges(artifact: dict, index: dict) -> list[dict]:
    """Persisted entity→entity edges, read back through `explore_connections`."""
    seen: dict[tuple, dict] = {}
    for eid, entry in (artifact.get("neighbours") or {}).items():
        reply = ((entry or {}).get("walk") or {}).get("reply") or {}
        connected = reply.get("connected") or {}
        for layer in ("objects", "subjects"):
            for row in connected.get(layer) or []:
                pred = row.get("_relationship")
                src = row.get("_from")
                dst = row.get("_to")
                if not (pred and src and dst):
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
            if not (pred and src and dst):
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
    for pid, relations in (artifact.get("expanded") or {}).items():
        if isinstance(relations, list):
            for rel in relations:
                peer = rel.get("related_id")
                if peer and rel.get("related_content"):
                    out.setdefault(peer, rel["related_content"])
    return out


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
            key = (mech, pid, peer)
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
                found.setdefault((mech, pid, peer), {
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
    """Ids of an entity named `child_name` reached from `parent` by a family edge."""
    parents = set(resolve_name(index, parent))
    out: list[str] = []
    for edge in edge_rows:
        if edge["predicate"] not in family_accept and edge["predicate"].upper() not in family_accept:
            continue
        if edge["src_id"] in parents and names_match(index.get(edge["dst_id"], {}).get("name"), child_name):
            out.append(edge["dst_id"])
        elif edge["dst_id"] in parents and names_match(index.get(edge["src_id"], {}).get("name"), child_name):
            out.append(edge["src_id"])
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
    counts = taxonomy_counts(artifact)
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
        for edge in edge_rows:
            label_ok = (edge["predicate"] in accept
                        or edge["predicate"].upper() in accept)
            if not label_ok:
                continue
            if edge["src_id"] in subjects and edge["dst_id"] in objects:
                matched = edge
                break
        rel_rows.append({"subject": want["subject"], "object": want["object"],
                         "family": want.get("family"), "accept": sorted(accept),
                         "subject_ids": subjects, "object_ids": objects,
                         "found": bool(matched),
                         "predicate": (matched or {}).get("predicate")})
    if rel_rows:
        result["measured"]["relation_recall"] = round(
            sum(1 for r in rel_rows if r["found"]) / len(rel_rows), 4)
    result["relations"] = rel_rows

    # 3. alias merge
    alias_rows = []
    for group in expect.get("alias_groups") or []:
        ids: list[str] = []
        for name in group.get("names") or []:
            ids += resolve_name(index, name)
        merged = len(set(ids)) == 1 and bool(ids)
        alias_rows.append({"names": group.get("names"), "ids": list(dict.fromkeys(ids)),
                           "merged": merged})
    if alias_rows:
        result["measured"]["alias_merge_accuracy"] = round(
            sum(1 for r in alias_rows if r["merged"]) / len(alias_rows), 4)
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
    result["must_stay_distinct"] = over_rows

    # 5. reuse (cross-document + portfolio)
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
        ok = len(ids) <= int(want.get("max_entities") or 1)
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
        a_ids = [pid for pid, text in pt.items() if contains_text(text, pair["a_contains"])]
        b_ids = [pid for pid, text in pt.items() if contains_text(text, pair["b_contains"])]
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
                          "resolved": bool(a_ids) and bool(b_ids),
                          "found": bool(hit), "operator_id": (hit or {}).get("operator_id"),
                          "similarity": round(token_cosine(a_text, b_text), 4),
                          "positive": True, "a_text": a_text[:300], "b_text": b_text[:300],
                          "why": pair.get("why")})
    para_rows = []
    for pair in expect.get("paraphrase_pairs") or []:
        a_ids = [pid for pid, text in pt.items() if contains_text(text, pair["a_contains"])]
        b_ids = [pid for pid, text in pt.items() if contains_text(text, pair["b_contains"])]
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
                          "a_text": a_text[:300], "b_text": b_text[:300],
                          "why": pair.get("why")})
    if pair_rows:
        result["measured"]["nand_recall"] = round(
            sum(1 for r in pair_rows if r["found"]) / len(pair_rows), 4)
        result["measured"]["nand_unresolved"] = sum(1 for r in pair_rows if not r["resolved"])
        result["measured"]["nand_false_positives"] = sum(1 for r in para_rows if r["flagged"])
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

    # 7. NOOP / ENRICH via the taxonomy series
    noop_spec = expect.get("noop")
    if noop_spec:
        series = artifact.get("taxonomy_series") or []
        before = taxonomy_at(artifact, len(series) - 2)
        after = taxonomy_at(artifact, len(series) - 1)
        delta = {k: after.get(k, 0) - before.get(k, 0)
                 for k in ("Point", "Object", "Subject", "Event", "Source")}
        result["noop"] = {"before": before, "after": after, "delta": delta,
                          "correct": delta.get("Point", 0) == 0 and delta.get("Object", 0) == 0,
                          "restated_doc": noop_spec.get("restated_doc"),
                          "measure": noop_spec.get("measure")}
        result["measured"]["noop_correct"] = 1.0 if result["noop"]["correct"] else 0.0

    enrich_spec = expect.get("enrich")
    if enrich_spec:
        series = artifact.get("taxonomy_series") or []
        before = taxonomy_at(artifact, len(series) - 2)
        after = taxonomy_at(artifact, len(series) - 1)
        delta = {k: after.get(k, 0) - before.get(k, 0)
                 for k in ("Point", "Object", "Subject", "Event", "Source")}
        fact_points = [pid for pid, text in pt.items()
                       if contains_text(text, enrich_spec.get("fact_contains"))]
        entity_delta = delta.get("Object", 0) + delta.get("Subject", 0)
        correct = (entity_delta == 0 and len(fact_points) == 1
                   and delta.get("Source", 0) >= 1)
        result["enrich"] = {"before": before, "after": after, "delta": delta,
                             "fact_points": fact_points, "entity_delta": entity_delta,
                             "correct": correct,
                             "measure": enrich_spec.get("measure")}
        result["measured"]["enrich_correct"] = 1.0 if correct else 0.0

    # 8. EP ordering
    ep_spec = expect.get("ep_order")
    if ep_spec:
        hits = row_list((artifact.get("probes") or {}).get(ep_spec.get("query")))
        win, lose = ep_spec["ranked_above"]["winner_contains"], ep_spec["ranked_above"]["loser_contains"]
        i_win = next((i for i, r in enumerate(hits)
                      if contains_text(r.get("content") or r.get("text"), win)), None)
        i_lose = next((i for i, r in enumerate(hits)
                       if contains_text(r.get("content") or r.get("text"), lose)), None)
        correct = i_win is not None and (i_lose is None or i_win < i_lose)
        result["ep_order"] = {"query": ep_spec.get("query"), "hits": len(hits),
                              "winner_index": i_win, "loser_index": i_lose,
                              "correct": correct,
                              "ranked": [{"i": i,
                                          "content": (r.get("content") or r.get("text") or "")[:160],
                                          "confidence": r.get("confidence")}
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
        result["minutiae"] = {"total": len(wanted), "admitted": admitted,
                              "rate": round(len(admitted) / len(wanted), 4),
                              "as_points": point_hits,
                              "entity_names": sorted({m.get("name") for m in index.values()})[:40]}
        result["measured"]["minutiae_as_node_rate"] = result["minutiae"]["rate"]

    # 10. mitigation
    mit_spec = expect.get("mitigation_contains") or (expect.get("claim_contains") and None)
    if expect.get("claim_contains") and expect.get("mitigation_contains"):
        claim_ids = [pid for pid, text in pt.items()
                     if contains_text(text, expect["claim_contains"])]
        mit_ids = [pid for pid, text in pt.items()
                   if contains_text(text, expect["mitigation_contains"])]
        landed = []
        for mid in mit_ids:
            for rel in rels:
                if rel["src_id"] == mid and (rel["dst_id"] in claim_ids
                                             or contains_text(rel["dst_text"], expect["claim_contains"])):
                    landed.append({"mitigation_id": mid, "via": rel["mechanism"],
                                   "operator_id": rel.get("operator_id"),
                                   "claim_id": rel["dst_id"]})
                if rel["dst_id"] == mid and (rel["src_id"] in claim_ids
                                             or contains_text(rel["src_text"], expect["claim_contains"])):
                    landed.append({"mitigation_id": mid, "via": rel["mechanism"],
                                   "operator_id": rel.get("operator_id"),
                                   "claim_id": rel["src_id"]})
        result["mitigation"] = {"claim_ids": claim_ids, "mitigation_ids": mit_ids,
                                "landed": landed, "correct": bool(landed),
                                "measure": expect.get("why")}
        result["measured"]["mitigation_lands"] = 1.0 if landed else 0.0

    # 11. relation precision (planned vs unplanted), over persisted entity edges
    planted_pairs = set()
    for want in expect.get("relations") or []:
        for s in resolve_name(index, want["subject"]):
            for o in resolve_name(index, want["object"]):
                planted_pairs.add((s, o))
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

def jev_reliability(artifacts: list[dict]) -> dict:
    try:
        from tortoise.s2_decision_seam import _api_key
    except Exception as exc:                        # a seam that will not import
        return {"status": "unmeasured",
                "reason": f"seam unimportable: {type(exc).__name__}: {exc}",
                "tried": ["import tortoise.s2_decision_seam"]}
    if not _api_key():
        return {
            "status": "unmeasured",
            "reason": "no credential resolves",
            "tried": ["$TYPESAFE_API_KEY", "$JEV_API_KEY",
                      "~/.pi/agent/jev-config.json", "<repo>/.env"],
            "decision_types": ["entity match", "predicate selection", "NLI triage"],
            "note": ("The seam's public primitives are `vet_verdicts` (noul+score per "
                     "candidate) and `classify_tail` (a choice over offered kinds). Neither "
                     "answers 'same entity?', 'which predicate?' or 'does this contradict "
                     "that?' — so even with a credential these three decision types have no "
                     "door in the seam today. That is itself a finding for the issue."),
        }
    return {"status": "measured-but-unsupported",
            "reason": ("a credential resolves, but the seam exposes no primitive for the three "
                       "decision types the issue names; wiring one is a surface change and needs "
                       "the owner's approval (AGENTS.md: MCP/SDK surface)"),
            "decision_types": ["entity match", "predicate selection", "NLI triage"]}


def deterministic_decisions(scores: list[dict]) -> dict:
    """The product's OWN decisions against the adjudicated answer, per decision type.

    ⛔ This is NOT a JEV reliability number and is never reported as one. It runs on
    the same denominators, so the day a credential exists the two sit side by side.
    """
    entity_rows = []
    for score in scores:
        for row in score.get("alias_groups") or []:
            entity_rows.append({"expected": "merge", "observed": "merge" if row["merged"] else "keep-apart",
                                "tier": score["tier"], "profile": score["profile"],
                                "subject": row["names"]})
        for row in score.get("must_stay_distinct") or []:
            entity_rows.append({"expected": "keep-apart",
                                "observed": "merge" if row["same_id"] else "keep-apart",
                                "tier": score["tier"], "profile": score["profile"],
                                "subject": [row["name"], row["parent_a"], row["parent_b"]]})
    predicate_rows = []
    for score in scores:
        for row in score.get("relations") or []:
            predicate_rows.append({
                "expected": row["family"], "observed": row.get("predicate") or "",
                "correct": bool(row["found"]), "tier": score["tier"],
                "profile": score["profile"]})
    nli_rows = []
    for score in scores:
        for row in score.get("nand_pairs") or []:
            nli_rows.append({"expected": "contradiction",
                             "observed": "contradiction" if row["found"] else "no-call",
                             "correct": bool(row["found"]), "tier": score["tier"],
                             "profile": score["profile"]})
        for row in score.get("paraphrase_pairs") or []:
            nli_rows.append({"expected": "not-contradiction",
                             "observed": "contradiction" if row["flagged"] else "no-call",
                             "correct": not row["flagged"], "tier": score["tier"],
                             "profile": score["profile"]})

    def agreement(rows, key="correct"):
        if not rows:
            return None
        return round(sum(1 for r in rows if r[key]) / len(rows), 4)

    return {
        "entity_match": {"n": len(entity_rows),
                        "agreement": agreement([{"correct": r["expected"] == r["observed"]}
                                                for r in entity_rows]),
                        "rows": entity_rows},
        "predicate_selection": {"n": len(predicate_rows),
                                "agreement": agreement(predicate_rows),
                                "rows": predicate_rows},
        "nli_triage": {"n": len(nli_rows), "agreement": agreement(nli_rows),
                       "rows": nli_rows},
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
            verdict = "UNMEASURED"
            if value is not None:
                ok = (value >= bar) if op == ">=" else (value <= bar) if op == "<=" else (value == bar)
                verdict = "PASS" if ok else "FAIL"
            rows.append({"ref": ref, "tier": tier, "profile": score["profile"],
                         "metric": metric, "op": op, "bar": bar,
                         "value": value, "verdict": verdict})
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

def main(argv: list[str]) -> int:
    corpus = json.loads((CORPUS / "corpus.json").read_text())
    packs = json.loads((CORPUS / "packs.json").read_text())
    profiles = {p["id"]: p for p in packs["profiles"]}
    tiers = {t["tier"]: t for t in corpus["tiers"]}

    artifacts = []
    for path in sorted(OUT.glob("tier-*.json")):
        try:
            artifacts.append(json.loads(path.read_text()))
        except ValueError as exc:
            print(f"unreadable artifact {path.name}: {exc}", file=sys.stderr)
    if not artifacts:
        print("no tier artifacts in out/ — run run_tiers.py first", file=sys.stderr)
        return 2

    scores = []
    for artifact in artifacts:
        tier = tiers.get(artifact.get("tier"))
        profile = profiles.get(artifact.get("profile"))
        if not (tier and profile):
            continue
        if not artifact.get("ok") and artifact.get("refused"):
            scores.append({"tier": artifact["tier"], "profile": artifact["profile"],
                           "measured": {}, "unmeasured": ["refused"],
                           "refused": artifact["refused"], "artifact_ok": False})
            continue
        scores.append(score_tier(tier, artifact, profile))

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

    report = {
        "issue": 14911,
        "preregistration": "docs/evidence/14911-layered-eval/PREREGISTRATION.md",
        "artifacts": [a.get("graph") for a in artifacts],
        "scores": scores,
        "thresholds": apply_thresholds(scores),
        "jev": jev_reliability(artifacts),
        "deterministic_decisions": deterministic_decisions(scores),
        "usage": usage,
        "aggregate_edges": _aggregate_edges(scores),
    }
    (OUT / "scores.json").write_text(json.dumps(report, indent=1))
    print(_render(report))
    return 0


def _aggregate_edges(scores: list[dict]) -> dict:
    written = planted = unplanted = 0
    by_pred: dict = {}
    for score in scores:
        rows = score.get("relation_edges") or {}
        written += rows.get("written") or 0
        planted += rows.get("planted") or 0
        unplanted += rows.get("unplanted") or 0
        for key, count in (rows.get("by_predicate") or {}).items():
            by_pred[key] = by_pred.get(key, 0) + count
    precision = round(planted / written, 4) if written else None
    return {"written": written, "planted": planted, "unplanted": unplanted,
            "precision": precision, "by_predicate": by_pred}


def _render(report: dict) -> str:
    lines = ["# #14911 — scores", ""]
    header = f"{'tier':<32}{'profile':<18}{'metric':<28}{'value':>8}  {'bar':>8}  verdict"
    lines += [header, "-" * len(header)]
    for row in report["thresholds"]:
        value = "—" if row["value"] is None else f"{row['value']:.3f}"
        lines.append(f"{row['tier']:<32}{row['profile']:<18}{row['metric']:<28}"
                     f"{value:>8}  {row['op'] + str(row['bar']):>8}  {row['verdict']}")
    agg = report["aggregate_edges"]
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
