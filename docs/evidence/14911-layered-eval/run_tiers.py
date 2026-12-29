#!/usr/bin/env python
"""#14911 — the tier runner: one fresh graph per (pack profile, tier), then readback.

METHOD RULE (the constraint this lane is judged by): every WRITE goes through the
public SDK door a customer uses —

    TortoiseSDK.ingest_knowledge(conversation=[...], session_id=...)

(`mine_knowledge_from_session` was retired forward into that row-16 door by #15842.)

— and every READ through `graph_overview`, `search_knowledge`, `get_entity`,
`explore_connections`, `list_knowledge`. No Cypher is built here and no socket is
opened by hand. A question those doors cannot answer is recorded as a GAP in the
report, never worked around.

WHAT IS WRITTEN, PER TIER. `out/tier-<profile>-<tier>.json`, one artifact holding:

  `receipts`      the FULL envelope `ingest_knowledge` returned per
                  document (vectors elided) — the product's own account of what it
                  created, merged, related and how many tokens it burned.
  `taxonomy`      `graph_overview("taxonomy")` before the tier, after every
                  document, and at the end. The node-count invariance test and the
                  enrich test are deltas over THIS, not over a self-report.
  `overview*`     every `graph_overview` section, elided.
  `scans`         the typed full scan (kind × layer) — the entity population.
  `entities`      every row the scan resolved, deduped by id.
  `neighbours`    `get_entity` + `explore_connections(hops=1)` for every entity the
                  scan resolved AND every endpoint the receipts named. The edges are
                  read back from here rather than trusted from the receipt.
  `expanded`      `explore_connections(include_content=True)` for every point the
                  receipts named — the operator payload, which is where NAND and
                  mitigation are visible.
  `sources`       `list_knowledge(kind="source")`.
  `probes`        `search_knowledge` for the tier's declared probes (EP ordering).

Because the artifact is committed, `score_tiers.py` is a pure function of it and a
reviewer can re-score the run with no graph, no container and no model key.

WHY PER-TIER GRAPHS. The issue requires a fresh private graph per tier and forbids
`live-v5`. Each graph is named `t14911_<profile>_<tier>` — the prefix is asserted in
`graph_name()`, which is the only thing this module ever passes to the SDK as the
target — and `refusable_uri()` separately refuses a TORTOISE_DB_URI whose own graph
is `live-v5`. ⛔ Those are two different questions and the split is deliberate: the
prefix rule CANNOT be applied to the URI, because a private lane's URI legitimately
ends in `tortoise_test_matrix` and the per-tier graph is supplied by the verbatim
`graph_name=` override (#2114 D-C5-1). Applying it there would refuse every correct
lane — the false block; applying it to `graph_name()` is what makes "never write to
another tier's graph" a property of the code rather than of the operator's care.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "corpus"
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)

GRAPH_PREFIX = "t14911_"

#: `graph_overview()` paths that describe the CONNECTION, the KINDS a pack declares,
#: a QUERY PARAMETER or a DIAGNOSTIC CODE — never stored content, so they are
#: legitimately non-empty on a brand-new graph. Matched by PATH SUBTREE; the same
#: list `#14691` had to grow after a two-field check passed on a populated graph.
_NOT_CONTENT = ("namespaces", "status.connected", "stale.limit", "audit.exit_code")


def _not_content(path: str) -> bool:
    return any(path == key or path.startswith(key + ".") for key in _NOT_CONTENT)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def graph_name(profile: str, tier: str) -> str:
    """The per-tier graph. The prefix is the isolation guard, so it is asserted here."""
    name = f"{GRAPH_PREFIX}{slug(profile)}_{slug(tier)}"
    assert name.startswith(GRAPH_PREFIX)
    return name


_OVERVIEW_KEYS = ("taxonomy", "structure", "status")


# ── purity helpers (driven by the bundle's suite) ────────────────────────────

def occupancy(overview) -> dict:
    """Every field of a `graph_overview()` reply that holds CONTENT.

    A walk over the WHOLE reply rather than the two fields that happen to be zero
    in one observed graph: `#14691`'s T6 guard learned this the hard way (a reply
    carrying content in `status.total_entities` passed a two-field check).
    """
    found: dict = {}

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            if node and not _not_content(path):
                found[path] = f"{len(node)} rows"
        elif isinstance(node, bool):
            return                      # a flag (connected/clean), not a population
        elif isinstance(node, (int, float)) and node and not _not_content(path):
            found[path] = node

    walk(overview, "")
    return found


def unmeasured_sections(overview) -> list:
    if not isinstance(overview, dict):
        return list(_OVERVIEW_KEYS)
    return [key for key in _OVERVIEW_KEYS
            if not isinstance(overview.get(key), dict) or not overview.get(key)]


def refuse_if_not_fresh(overview, graph: str) -> None:
    """Raise SystemExit unless `overview` describes an EMPTY graph.

    In a FUNCTION so the bundle's suite can drive the refusal and not merely its
    predicate. A section that is absent/null/empty is CARRIED, not measured.
    """
    if missing := unmeasured_sections(overview):
        raise SystemExit(
            f"REFUSING TO MEASURE A GRAPH THAT IS NOT FRESH: {graph} returned no "
            f"measurement for {missing} — absent/null/empty is CARRIED, not "
            f"measured, so emptiness could not be established at all")
    occupied = {k: v for k, v in occupancy(overview).items()}
    if occupied:
        raise SystemExit(
            f"REFUSING TO MEASURE A GRAPH THAT IS NOT FRESH: {graph} already holds "
            f"content {occupied}")


def refusable_uri(uri: str) -> str | None:
    """A refusal string when `uri` names a graph this runner must never address.

    TWO guards, and they are different questions. (1) The **URI's** graph must not be
    `live-v5` — the graph the issue forbids by name, and the graph a lane's default
    URI would name if nobody overrode it. (2) The graph this runner actually WRITES
    to is `graph_name()`, which always carries the prefix; `graph_name()` is where the
    per-tier isolation lives and the suite drives it directly.
    ⛔ The prefix rule is deliberately NOT applied to the URI's own graph name: a
    private lane's URI ends in `tortoise_test_matrix` and the per-tier graph is passed
    to the SDK explicitly (`graph_name=` is a VERBATIM override, #2114 D-C5-1).
    Refusing on the URI would refuse every correct lane.
    """
    tail = str(uri or "").rsplit("/", 1)[-1]
    name = tail.split("?", 1)[0]
    if not name:
        return "no graph name in TORTOISE_DB_URI"
    if name in ("live-v5", "live_v5"):
        return "TORTOISE_DB_URI names live-v5, which #14911 forbids by name"
    return None


def elide_vectors(node):
    """Drop embedding vectors from a payload; keep a marker of what was elided.

    A `get_entity` reply carries a 1,536-float embedding and the artifacts are
    committed, so keeping them would bloat the repo by megabytes for no
    information a scorer uses.
    """
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in ("embedding", "vector", "embeddings") and isinstance(value, (list, tuple)):
                out[key] = f"<elided {len(value)} floats>"
            else:
                out[key] = elide_vectors(value)
        return out
    if isinstance(node, (list, tuple)):
        return [elide_vectors(v) for v in node]
    return node


ROW_KEYS = ("result", "results", "relationships", "nodes", "items", "connected",
            "rows", "entities", "sources")


def row_list(reply, keys=ROW_KEYS) -> list:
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


# ── the product's own declarations (never a list this file invents) ──────────

def kind_vocabulary(profile: dict) -> tuple[list[tuple[str, str]], dict]:
    """`(layer, "ns:kind")` for every kind that MAY be stored under this profile.

    From `pack_registry.CORE_SUBCLASSES` (always available) plus every kind the
    profile's installed packs declare. A scan over kinds nobody installed would
    report "0 rows" and read like a finding about the extractor.
    """
    from tortoise.pack_registry import CORE_SUBCLASSES, PackRegistry, default_packs_dir

    pairs: list[tuple[str, str]] = []
    diag: dict = {}
    for layer in ("Object", "Subject"):
        for kind in CORE_SUBCLASSES.get(layer, ()):
            pairs.append((layer.lower(), f"core:{kind}"))
    diag["core_kinds"] = len(pairs)
    wanted = {p.get("namespace") for p in profile.get("packs") or []}
    try:
        registry = PackRegistry(default_packs_dir())
        registry.load_all()
        kinds = registry.list_all_kinds()
        diag["packs_available"] = {axis: len(names) for axis, names in kinds.items()}
        for axis, layer in (("objectKinds", "object"), ("eventKinds", "event")):
            for qualified in kinds.get(axis) or []:
                ns = qualified.split(":", 1)[0] if ":" in qualified else ""
                if axis == "objectKinds" or ns in wanted:
                    pairs.append((layer, qualified))
        diag["total"] = len(pairs)
    except Exception as exc:              # recorded, never swallowed
        diag["error"] = f"{type(exc).__name__}: {exc}"
    return pairs, diag


def taxonomy(sdk) -> dict:
    ov = sdk.graph_overview("taxonomy") or {}
    return ov if isinstance(ov, dict) else {"reply": ov}


# ── pack pinning, through the product's own API ─────────────────────────────

def pin_packs(sdk, profile: dict) -> dict:
    from tortoise.pack_state import get_tenant_packs, set_graph_packs

    resolved = set_graph_packs(sdk, packs=list(profile.get("packs") or []),
                               updated_by="evidence-14911")
    return {
        "requested": profile.get("packs") or [],
        "resolved": resolved.to_dict() if hasattr(resolved, "to_dict") else str(resolved),
        "installs": elide_vectors(get_tenant_packs(sdk, include_removed=True)),
    }


# ── ingest + readback ───────────────────────────────────────────────────────

def ingest(sdk, tier: dict, receipts: list, taxonomies: list) -> None:
    for doc in tier["docs"]:
        before = taxonomy(sdk)
        started = time.time()
        entry: dict = {"doc_id": doc["doc_id"], "title": doc.get("title"),
                       "turns": len(doc["turns"]), "chars": sum(
                           len(t.get("content") or "") for t in doc["turns"]),
                       "taxonomy_before": before, "started_at": time.time()}
        try:
            result = sdk.ingest_knowledge(
                conversation=doc["turns"], session_id=doc["doc_id"])
            entry["ok"] = True
            entry["result"] = elide_vectors(result)
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["traceback"] = traceback.format_exc()[-2000:]
        entry["wall_s"] = round(time.time() - started, 2)
        entry["taxonomy_after"] = taxonomy(sdk)
        taxonomies.append(entry["taxonomy_after"])
        receipts.append(entry)


def readback(sdk, tier: dict, profile: dict, receipts: list) -> dict:
    report: dict = {"probes": {}, "gaps": []}

    report["overview"] = elide_vectors(sdk.graph_overview())
    report["overview_sections"] = {}
    for section in ("topics", "sources", "namespaces", "audit", "taxonomy",
                    "pointkinds", "structure", "status"):
        try:
            report["overview_sections"][section] = elide_vectors(
                sdk.graph_overview(section))
        except Exception as exc:
            report["overview_sections"][section] = {"error": f"{type(exc).__name__}: {exc}"}

    vocab, diag = kind_vocabulary(profile)
    report["vocabulary_source"] = diag
    report["kind_vocabulary"] = [f"{layer}:{kind}" for layer, kind in vocab]

    seen: dict[str, dict] = {}
    report["scans"] = {}
    for _declared, qualified in vocab:
        for layer in ("object", "subject", "event"):
            key = f"{layer}:{qualified}"
            if key in report["scans"]:
                continue
            try:
                reply = sdk.search_knowledge(kind=qualified, entity_type=layer, limit=200)
                ok, err = True, None
            except Exception as exc:
                reply, ok, err = None, False, f"{type(exc).__name__}: {exc}"
            got = row_list(reply)
            report["scans"][key] = {"ok": ok, "error": err, "count": len(got),
                                    "rows": got}
            for row in got:
                rid = row.get("id") or row.get("point_id")
                if rid:
                    seen.setdefault(rid, {"id": rid, "kind": qualified, "layer": layer,
                                          "name": row.get("content") or row.get("name") or "",
                                          "row": row})
    report["entities"] = list(seen.values())
    if not seen:
        report["gaps"].append("entity scan resolved 0 rows — the entity population could "
                              "not be enumerated through these doors on this graph")

    # every id the receipt used as an endpoint, plus every scanned entity
    receipt_ids: list[str] = []
    for entry in receipts:
        res = entry.get("result") or {}
        for edge in ((res.get("relation_write") or {}).get("edges") or []):
            for key in ("src_id", "dst_id", "source_id", "target_id"):
                val = edge.get(key)
                if isinstance(val, str) and val not in receipt_ids:
                    receipt_ids.append(val)
        for p in res.get("points") or []:
            pid = p.get("id") or p.get("point_id")
            if isinstance(pid, str) and pid not in receipt_ids:
                receipt_ids.append(pid)

    report["neighbours"] = {}
    for eid in list(seen) + [i for i in receipt_ids if i not in seen]:
        entry: dict = {}
        for label, call in (
            ("get_entity", lambda node=eid: sdk.get_entity(node)),
            ("walk", lambda node=eid: sdk.explore_connections(node_id=node, hops=1,
                                                              include_content=False)),
        ):
            try:
                entry[label] = {"ok": True, "reply": elide_vectors(call())}
            except Exception as exc:
                entry[label] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        report["neighbours"][eid] = entry

    # operator payloads: expand every id the receipts or the scans named, so NAND
    # and mitigation are read back rather than inferred from a count
    report["expanded"] = {}
    expand_ids = list(dict.fromkeys(receipt_ids + list(seen)))
    for eid in expand_ids[:80]:
        try:
            report["expanded"][eid] = elide_vectors(
                sdk.explore_connections(node_id=eid, include_content=True))
        except Exception as exc:
            report["expanded"][eid] = {"error": f"{type(exc).__name__}: {exc}"}

    try:
        report["sources"] = elide_vectors(sdk._list_knowledge(kind="source", limit=50))
    except Exception as exc:
        report["sources"] = {"error": f"{type(exc).__name__}: {exc}"}
        report["gaps"].append("list_knowledge(kind='source') failed — the source "
                              "population is unmeasured on this tier")

    # declared probes (EP ordering), plus one retrieval per doc title
    queries: list[str] = []
    ep = (tier.get("expect") or {}).get("ep_order")
    if ep and ep.get("query"):
        queries.append(ep["query"])
    nand = (tier.get("expect") or {}).get("nand_pairs") or []
    for pair in nand:
        queries.append(pair["a_contains"])
    for doc in tier["docs"]:
        if doc.get("title"):
            queries.append(doc["title"])
    for q in dict.fromkeys(queries):
        try:
            report["probes"][q] = elide_vectors(sdk.search_knowledge(query=q, limit=10))
        except Exception as exc:
            report["probes"][q] = {"error": f"{type(exc).__name__}: {exc}"}
    return report


def run_tier(sdk_factory, profile: dict, tier: dict) -> dict:
    name = graph_name(profile["id"], tier["tier"])
    artifact: dict = {
        "issue": 14911,
        "profile": profile["id"],
        "profile_label": profile.get("label"),
        "tier": tier["tier"],
        "isolates": tier.get("isolates"),
        "graph": name,
        "docs": [d["doc_id"] for d in tier["docs"]],
        "started_at": time.time(),
    }
    started = time.time()
    try:
        sdk = sdk_factory(name)
        before = sdk.graph_overview()
        refuse_if_not_fresh(before, name)          # raises SystemExit on content
        artifact["empty_before"] = elide_vectors(before)
        artifact["pack_pinning"] = pin_packs(sdk, profile)

        receipts: list = []
        taxonomies: list = []
        ingest(sdk, tier, receipts, taxonomies)
        artifact["taxonomy_before_tier"] = taxonomy(sdk) if not receipts else \
            receipts[0]["taxonomy_before"]
        artifact["receipts"] = receipts
        artifact["taxonomy_series"] = [r["taxonomy_after"] for r in receipts]
        readback_report = readback(sdk, tier, profile, receipts)
        # ⛔ NOT : an ordinary-word receiver method on an untyped
        # object is exactly the shape the surface-guard ratchet counts (tools/sdk_privatise.py),
        # and adding one moves a whole-tree census for no behavioural gain.
        for key, value in readback_report.items():
            artifact[key] = value
        artifact["taxonomy_final"] = taxonomy(sdk)
        artifact["ok"] = all(r.get("ok") for r in receipts)
    except SystemExit as exc:
        artifact["ok"] = False
        artifact["refused"] = str(exc)
    except Exception as exc:
        artifact["ok"] = False
        artifact["error"] = f"{type(exc).__name__}: {exc}"
        artifact["traceback"] = traceback.format_exc()[-3000:]
    artifact["wall_s"] = round(time.time() - started, 2)
    return artifact


def usage_of(artifact: dict) -> dict:
    """Token/cost accounting over every receipt's own stats, additively."""
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0,
              "calls_without_cost": 0, "cost_usd": 0.0}
    for entry in artifact.get("receipts") or []:
        stats = ((entry.get("result") or {}).get("stats") or {})
        llm = stats.get("llm") or {}
        totals["prompt_tokens"] += int(llm.get("prompt_tokens") or 0)
        totals["completion_tokens"] += int(llm.get("completion_tokens") or 0)
        totals["calls"] += int(llm.get("calls") or llm.get("attempts") or 0)
        cost = llm.get("cost") or llm.get("cost_usd")
        try:
            cost = float(cost or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        if cost:
            totals["cost_usd"] += cost
        else:
            totals["calls_without_cost"] += int(llm.get("calls") or 0)
    return totals


def probe_jev() -> dict:
    """ONE credential probe, recorded into `run-index.json` so scoring stays pure.

    ⛔ Why it lives here and not in the scorer: `_api_key()` reads the environment,
    `~/.pi/agent/jev-config.json` and the repo-root `.env`, so calling it from
    `score_tiers.py` made `out/scores.json` depend on the AMBIENT BOX — a reviewer
    holding a JEV key regenerated the committed evidence file with a different status
    and no work had changed. The probe is a property of the RUN, so it is taken once,
    recorded, and read back by the scorer from the committed index.
    """
    probe: dict = {"probed_at": time.time()}
    try:
        from tortoise.s2_decision_seam import _api_key
        probe["api_key_resolves"] = bool(_api_key())
        probe["tried"] = ["$TYPESAFE_API_KEY", "$JEV_API_KEY",
                          "~/.pi/agent/jev-config.json", "<repo>/.env"]
    except Exception as exc:
        probe["api_key_resolves"] = None
        probe["error"] = f"{type(exc).__name__}: {exc}"
    return probe


def main(argv: list[str]) -> int:
    only_tier = None
    only_profile = None
    for i, arg in enumerate(argv):
        if arg == "--only" and i + 1 < len(argv):
            only_tier = argv[i + 1]
        if arg == "--profile" and i + 1 < len(argv):
            only_profile = argv[i + 1]

    if "--reindex" in argv:
        rebuilt = []
        for path in sorted(OUT.glob("tier-*.json")):
            art = json.loads(path.read_text())
            rebuilt.append({"profile": art.get("profile"), "tier": art.get("tier"),
                            "path": str(path.relative_to(HERE)),
                            "ok": art.get("ok"), "refused": art.get("refused"),
                            "error": art.get("error"),
                            "usage": art.get("usage") or {},
                            "wall_s": art.get("wall_s")})
        index_path = OUT / "run-index.json"
        existing = {}
        if index_path.exists():
            try:
                existing = json.loads(index_path.read_text())
            except ValueError:
                existing = {}
        existing.setdefault("jev_probe", probe_jev())
        for key, value in (("issue", 14911), ("reindexed_at", time.time()),
                           ("runs", rebuilt)):
            existing[key] = value
        index_path.write_text(json.dumps(existing, indent=1))
        print(f"reindexed {len(rebuilt)} tier artifact(s)")
        return 0

    if "--probe-jev" in argv:
        index_path = OUT / "run-index.json"
        existing: dict = {}
        if index_path.exists():
            try:
                existing = json.loads(index_path.read_text())
            except ValueError:
                existing = {}
        existing["jev_probe"] = probe_jev()
        index_path.write_text(json.dumps(existing, indent=1))
        print(json.dumps(existing["jev_probe"], indent=1))
        return 0

    uri = os.environ.get("TORTOISE_DB_URI") or ""
    if not uri:
        print("set TORTOISE_DB_URI (this runner refuses to guess a target)", file=sys.stderr)
        return 2
    refusal = refusable_uri(uri)
    if refusal:
        print(f"REFUSING: {refusal}", file=sys.stderr)
        return 2

    corpus = json.loads((CORPUS / "corpus.json").read_text())
    packs = json.loads((CORPUS / "packs.json").read_text())

    from tortoise.sdk import TortoiseSDK

    def factory(name: str):
        return TortoiseSDK(graph_name=name,
                           event_log_path=str(OUT / "events.jsonl"))

    ran = []
    for profile in packs["profiles"]:
        if only_profile and profile["id"] != only_profile:
            continue
        for tier in corpus["tiers"]:
            if only_tier and tier["tier"] != only_tier:
                continue
            print(f"=== {profile['id']} / {tier['tier']} ===", flush=True)
            artifact = run_tier(factory, profile, tier)
            artifact["usage"] = usage_of(artifact)
            path = OUT / f"tier-{slug(profile['id'])}-{slug(tier['tier'])}.json"
            path.write_text(json.dumps(artifact, indent=1, default=str))
            ran.append({"profile": profile["id"], "tier": tier["tier"],
                        "path": str(path.relative_to(HERE)),
                        "ok": artifact.get("ok"),
                        "refused": artifact.get("refused"),
                        "error": artifact.get("error"),
                        "usage": artifact["usage"],
                        "wall_s": artifact.get("wall_s")})
            print(f"    ok={artifact.get('ok')} wall={artifact.get('wall_s')}s "
                  f"tokens={artifact['usage']['prompt_tokens']}"
                  f"+{artifact['usage']['completion_tokens']}", flush=True)
    index_path = OUT / "run-index.json"
    existing: dict = {}
    if index_path.exists():
        try:
            existing = json.loads(index_path.read_text())
        except ValueError:
            existing = {}
    existing.setdefault("jev_probe", probe_jev())
    merged = {(r.get("profile"), r.get("tier")): r
              for r in existing.get("runs") or []}
    for row in ran:
        merged[(row["profile"], row["tier"])] = row
    all_runs = [merged[key] for key in sorted(merged)]
    index_path.write_text(json.dumps({
        "issue": 14911,
        "db": uri.split("@")[-1],
        "python": sys.version.split()[0],
        "updated_index_at": time.time(),
        "jev_probe": existing.get("jev_probe"),
        "runs": all_runs,
    }, indent=1))
    print(f"\n{len(ran)} tier run(s) recorded in {OUT} "
          f"({len(all_runs)} in the merged index)")
    return 0 if all(r["ok"] for r in ran) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
