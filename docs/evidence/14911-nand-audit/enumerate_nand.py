#!/usr/bin/env python
"""#14911 — enumerate EVERY NAND operator written by the two after runs.

Reads the committed artifacts of `docs/evidence/14911-rerun-stages14/after-run{1,2}/`
and answers one question exhaustively: **which NAND operators did the write path
actually put in the graph, between which two statements, and by which rung?**

Why this file exists. `REPORT.md` §6 of the re-run bundle reported "NAND goes
over-firing: 0 -> 44-50, in 10 of 13 tiers" from TWO representative examples and a
counter. That is an inference, not a rate, and the counter is not the graph — see
`stats.nand_contradictions` (a `connection_dispatch` figure) versus the operator
points the read-back actually holds. This tool builds the population so a
classification can be exhaustive rather than illustrative.

TWO POPULATIONS, both reported, because they are different and only one of them
is what the re-run's number meant:

  * `dispatch`   — the operator writes the stage-3 NAND arm attributes to a
                   decision (`connection_dispatch.nand[]`, `verdict` in
                   `NAND_WRITING_VERDICTS` — both the lexical `contradiction` AND
                   the `incompatible_under_constraint` a declared rule computes,
                   because `stats.nand_contradictions` counts both). THIS is the
                   44 / 50 in the report, and it is what the counter counts.
  * `graph_only` — NAND operator points the read-back holds that NO dispatch
                   decision accounts for: the extraction arm's own emitted
                   NANDs. They move EP exactly like the counted ones, and the
                   counter the report reads cannot see them.

Nothing here calls a model, a socket or the graph: it is a pure function of the
committed artifacts, so a reviewer can recompute every row.

Usage:
    python enumerate_nand.py               # writes nand-operators.json + prints a census
    python enumerate_nand.py --check       # structural self-check AND drift vs the committed
                                           # artifact; writes nothing, non-zero on either

⛔ `--check` WRITES NOTHING (review of dcfac07, P2-1). It used to rebuild the report and
`OUT.write_text()` it unconditionally, so a "check" replaced the committed population before
testing it: drift against the committed artifact could never be reported, and a run that DID
find a defect left a substituted population on disk next to a non-zero exit. The check mode
now builds in memory, compares the exact bytes it would write, and writes only when the flag
is absent — the pattern `sync_corpus_ground_truth.py` already used.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE.parent / "14911-rerun-stages14"
CORPUS = HERE.parent / "14911-layered-eval" / "corpus" / "corpus.json"
OUT = HERE / "nand-operators.json"

RUN_NAMES = ("after-run1", "after-run2")

_WORD = re.compile(r"[a-z0-9][a-z0-9'\-]*")


def tokens(text) -> list[str]:
    return _WORD.findall(str(text or "").lower())


def norm(text) -> str:
    return " ".join(tokens(text))


def tier_artifacts(run: str) -> list[dict]:
    paths = sorted((RUNS / run).glob("tier-*.json"))
    out = []
    for path in paths:
        if path.name == "scores.json":
            continue
        out.append(json.loads(path.read_text()))
    return out


def point_texts(artifact: dict) -> dict:
    """id -> statement text, through the read doors only.

    Three sources, in order of authority, because an operator endpoint is not
    always a point the receipt listed:

    1. `neighbours[id].get_entity.reply.content` — the product's own get_entity
       door, which resolves ANY node id (point, entity, event) the read-back named;
    2. `related_content` on a relationship row — the read-back's own rendering of
       an endpoint, used only where get_entity did not run for that id;
    3. the write receipt's `points[].text` — the text the run minted, which is what
       a stage-3 decision quotes.
    """
    texts: dict = {}
    for node_id, entry in (artifact.get("neighbours") or {}).items():
        reply = (entry or {}).get("get_entity") or {}
        content = (reply.get("reply") or {}).get("content")
        if reply.get("ok") and content:
            texts[node_id] = content
    for rows in (artifact.get("expanded") or {}).values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            other = row.get("related_id")
            if other and other not in texts and row.get("related_content"):
                texts[other] = row["related_content"]
    for receipt in artifact.get("receipts") or []:
        result = receipt.get("result") or {}
        for point in result.get("points") or []:
            pid = point.get("id") or point.get("point_id")
            if pid and pid not in texts:
                texts[pid] = point.get("text") or point.get("content") or ""
    return texts


def graph_nand_operators(artifact: dict) -> list[dict]:
    """Every NAND operator the read-back holds, one row per (operator, endpoint pair).

    The door is `explore_connections` (`artifact["expanded"]`), which returns one
    relationship row per (endpoint, mechanism). An operator between A and B is
    therefore reported twice — once from each side — so rows are de-duplicated on
    (operator_id, sorted endpoint pair). An operator whose endpoints both live in
    the read-back is thus counted ONCE.

    ⚠️ `expanded` is capped at 80 ids per artifact (`run_tiers.py`), so this is a
    LOWER BOUND on the graph population. It is compared against
    `overview.structure.operators` (all mechanisms) for a sanity check — a NAND
    count above that total would be a read-back defect.
    """
    texts = point_texts(artifact)
    seen: dict = {}
    for pid, rows in (artifact.get("expanded") or {}).items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if str(row.get("mechanism") or "").upper() != "NAND":
                continue
            other = row.get("related_id")
            if not other:
                continue
            key = (row.get("operator_id"), tuple(sorted((pid, other))))
            if key in seen:
                continue
            seen[key] = {
                "operator_id": row.get("operator_id"),
                "endpoint_ids": list(key[1]),
                "a": texts.get(key[1][0]) or "",
                "b": texts.get(key[1][1]) or "",
            }
    return list(seen.values())


#: The verdicts that WRITE a NAND. A copy of
#: `tortoise.connection_dispatch.NAND_WRITING_VERDICTS`, kept here because this tool
#: imports nothing from the package (it is runnable against a bare artifact checkout), and
#: PINNED against the real set by
#: `tests/test_14924_nand_constraint.py::test_the_audit_population_is_the_set_that_writes`
#: so the two cannot drift. Re-spelling a closed set is only safe with a pin that reds.
NAND_WRITING_VERDICTS: frozenset[str] = frozenset({
    "contradiction", "incompatible_under_constraint"})


def dispatch_nand_rows(artifact: dict,
                       verdict: str | frozenset[str] | None = NAND_WRITING_VERDICTS,
                       ) -> list[dict]:
    """The stage-3 NAND decisions the receipt recorded.

    ⛔ THE DEFAULT IS THE SET THAT **WRITES**, WHICH IS THE POPULATION
    `stats.nand_contradictions` COUNTS (#14978 review round 42, P1: the default used to be
    the literal ``"contradiction"``, and that made the audit blind to the leg it was
    extended for). `Tortoise`'s counter wraps
    ``stats["contradiction"]``, which is incremented by a constraint verdict as well
    (``connection_dispatch.py``: ``stats["constraint"]`` then ``stats["contradiction"]``),
    and a constraint-derived NAND carries ``verdict == NLI_CONSTRAINT``
    (``"incompatible_under_constraint"``) — so a population filtered to the literal
    ``contradiction`` DROPPED every correct constraint NAND from the ``dispatch``
    population, put the operator it wrote back as ``graph_only`` (which carries no
    ``constraint`` record), and left ``classify()`` unable to return class (d) — the exact
    defect class (d) was added to fix, surviving in the instrument. It also made
    ``--check``'s reconciliation FALSE-red, because `dispatch_contradictions` then
    disagreed with the counter by one per constraint verdict.

    ``verdict=None`` returns EVERY decision (held / neutral / contradiction /
    constraint), which is what lets a graph-only operator be joined to the triage that saw
    it — a pair the mechanism HELD and wrote anyway is a different defect from a pair it
    never saw. A caller that wants the narrower historic set passes an explicit string.
    """
    rows = []
    for receipt in artifact.get("receipts") or []:
        dispatch = (receipt.get("result") or {}).get("connection_dispatch") or {}
        for decision in dispatch.get("nand") or []:
            got = decision.get("verdict")
            if isinstance(verdict, str):
                if got != verdict:
                    continue
            elif verdict is not None and got not in verdict:
                continue
            rows.append({
                "doc_id": receipt.get("doc_id"),
                "a": decision.get("a"),
                "b": decision.get("b"),
                "verdict": decision.get("verdict"),
                "rung": decision.get("rung"),
                "band": decision.get("band"),
                "cosine": decision.get("cosine"),
                "subject": decision.get("subject"),
                "answer_overlap": decision.get("answer_overlap"),
                "evidence": decision.get("evidence"),
                # #14924: the STRUCTURED record a constraint-derived NAND carries —
                # never parsed out of the prose above. The classifier's class (d) is
                # defined as *"must record WHICH constraint"*, so the id travels as a
                # field; a row without one cannot be scored as (d).
                "constraint": decision.get("constraint"),
            })
    return rows


def same_pair(x: str, y: str) -> bool:
    """Is statement `x` the statement stage 3 decided about, restated as `y`?

    Deliberately tight: identical after normalisation, or one contains the other
    as a whole-token substring. Stage 3 hands the endpoint statement straight to
    the mint, so an inexact match is a re-rendering, not a different pair — and a
    loose rule here would join an operator to a decision it never made.
    """
    nx, ny = norm(x), norm(y)
    if not nx or not ny:
        return False
    return nx == ny or nx in ny or ny in nx


def pair_in_graph(row: dict, ops: list[dict]) -> list[dict]:
    hits = []
    for op in ops:
        if ((same_pair(row["a"], op["a"]) and same_pair(row["b"], op["b"]))
                or (same_pair(row["a"], op["b"]) and same_pair(row["b"], op["a"]))):
            hits.append(op)
    return hits


def build() -> dict:
    corpus = json.loads(CORPUS.read_text())
    tiers = {t["tier"]: t for t in corpus["tiers"]}
    # ⛔ The tiers that DECLARE contradicting pairs (`expect.nand_pairs`) — read from the corpus
    # rather than named here, so the census below can report the spread BOTH ways: over every
    # tier-profile row and over the rows that are not the two the declaration already scopes.
    declaring = {name for name, t in tiers.items()
                 if (t.get("expect") or {}).get("nand_pairs")}
    operators: list[dict] = []
    per_artifact: list[dict] = []

    for run in RUN_NAMES:
        for artifact in tier_artifacts(run):
            tier_name = artifact.get("tier")
            profile = artifact.get("profile")
            graph_ops = graph_nand_operators(artifact)
            dispatch_rows = dispatch_nand_rows(artifact)
            all_decisions = dispatch_nand_rows(artifact, verdict=None)
            used: set = set()

            for index, row in enumerate(dispatch_rows):
                hits = pair_in_graph(row, graph_ops)
                for hit in hits:
                    used.add(hit["operator_id"])
                operators.append({
                    "run": run, "tier": tier_name, "profile": profile,
                    "source": "dispatch",
                    "dispatch_index": index,
                    "operator_ids": sorted({h["operator_id"] for h in hits}),
                    "in_graph": bool(hits),
                    "a": row["a"], "b": row["b"],
                    "rung": row["rung"], "band": row["band"], "cosine": row["cosine"],
                    "subject": row["subject"], "answer_overlap": row["answer_overlap"],
                    "evidence": row["evidence"], "doc_id": row["doc_id"],
                    "constraint": row.get("constraint"),
                })

            for op in graph_ops:
                if op["operator_id"] in used:
                    continue
                # did the triage SEE this pair at all, and what did it say? A pair it
                # HELD and wrote anyway is a different defect from one it never saw.
                seen_verdicts = sorted({d["verdict"] for d in all_decisions
                                        if pair_in_graph(d, [op])})
                operators.append({
                    "run": run, "tier": tier_name, "profile": profile,
                    "source": "graph_only",
                    "dispatch_index": None,
                    "operator_ids": [op["operator_id"]],
                    "in_graph": True,
                    "a": op["a"], "b": op["b"],
                    "rung": None, "band": None, "cosine": None,
                    "subject": [], "answer_overlap": None,
                    "evidence": None, "doc_id": None,
                    "dispatch_verdicts": seen_verdicts,
                })

            # ⛔ ABSENT IS NOT ZERO (this report's own §5 rule 3, pointing at the enumeration).
            # `or 0` rendered a MISSING `stats.nand_contradictions` as a measured zero, so the
            # before-regression head — where the key does not exist — produced 33 false
            # `COUNTER DEFECT` lines, and symmetrically a 0-vs-0 row passed over a datum nobody
            # recorded. `None` here means UNMEASURED and the check below reports it as such.
            receipts_stats = [((r.get("result") or {}).get("stats") or {})
                              for r in artifact.get("receipts") or []]
            if any("nand_contradictions" in s for s in receipts_stats):
                stat_nand_contradictions = sum(
                    int(s.get("nand_contradictions") or 0) for s in receipts_stats)
            else:
                stat_nand_contradictions = None
            per_artifact.append({
                "run": run, "tier": tier_name, "profile": profile,
                "graph_nand_operators": len(graph_ops),
                "dispatch_contradictions": len(dispatch_rows),
                "stats_nand_contradictions": stat_nand_contradictions,
                "structure_operators": ((artifact.get("overview") or {})
                                        .get("structure") or {}).get("operators"),
                "declares_nand_pairs": len(((tiers.get(tier_name) or {})
                                            .get("expect") or {}).get("nand_pairs") or []),
                "declares_negative_pairs": len(((tiers.get(tier_name) or {})
                                                .get("expect") or {}).get("paraphrase_pairs") or []),
            })

    # a duplicate pair written twice is TWO operator writes, and the counter counts
    # writes — so duplicates are surfaced rather than collapsed away.
    dupes = []
    seen_pairs: dict = {}
    for row in operators:
        if row["source"] != "dispatch":
            continue
        key = (row["run"], row["tier"], row["profile"], norm(row["a"]), norm(row["b"]))
        seen_pairs.setdefault(key, []).append(row["dispatch_index"])
    for key, indexes in seen_pairs.items():
        if len(indexes) > 1:
            dupes.append({"run": key[0], "tier": key[1], "profile": key[2],
                          "a": key[3], "b": key[4], "writes": len(indexes),
                          "dispatch_indexes": indexes})

    census = {}
    for run in RUN_NAMES:
        rows = [r for r in operators if r["run"] == run]
        distinct = {oid for r in rows if r["in_graph"] for oid in r["operator_ids"]}
        census[run] = {
            "dispatch_rows": sum(1 for r in rows if r["source"] == "dispatch"),
            "dispatch_rows_in_graph": sum(1 for r in rows if r["source"] == "dispatch" and r["in_graph"]),
            "graph_only_rows": sum(1 for r in rows if r["source"] == "graph_only"),
            "graph_only_held_by_triage": sum(
                1 for r in rows if r["source"] == "graph_only"
                and r.get("dispatch_verdicts") and "contradiction" not in r["dispatch_verdicts"]),
            "distinct_graph_operators": len(distinct),
            "attributed_graph_operator_slots": sum(len(r["operator_ids"]) for r in rows if r["in_graph"]),
            "tier_profiles_with_operators": len({(r["tier"], r["profile"]) for r in rows}),
            # ⛔ The field above counts (tier, profile) ROWS — there are 13 tiers, so 20 of them
            # cannot be tiers. It ALSO includes the two tiers that declare contradicting pairs,
            # which is the far side of the contrast §4.2 draws ("spread across many rows rather
            # than sitting on the declaring tiers"), so the measured contrast is this second figure.
            "tier_profiles_with_operators_non_declaring": len({
                (r["tier"], r["profile"]) for r in rows if r["tier"] not in declaring}),
            "declaring_tiers": sorted(declaring),
        }

    return {
        "issue": 14911,
        "about": ("every NAND operator the after runs wrote, from the committed artifacts "
                  "only — no graph, no model call"),
        "populations": {
            "dispatch": ("`connection_dispatch.nand[]` with verdict=='contradiction' — "
                         "the population `stats.nand_contradictions` counts, i.e. the "
                         "44 / 50 the re-run report quotes"),
            "graph_only": ("NAND operator points the read-back holds that NO dispatch "
                           "decision accounts for (the extraction arm's emitted NANDs) "
                           "— invisible to the counter the report reads"),
        },
        "census": census,
        "duplicate_writes": dupes,
        "per_artifact": per_artifact,
        "operators": operators,
    }


def check(report: dict, announce: bool = True) -> int:
    """Structural self-check. Exit 0 = every artifact consistent, 1 = a broken claim.

    `announce=False` suppresses the closing `OK` / `N defect(s)` line so a caller that has a
    SECOND verdict to fold in (`--check`'s drift comparison) can print one verdict instead of
    two — ⛔ because a drifted `--check` used to print `OK` and then `DRIFT`, so a CI step or a
    human grepping the natural token accepted an artifact the exit code had rejected.
    """
    bad = 0
    unmeasured_counters = 0
    for row in report["per_artifact"]:
        if row["graph_nand_operators"] > (row["structure_operators"] or 0):
            print(f"READ-BACK DEFECT {row['run']}/{row['tier']}/{row['profile']}: "
                  f"{row['graph_nand_operators']} NAND operators > "
                  f"{row['structure_operators']} total operators")
            bad += 1
        # ⛔ a MISSING counter is UNMEASURED, never a measured zero (§5 rule 3): comparing
        # against 0 reds every artifact from a head that predates the key, and 0-vs-0 would
        # pass over a datum nobody recorded.
        if row["stats_nand_contradictions"] is None:
            if row["dispatch_contradictions"]:
                unmeasured_counters += 1
        elif row["dispatch_contradictions"] != row["stats_nand_contradictions"]:
            print(f"COUNTER DEFECT {row['run']}/{row['tier']}/{row['profile']}: "
                  f"{row['dispatch_contradictions']} decision rows vs "
                  f"stats.nand_contradictions {row['stats_nand_contradictions']}")
            bad += 1
    for run, row in report["census"].items():
        if row["dispatch_rows"] == 0 and row["graph_only_rows"] == 0:
            continue
        print(f"{run}: dispatch={row['dispatch_rows']} "
              f"(in graph {row['dispatch_rows_in_graph']}) "
              f"graph_only={row['graph_only_rows']} "
              f"distinct_graph_ops={row['distinct_graph_operators']} held_by_triage={row['graph_only_held_by_triage']} "
              f"tier-profiles={row['tier_profiles_with_operators']} "
              f"non-declaring={row['tier_profiles_with_operators_non_declaring']}")
    if unmeasured_counters:
        print(f"COUNTER UNMEASURED on {unmeasured_counters} artifact(s) whose decision rows "
              f"exist but whose receipts carry no stats.nand_contradictions — absent is NOT "
              f"zero, so nothing is compared there")
    if announce:
        print("OK" if not bad else f"{bad} defect(s)")
    return 0 if not bad else 1


def main(argv: list[str]) -> int:
    report = build()
    fresh = json.dumps(report, indent=1)
    if "--check" in argv:
        # ⛔ compare BEFORE anything is written: a check that rewrites the artifact first can
        # never report drift, and a failing check would still have replaced the population.
        committed = OUT.read_text() if OUT.exists() else None
        bad = check(report, announce=False)
        drift = committed is None or committed != fresh
        if committed is None:
            print(f"MISSING — {OUT.name} is not committed; run without --check to write it",
                  file=sys.stderr)
        elif drift:
            print(f"DRIFT — {OUT.name} does not match what this tool builds from the committed "
                  f"artifacts; run without --check to rewrite it", file=sys.stderr)
        # ⛔ ONE verdict, printed only when BOTH halves pass: the closing token used to be
        # `OK` even on a drifted run, so the exit code and the visible answer disagreed.
        if bad:
            print(f"{bad} defect(s)", file=sys.stderr)
        if bad or drift:
            return 1
        print("OK")
        return 0
    # ⛔ NO ARGUMENT MEANS WRITE, AND NOTHING ELSE DOES (review of 86a069dc, P3). This used to
    # fall through to the write for ANY argv that was not `--check`, so `--help`, a typo, or any
    # future flag SILENTLY REWROTE the committed population — the same "it wrote what it was
    # asked to check" family as the round-3 fix, which guarded only `--check`. Measured: with
    # `nand-operators.json` perturbed, `enumerate_nand.py --help` rewrote it, printed `OK` and
    # exited 0. An unrecognised argument is now a usage error that writes nothing.
    if argv:
        print(f"unknown argument(s) {argv!r} — usage: enumerate_nand.py (write) | "
              f"enumerate_nand.py --check (verify, never writes)", file=sys.stderr)
        return 2
    OUT.write_text(fresh)
    print(f"wrote {OUT}")
    return check(report)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
