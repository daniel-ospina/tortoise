#!/usr/bin/env python3
"""Filing-quality report — is what we are ingesting actually FILED? (#15138)

The measurement leg of the owner's second ask: *"as we add stuff we check it's
filed properly, because we had data in previous graphs that was only points
because the extractor was broken, and a lot of noise from poor extraction."*

THIS IS A MEASUREMENT TOOL, NOT A SURFACE.  It exposes no MCP tool, no SDK
method and no endpoint — the same posture as ``tools/ask_shape_rate.py``.  It
reads a graph and prints/JSONs what it found.

IT NEVER WRITES AND NEVER BLOCKS.  The classification lives in
``tortoise/filing_quality.py`` (the same code the capture receipt uses), so the
report and the receipt cannot disagree about what "points only" means.

THREE MODES

  --graph      whole-graph census: the six classes over every node.  This is the
               reading that reproduces the 2026-12-04 topology table (a tenant's
               total shape), and it is what "before/after" a cleanup is measured
               with.
  --recent N   per-SESSION shapes over the N most recently created sessions
               (default 25), classified and aggregated.  This is the regression
               watch: a week where every session reads ``points_only`` is the
               ``team_{org}`` failure recurring on day one instead of year two.
  --session ID repeatable; measure exactly these sessions.

⛔ ``unmeasurable`` is a COVERAGE GAP, not a zero.  A session captured before the
provenance stamp existed has no ``source_session`` to find, and the report says
so rather than counting it as clean.

Exit codes: 0 report produced · 1 ``--fail-on`` verdict was present ·
2 no graph could be opened.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/filing_quality_report.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/filing_quality_report.py`"
    )

import argparse
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import filing_quality as fq


def _open_sdk(graph_name: str | None):
    """Bind a READ handle. ``graph_name`` is a census choice, never a write."""
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(graph_name=graph_name) if graph_name else TortoiseSDK()
    return sdk, sdk._get_proj()


def graph_census(proj) -> fq.FilingShape:
    """The whole graph's shape, using the same predicates as the per-ingest leg."""
    rows = proj.g._query(
        "MATCH (n:Point) WITH collect(n) AS ns "
        "RETURN size(ns) AS total, "
        "       size([x IN ns WHERE coalesce(x.is_operator, false) = true "
        "                         OR x.op_type IS NOT NULL]) AS operators"
    ).result_set
    total, operators = (int(rows[0][0] or 0), int(rows[0][1] or 0)) if rows else (0, 0)

    def _count(label: str) -> int:
        r = proj.g._query(f"MATCH (n:{label}) RETURN count(n)").result_set
        return int(r[0][0] or 0) if r else 0

    edges = proj.g._query("MATCH ()-[r]->() RETURN count(r)").result_set
    return fq.FilingShape(
        points=total - operators,
        operators=operators,
        objects=_count("Object"),
        subjects=_count("Subject"),
        sources=_count("Source"),
        edges=int(edges[0][0] or 0) if edges else 0,
    )


def recent_session_ids(proj, limit: int) -> list[str]:
    rows = proj.g._query(
        "MATCH (s:Session) "
        "RETURN s.id AS id, coalesce(s.created_at, '') AS created "
        "ORDER BY created DESC LIMIT $n",
        params={"n": int(limit)},
    ).result_set
    return [r[0] for r in rows if r and r[0]]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--graph", action="store_true",
                   help="whole-graph census instead of per-session shapes")
    p.add_argument("--recent", type=int, default=25, metavar="N",
                   help="measure the N most recent sessions (default 25)")
    p.add_argument("--session", action="append", default=[], metavar="ID",
                   help="measure this session id (repeatable)")
    p.add_argument("--graph-name", default=None, metavar="NS",
                   help="read this namespace instead of the configured default")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    # `--fail-on` turns the report into a CRON WATCH (exit 1), never a write
    # gate: it reads, and running it against a graph cannot block an ingest.

    p.add_argument("--fail-on", action="append", default=[], metavar="VERDICT",
                   choices=list(fq.VERDICTS),
                   help="exit 1 when this verdict is present (repeatable)")
    args = p.parse_args(argv)

    _sdk = None
    try:
        _sdk, proj = _open_sdk(args.graph_name)
        if args.graph:
            shape = graph_census(proj)
            verdict, reason = fq.classify(shape)
            payload = {"mode": "graph", **shape.as_dict(),
                       "verdict": verdict, "reason": reason,
                       "per_point": shape.per_point()}
            print(json.dumps(payload, indent=2) if args.json
                  else fq.format_report([shape], title="whole-graph filing shape",
                                        flag=False))
            return 1 if verdict in args.fail_on else 0

        ids = list(args.session) or recent_session_ids(proj, args.recent)
        if not ids:
            print("no sessions found in this graph", file=sys.stderr)
            return 2
        shapes = [fq.measure_for_session(proj, sid) for sid in ids]
        if args.json:
            print(json.dumps(
                [{"verdict": fq.classify(s)[0], **s.as_dict()} for s in shapes],
                indent=2))
        else:
            print(fq.format_report(shapes, title="filing quality — recent sessions"))
        present = {fq.classify(s)[0] for s in shapes}
        return 1 if present & set(args.fail_on) else 0
    except Exception as exc:
        print(f"filing_quality_report: could not read the graph: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        if _sdk is not None:
            _sdk.close()


if __name__ == "__main__":
    raise SystemExit(main())
