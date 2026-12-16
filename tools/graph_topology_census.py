#!/usr/bin/env python3
"""Classify EVERY graph on the instance against the set the product SWEEPS (#15138).

WHY THIS EXISTS
---------------
`#15138` could not be decided because nobody could say, per graph, *which product
surface resolves it*: the meter and the backup sweep enumerate control-plane rows,
the write path opens a credential's `graphs.namespace`, the ACL derives a pattern
from ids, and the discovery surface lists namespaces — so a graph can hold
gigabytes while every billing and durability surface is blind to it.

This tool answers the question the decision needs, per graph, with LIVE counts:

    for each graph on the FalkorDB instance:
        is it REACHABLE by the write path's namespace (an owning org)?
        is it in the set `backup_sweep._sweep_graph_list` dumps and meters?
        how many nodes does it hold?

    ⛔ NOT "how much memory" — but for a sharper reason than "it cannot be
    measured": a per-graph byte figure DOES exist on FalkorDB
    (`GRAPH.MEMORY USAGE <graph> SAMPLES <n>`, wrapped by
    `graph_storage.measure_graph_storage`), and the backup sweep meters every
    graph it dumps with it (`_record_org_storage`). It is a SAMPLES ESTIMATE that
    is BLIND to the HNSW vector index — `graph_storage`'s caveat 3, 8.5x-21.7x
    under-report on the index share — so it is a RANGE with a caveat, not an
    allocation. (The meter itself is NOT scoped to any list: it takes a name. What
    is scoped is the shipped METERING path, `_record_org_storage`, which walks the
    sweep's graph list — and that list is precisely the set this tool must not
    assume.) So the report carries the EXACT
    instance-wide `instance_used_memory` (`INFO memory`) and NO per-row memory
    key: a per-row column here would read as a measured allocation and would be a
    lower bound, which is the number this decision must not be given.

The buckets are named in the vocabulary the decision uses (`SWEPT`,
`BLIND_SPOT`, `UNRESOLVED`, `SWEEP_UNREADABLE`) and exported, so a test asserts
on the vocabulary rather than on report substrings.

⛔ IT ISSUES NO WRITE. This tool never writes and never deletes: the handle comes
from `reap_empty_test_graphs._read_handle`, whose write-freedom is the flag PAIR
(`skip_health_check=True, ensure_indexes=False`) — opening a graph the store does
not hold would otherwise CREATE it through the open-time health probe (#11113).
The only commands issued are `GRAPH.LIST`, a per-graph `MATCH (n) RETURN count(n)`,
and one INSTANCE-WIDE `INFO memory`.

⚠️ "ISSUES NO WRITE" IS THE CLAIM, and it is deliberately narrower than "cannot
create one": the flag pair makes the OPEN write-free, but a `MATCH (n) RETURN
count(n)` against a graph DELETED between the `GRAPH.LIST` and that count is the
same create-on-first-query mechanism #11113 documents. That window is narrow
(it needs the deletion to land inside one census pass) and it is named here rather
than implied away — a report is a read, and the honest statement of a read is that
it issues no write, not that no write can happen. The per-graph `GRAPH.MEMORY USAGE`
estimate is deliberately NOT issued (see WHY THIS EXISTS): it is blind to the
vector index, and this report's memory column is the exact instance figure.

WHY IT IS NOT FOLDED INTO `reap_empty_test_graphs.py`: that tool DELETES, and its
safety argument is "only empty test-org graphs". This one reports on graphs that
hold data and must never be deleted without a human, which is the opposite
disposition — sharing a `--execute` flag with a tool that has a delete path is how
a report becomes an outage. The PRIMITIVES are shared (imported, not copied).

USAGE
-----
    uv run python tools/graph_topology_census.py                # markdown table
    uv run python tools/graph_topology_census.py --json         # machine-readable
    uv run python tools/graph_topology_census.py --org <org_id> # one tenant only

Exit codes: 0 = a complete report was produced (which may well contain blind
spots — that is a FINDING, not a failure); 2 = the report could not be produced
honestly (no control plane, the graph list unreadable, every owning org's sweep
list unreadable). A tool that exits 1 on a blind spot would be indistinguishable,
in CI, from a tool that failed.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/graph_topology_census.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/graph_topology_census.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)

import argparse
import json
import os
import re
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.reap_empty_test_graphs import (
    _mb,
    _namespace_index,
    _node_count,
    _owns_namespace,
    _read_handle,
    _used_memory,
)

#: The bucket vocabulary. Exported so tests assert on it, not on prose.
#: A graph is in exactly ONE of these.
SWEPT = "swept"
BLIND_SPOT = "blind-spot"
UNRESOLVED = "unresolved"
SWEEP_UNREADABLE = "sweep-unreadable"

BUCKETS = (SWEPT, BLIND_SPOT, UNRESOLVED, SWEEP_UNREADABLE)

#: A FalkorDB graph name that is actually a CONTROL-PLANE GRAPH ID — the shape
#: `#15138` read as a "third naming scheme". Defined ONCE, in `graph_identity`,
#: because the census must classify by exactly the predicate the open seams
#: refuse by: a row that is a blind spot for this tool and illegal for the writer
#: (or vice versa) would make the report argue with the code.
from tortoise.graph_identity import is_graph_id_shaped  # noqa: E402

#: Test/verification naming, used only to LABEL a row (never to authorise
#: anything). These are the names this repo's own lanes mint on shared instances.
TEST_NAME_MARKERS = re.compile(
    r"(?:^|_)(?:live-v\d+|acl-verify(?:-\d+)?|e2e|agent|probe|scratch)\b|\btest\b",
    re.IGNORECASE,
)


def is_legacy_org_namespace(graph_name: str) -> bool:
    """The pre-#3543 org-level spelling — `team_{org_id}`, still live on disk.

    Legacy, not illegal: `hosted_api._graph_has_org_namespace`,
    `mcp_auth.resolve_graph_target` and `mcp_server.tortoise_list_graphs` all
    accept both spellings because no data migration rewrote the stored
    namespace. It is labelled here so the decision can name it explicitly.
    """
    return str(graph_name or "").startswith("team_")


def _list_graphs(proj) -> list[str]:
    """Every graph name on the instance (`GRAPH.LIST`), sorted for stable output."""
    rows = proj.db.execute_command("GRAPH.LIST")
    out: list[str] = []
    for row in rows or []:
        name = row.decode() if isinstance(row, (bytes, bytearray)) else str(row)
        out.append(name)
    return sorted(set(out))


def _sweep_index(orgs: list[str], *, source: Any) -> tuple[dict[str, list[dict]], list[str]]:
    """`namespace -> sweep rows` for every org, plus the orgs whose list failed.

    The sweep list is the PRODUCT's answer to "what do we meter and dump", taken
    from the one function that answers it (`_sweep_graph_list`) rather than
    re-derived — a census that re-derived it would be a sixth opinion and could
    disagree with the sweep it is meant to audit.
    """
    from tortoise.backup_sweep import _sweep_graph_list

    index: dict[str, list[dict]] = {}
    failed: list[str] = []
    for org_id in orgs:
        try:
            rows = _sweep_graph_list(source, org_id)
        except Exception as exc:
            print(f"census: sweep list for {org_id} unreadable: {exc}",
                  file=sys.stderr)
            failed.append(org_id)
            continue
        for row in rows:
            name = row.get("graph_name") or ""
            if name:
                index.setdefault(name, []).append({"org_id": org_id, **row})
    return index, failed


def classify(graph_name: str, *, sweep_index: dict[str, list[dict]],
             namespace_index: dict[str, dict],
             failed_orgs: list[str]) -> dict:
    """ONE verdict per graph. Order matters and is the safety property.

    1. In an org's sweep list ⇒ ``SWEPT`` (metered AND dumped). A namespace listed
       by two orgs is reported as such — that is a control-plane defect, not a
       detail to hide.
    2. An org OWNS the spelling but its sweep list could not be produced ⇒
       ``SWEEP_UNREADABLE``: the honest answer is "not measured", never
       blind-spot and never swept. The distinction matters because a blind spot is
       a defect to file and an unreadable sweep is a tool failure to retry.
       ⛔ **This arm is tested BEFORE the blind-spot arm below, and the numbering
       follows the code.** A reader who numbered ``BLIND_SPOT`` second (as this
       docstring once did) would predict a defect to file for the one case that is
       a tool failure to retry — the two buckets disagree on exactly the graphs an
       unreadable org owns, which is why the order is a safety property and not a
       style choice.
    3. Not swept, no owner ⇒ ``UNRESOLVED``: nobody's row claims it. A human
       question — never a deletion candidate on this evidence (see the reaper's
       refusal 2).
    4. Not swept, but an org OWNS the spelling and its sweep list WAS produced ⇒
       ``BLIND_SPOT``: the product will never meter or back it up, and nothing will
       ever notice. This is the bucket #15138 exists to surface.
    """
    swept_by = sweep_index.get(graph_name, [])
    if swept_by:
        orgs = sorted({r["org_id"] for r in swept_by})
        return {"bucket": SWEPT, "orgs": orgs,
                "graph_ids": sorted({str(r.get("graph_id") or "") for r in swept_by}),
                "kinds": sorted({str(r.get("kind") or "") for r in swept_by}),
                "note": ("listed by MORE THAN ONE org — control-plane defect"
                         if len(orgs) > 1 else "")}
    owner = namespace_index.get(graph_name)
    if owner:
        org_id = str(owner.get("org") or "")
        if org_id in failed_orgs:
            return {"bucket": SWEEP_UNREADABLE, "orgs": [org_id],
                    "graph_ids": [], "kinds": [],
                    "note": "the org's sweep list raised — not measured"}
        return {"bucket": BLIND_SPOT, "orgs": [org_id],
                "graph_ids": [str(owner.get("gid") or "")] if owner.get("gid") else [],
                "kinds": [],
                "note": "an org's row/spelling claims this name, the sweep omits it"}
    return {"bucket": UNRESOLVED, "orgs": [], "graph_ids": [], "kinds": [],
            "note": "no control-plane row or org spelling claims this name"}


def _namespace_owners(cp) -> dict[str, dict]:
    """`namespace -> {"org", "gid"}` from the ONE control-plane index.

    `_namespace_index` is the reaper's (and therefore already reviewed) map of
    every accepted spelling — `organizations.graph_name` verbatim,
    `canonical_org_graph_name`, `team_{org}`, and every `public.graphs.namespace`
    row. Reusing it is deliberate: a sixth spelling map is a seventh opinion about
    what a legal graph name is.
    """
    # ⛔ NOT a degradation arm. `_namespace_index` raises on an unreadable control
    # plane by design ("a resolver that degrades to 'unknown' is indistinguishable
    # from 'no owner'"), and swallowing it here would be worse than there: every
    # graph the sweep omits would fall through to UNRESOLVED, so BLIND_SPOT would
    # read as 0 for a run that measured nothing — a clean-looking census over an
    # unmeasured control plane. Ownership is an INPUT to the classification, so a
    # missing one is a refusal, not a verdict (#15138 review F1).
    try:
        namespaces = _namespace_index(cp)  # covers EVERY org in one pass
    except Exception as exc:
        raise RuntimeError(
            "control-plane namespace index unreadable — ownership is an INPUT to "
            f"the classification, so no graph can be bucketed: {exc}") from exc
    index: dict[str, dict] = {}
    for namespace, meta in (namespaces or {}).items():
        org_row = meta.get("org") or {}
        org_id = str(org_row.get("id") or org_row.get("org_id") or "")
        if org_id:
            index[namespace] = {"org": org_id, "gid": meta.get("gid")}
    return index


def build_report(*, org_filter: str | None = None, proj=None, cp=None) -> dict:
    """The full census. NEVER writes. Raises ``RuntimeError`` when unproducible."""
    from tortoise.supabase_control import get_control_plane, is_supabase_enabled

    if not is_supabase_enabled():
        raise RuntimeError(
            "no Supabase control plane configured — the census compares the store "
            "against the CONTROL-PLANE sweep set, so a registry/embedded deployment "
            "has nothing to compare (use reap_empty_test_graphs.py for a store-only "
            "listing)")
    cp = cp or get_control_plane()
    proj = proj or _read_handle()

    from tortoise.backup_sweep import enumerate_orgs

    all_orgs = [str(o) for o in enumerate_orgs(cp)]
    if not all_orgs:
        # ⛔ A CONFIRMED-EMPTY ORG CENSUS IS NOT "no tenant graphs". `enumerate_orgs`
        # documents `Confirmed-empty returns []` as a LEGAL return, and the two are
        # distinguishable only by what the store still holds: with no org entering the
        # ownership index EVERY graph classifies UNRESOLVED, `blind-spot` reads 0 and the
        # run exits 0 — over a store that still holds the unrowed `team_{org}` graphs this
        # census exists to find. That is the restored-empty / mis-scoped control plane the
        # migration runbook is written for (§7.4 step 1 dumps them FIRST), so a zero here
        # silently cancels the one action the report is supposed to force. Same family as
        # the two refusals below: a run that measured NOTHING is a tool failure.
        raise RuntimeError(
            "the control plane returned ZERO organizations — nothing could be "
            "compared against the sweep set, so no graph can be called a blind spot "
            "(or cleared of being one); nothing was classified")
    if org_filter:
        orgs = [o for o in all_orgs if o == org_filter]
        if not orgs:
            raise RuntimeError(f"org {org_filter!r} is not in the org census")
    else:
        orgs = all_orgs

    names = _list_graphs(proj)
    if not names:
        # An EMPTY list is not "everything is clean": it is a store that answered
        # nothing (a per-graph tenant credential is refused GRAPH.LIST — #11113).
        raise RuntimeError(
            "GRAPH.LIST returned no graphs — the credential cannot enumerate the "
            "store (a per-graph tenant key is refused this command); nothing was "
            "classified")

    # ⛔ THE SWEEP INDEX IS BUILT OVER EVERY ORG, even when ONE org is reported.
    # `classify` reads "an org OWNS this name" from the INSTANCE-WIDE ownership
    # index (`_namespace_owners`), so narrowing the ORG LIST before enumerating
    # sweep lists consulted only the filtered tenant's — and then every OTHER
    # tenant's swept graph matched "an org's row claims this name, the sweep omits
    # it" and was reported as `blind-spot` when the sweep was never asked. A false
    # blind spot is the bucket a human is meant to ACT on (#15141 review, P2), so
    # the filter narrows the ROWS below, never the inputs to the classification.
    sweep_index, failed = _sweep_index(all_orgs, source=cp)
    if len(failed) == len(all_orgs):
        # `all_orgs` is non-empty here — the zero-org case is refused above — so this
        # is "no org's sweep list could be produced" rather than "there are no orgs".
        # The docstring's own contract: if not one org's sweep list could be
        # produced, every graph would land in SWEEP_UNREADABLE and `main` would
        # still exit 0. A run that measured NOTHING is a tool failure.
        raise RuntimeError(
            f"every org's sweep list was unreadable ({len(failed)} of "
            f"{len(all_orgs)}) — nothing could be classified")
    owners = _namespace_owners(cp)
    for org_id in all_orgs:
        for spelling in _own_spellings_for(org_id):
            owners.setdefault(spelling, {"org": org_id, "gid": None})

    rows = []
    for name in names:
        verdict = classify(name, sweep_index=sweep_index,
                          namespace_index=owners, failed_orgs=failed)
        if org_filter and org_filter not in verdict["orgs"]:
            continue
        rows.append({
            "graph": name,
            **verdict,
            "nodes": _node_count(proj, name),
            "legacy_org_spelling": is_legacy_org_namespace(name),
            "graph_id_shaped": is_graph_id_shaped(name),
            "test_named": bool(TEST_NAME_MARKERS.search(name)),
            "owns": bool(_owns_namespace(verdict["orgs"][0], name))
            if verdict["orgs"] else False,
        })

    counts = {b: sum(1 for r in rows if r["bucket"] == b) for b in BUCKETS}
    return {
        "orgs_censused": len(orgs),
        "org_filter": org_filter,
        "graphs_on_instance": len(names),
        "orgs_sweep_unreadable": failed,
        "graphs_total": len(rows),
        "instance_used_memory": _used_memory(proj),
        "counts": counts,
        "rows": sorted(rows, key=lambda r: (BUCKETS.index(r["bucket"]), r["graph"])),
    }


def _own_spellings_for(org_id: str) -> tuple[str, ...]:
    """The spellings an org's DEFAULT graph is known by — mirrors the reaper."""
    from tortoise.sdk import canonical_org_graph_name

    return (canonical_org_graph_name(org_id), f"team_{org_id}", f"org_{org_id}")


def _print_markdown(report: dict) -> None:
    c = report["counts"]
    if report.get("org_filter"):
        # A filtered run must not read as "N graphs on the instance": the rows are
        # this tenant's, while `graphs_on_instance` is what the store answered.
        print(f"# Graph topology census — {report['graphs_total']} graphs for org "
              f"`{report['org_filter']}` (of "
              f"{report.get('graphs_on_instance', report['graphs_total'])} on the "
              f"instance)\n")
    else:
        print(f"# Graph topology census — {report['graphs_total']} graphs on the instance\n")
    print(f"- orgs censused: **{report['orgs_censused']}**")
    if report["orgs_sweep_unreadable"]:
        print(f"- ⚠️ sweep list UNREADABLE for: {', '.join(report['orgs_sweep_unreadable'])}")
    print(f"- instance used_memory: {_mb(report['instance_used_memory'])}\n")
    print("| bucket | graphs |")
    print("|---|---|")
    for bucket in BUCKETS:
        print(f"| `{bucket}` | {c[bucket]} |")
    print()
    print("| graph | bucket | org | nodes | flags |")
    print("|---|---|---|---|---|")
    for r in report["rows"]:
        flags = [k for k in ("legacy_org_spelling", "graph_id_shaped", "test_named")
                 if r[k]]
        org = ",".join(r["orgs"]) or "—"
        nodes = "unreadable" if r["nodes"] is None else str(r["nodes"])
        star = " ⚠️" if r["bucket"] in (BLIND_SPOT, SWEEP_UNREADABLE) else ""
        print(f"| `{r['graph']}` | {r['bucket']}{star} | {org} | {nodes} | "
              f"{', '.join(flags) or '—'} |")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--org", default=None, help="census ONE org only")
    args = ap.parse_args(argv)
    try:
        report = build_report(org_filter=args.org)
    except Exception as exc:
        print(f"census: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True, default=str))
    else:
        _print_markdown(report)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
