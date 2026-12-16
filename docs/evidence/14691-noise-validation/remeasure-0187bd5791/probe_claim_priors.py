#!/usr/bin/env python
"""#14691 re-measurement — WHY a second ingestion still creates claims.

Input: one `out/ingest-receipt.json` from `run_ingest.py` (both passes).
Reads the graph through the SDK doors only (`_tortoise_fts_query`, the very call
the capture path makes), and prints the two numbers the mechanism turns on:

  1. **Which claims were created anyway.**  Pass-2 receipt entries whose id is not
     a pass-1 id.  Each is attributed to a pass-1 claim by the committed
     `NOOP_MIN_OVERLAP` band, then graded by the committed boundary
     (`distinguishing_difference`) — i.e. *would the classifier have folded it if
     it had been given the prior*.
  2. **Whether the prior ever ARRIVED.**  For every claim that has a prior at the
     band, re-run the derived query (`_candidate_query_text` →
     `_tortoise_fts_query`) at several window widths and count the widths that
     return the prior.  A fold the classifier never adjudicated is not a decision
     about the claim; it is a retrieval miss, and the two are different defects.

Usage:
    TORTOISE_DB_URI=… DEEPSEEK unneeded \\
        python probe_claim_priors.py out/ingest-receipt.json --graph xv14691_noise
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

WINDOWS = (3, 10, 40, 120)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("receipt", type=Path)
    ap.add_argument("--graph", required=True)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    from tortoise.extractor_v2 import (
        NOOP_MIN_OVERLAP,
        _candidate_query_text,
        _sanitise_query_text,
        _token_overlap,
        distinguishing_difference,
    )
    from tortoise.sdk import TortoiseSDK

    receipt = json.loads(args.receipt.read_text())
    pass1, pass2 = receipt["passes"][0], receipt["passes"][1]

    def rows(p: dict) -> list[dict]:
        return [{"id": e.get("point_id"), "text": e.get("text") or "",
                 "dedup": e.get("dedup"),
                 # ⛔ #14691 review cycle 3: the recall column MUST re-issue the
                 # capture's OWN call, and that call names the capture's session
                 # so the callee excludes the capture's own turn echoes BEFORE
                 # its ``[:limit]`` cut (``_fts_rows``, #4509).  Without the
                 # session the probe measured a more crowded ranking than the
                 # leg ever sees.
                 "session": (d.get("result") or {}).get("session_id") or d.get("session_id")}
                for d in p["documents"]
                for e in ((d.get("result") or {}).get("points") or [])]

    a, b = rows(pass1), rows(pass2)
    ids1 = {r["id"] for r in a}
    created = [r for r in b if r["id"] not in ids1]
    folded = [r for r in b if r["id"] in ids1]

    report = {
        "receipt": str(args.receipt),
        "graph": args.graph,
        "pass2_receipt_rows": len(b),
        "pass2_folded_id_reused": len(folded),
        "pass2_created": len(created),
        "NOOP_MIN_OVERLAP": NOOP_MIN_OVERLAP,
        "created_claims": [],
        "window_recall": {},
    }

    sdk = TortoiseSDK(graph_name=args.graph)
    byid = {r["id"]: r["text"] for r in a}
    with_prior = 0
    dims = collections.Counter()
    recall = dict.fromkeys(WINDOWS, 0)
    for r in created:
        if not r["text"]:
            continue
        ov, prior = max(((_token_overlap(t, r["text"]), t) for t in byid.values()),
                        key=lambda z: z[0])
        entry = {"id": r["id"], "text": r["text"][:200],
                 "best_prior_overlap": round(ov, 3),
                 "boundary": (distinguishing_difference(prior, r["text"])
                              if ov >= NOOP_MIN_OVERLAP else None)}
        if ov >= NOOP_MIN_OVERLAP:
            with_prior += 1
            dims[entry["boundary"]] += 1
            # ⛔ The leg does NOT issue the raw derived text: `_derive_queries._add`
            # stores `_sanitise_query_text(q)` (extractor_v2.py:2880), and THAT is
            # what reaches `_fts_rows`. Skipping it was the same defect class
            # cycle 3 caught one stage earlier (the kwargs); on this corpus it is
            # inert (byte-identical output) but it must still be the same string.
            q = _sanitise_query_text(_candidate_query_text("point", r["text"]))
            # The capture leg's EXACT call shape (``extractor_v2._fts_rows`` —
            # cited by symbol, not line: the range drifted twice):
            # include_terminal=False for the point
            # leg, _record_reads=False, the read-path valid-time selection OFF
            # (#8487\u2192#12297), and this capture's session excluded so the
            # echo drop happens BEFORE the cut.  Any of these missing makes this
            # column a measurement of a DIFFERENT query.
            extra = ({"exclude_turn_echo_session": r["session"]}
                     if r.get("session") else {})
            for w in WINDOWS:
                ids = {row.get("id") for row in sdk._tortoise_fts_query(
                    q, entity_type="point", limit=w, include_terminal=False,
                    _record_reads=False, _valid_time_rerank=False, **extra)}
                if any(t == prior for i, t in byid.items() if i in ids):
                    recall[w] += 1
        report["created_claims"].append(entry)

    report["created_with_a_prior_at_the_band"] = with_prior
    report["created_without_a_prior_at_the_band"] = len(created) - with_prior
    report["boundary_verdicts"] = {str(k): v for k, v in dims.items()}
    report["window_recall"] = {str(w): v for w, v in recall.items()}
    report["window_recall_of"] = with_prior

    print(f"pass-2 receipt rows          : {len(b)}")
    print(f"  folded (id reused)         : {len(folded)}")
    print(f"  CREATED                    : {len(created)}")
    print(f"  ... with a prior at >={NOOP_MIN_OVERLAP} : {with_prior}"
          f"   (no prior: {len(created) - with_prior})")
    print("  boundary verdict on those  :", dict(dims))
    print("  the prior was RETURNED by the derived query, per window:")
    for w in WINDOWS:
        print(f"    limit={w:<4} {recall[w]} of {with_prior}")
    if args.out:
        args.out.write_text(json.dumps(report, indent=1))
        print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
