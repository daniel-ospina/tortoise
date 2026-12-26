#!/usr/bin/env python3
"""Offline CLI for the memory-injection feedback loop (#17224, Phase 1 MVP).

Commands:
  correlate  deterministic Tier-1 correlator for one session (0 LLM tokens)
  metrics    aggregate org/graph injection metrics
  judge      offline uncertainty-routed Tier-2 judge over stored transcripts
  summary    anonymized aggregate report for premise-labs/evals/injection-ax
  purge      invoke the 180-day TTL purge helper

Reads/writes the Postgres record via TORTOISE_RECORD_DSN (the app role); never
touches the live request path and never stores transcript prose in the
feedback tables. Run `--help` for arguments.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/memory_feedback.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/memory_feedback.py`"
    )

import argparse
import contextlib
import json
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _open_record():
    from tortoise.record_serve import open_record

    return open_record(statement_timeout_ms=15000)


def _open_record_dsn(dsn: str):
    from tortoise.record_serve import open_record

    return open_record(dsn, statement_timeout_ms=15000)


def _emit(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _cmd_correlate(args) -> int:
    from tortoise import memory_feedback as mf

    conn = _open_record()
    try:
        result = mf.correlate_session(
            conn, org_id=args.org, graph_id=args.graph, session_id=args.session)
        conn.commit()
        _emit(result)
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()


def _cmd_metrics(args) -> int:
    from tortoise import memory_feedback as mf

    conn = _open_record()
    try:
        _emit(mf.compute_metrics(
            conn, org_id=args.org, graph_id=args.graph,
            since_days=args.since_days))
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _cmd_summary(args) -> int:
    from tortoise import memory_feedback as mf

    conn = _open_record()
    try:
        report = mf.export_anonymized_summary(
            conn, org_id=args.org, graph_id=args.graph,
            since_days=args.since_days)
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True),
                                      encoding="utf-8")
        _emit(report)
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _cmd_judge(args) -> int:
    from tortoise import memory_feedback as mf

    if args.allow_unfiltered_visibility:
        from tortoise import ep_visibility

        ep_visibility.set_ep_visibility_resolver(lambda context: None)
    conn = _open_record()
    try:
        report = mf.run_tier2_judge(
            conn, org_id=args.org, graph_id=args.graph,
            session_ids=args.session or None,
            since_days=args.since_days,
            max_sessions=args.max_sessions,
            model_id=args.model)
        conn.commit()
        _emit(report)
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()


def _cmd_sweep(args) -> int:
    from tortoise import memory_feedback as mf

    if args.allow_unfiltered_visibility:
        from tortoise import ep_visibility

        ep_visibility.set_ep_visibility_resolver(lambda context: None)
    conn = _open_record()
    try:
        report = mf.run_feedback_sweep(
            conn,
            org_id=args.org,
            graph_id=args.graph,
            since_days=args.since_days,
            max_sessions=args.max_sessions,
            run_tier2=not args.no_tier2,
            max_judge_calls=args.max_judge_calls,
            model_id=args.model,
        )
        conn.commit()
        _emit(report)
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()


def _cmd_purge(args) -> int:
    from tortoise import memory_feedback as mf

    # The cross-tenant TTL purge helper is SECURITY DEFINER + service_role-only;
    # point this command at a maintenance/service DSN, never the RLS-bound app
    # role (which is refused by the function's grant).
    purge_dsn = (os.environ.get("TORTOISE_RECORD_PURGE_DSN")
                 or os.environ.get("TORTOISE_RECORD_BACKUP_DSN"))
    if not purge_dsn:
        print("purge requires TORTOISE_RECORD_PURGE_DSN or "
              "TORTOISE_RECORD_BACKUP_DSN (service_role/maintenance; the "
              "RLS-bound app role is refused by the function's grant)",
              file=sys.stderr)
        return 2
    conn = _open_record_dsn(purge_dsn)
    try:
        result = mf.purge_expired_feedback(
            conn, retention_days=args.retention_days)
        conn.commit()
        _emit(result)
        return 0
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_corr = sub.add_parser("correlate")
    p_corr.add_argument("--org", required=True)
    p_corr.add_argument("--graph", required=True)
    p_corr.add_argument("--session", required=True)
    p_corr.set_defaults(func=_cmd_correlate)

    p_metrics = sub.add_parser("metrics")
    p_metrics.add_argument("--org", required=True)
    p_metrics.add_argument("--graph", required=True)
    p_metrics.add_argument("--since-days", type=int, default=30)
    p_metrics.set_defaults(func=_cmd_metrics)

    p_summary = sub.add_parser("summary")
    p_summary.add_argument("--org", required=True)
    p_summary.add_argument("--graph", required=True)
    p_summary.add_argument("--since-days", type=int, default=30)
    p_summary.add_argument("--out")
    p_summary.set_defaults(func=_cmd_summary)

    p_judge = sub.add_parser("judge")
    p_judge.add_argument("--org", required=True)
    p_judge.add_argument("--graph", required=True)
    p_judge.add_argument("--session", action="append")
    p_judge.add_argument("--since-days", type=int, default=30)
    p_judge.add_argument("--max-sessions", type=int, default=50)
    p_judge.add_argument("--model")
    p_judge.add_argument(
        "--allow-unfiltered-visibility", action="store_true",
        help="explicitly declare a single-tenant deployment with no EP "
             "visibility policy (skip the hidden-node filter)")
    p_judge.set_defaults(func=_cmd_judge)

    p_sweep = sub.add_parser("sweep")
    p_sweep.add_argument("--org", required=True)
    p_sweep.add_argument("--graph", required=True)
    p_sweep.add_argument("--since-days", type=int, default=7)
    p_sweep.add_argument("--max-sessions", type=int, default=25)
    p_sweep.add_argument("--max-judge-calls", type=int, default=40)
    p_sweep.add_argument("--no-tier2", action="store_true")
    p_sweep.add_argument("--model")
    p_sweep.add_argument(
        "--allow-unfiltered-visibility", action="store_true",
        help="explicitly declare a single-tenant deployment with no EP "
             "visibility policy (skip the hidden-node filter)")
    p_sweep.set_defaults(func=_cmd_sweep)

    p_purge = sub.add_parser("purge")
    p_purge.add_argument("--retention-days", type=int, default=180)
    p_purge.set_defaults(func=_cmd_purge)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
