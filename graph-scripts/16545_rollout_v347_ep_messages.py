#!/usr/bin/env python3
"""#16545 — v3.47 Tilted-Beta EP rollout: clear pre-v3.47 edge messages + full re-dream.

WHY (the upgrade hazard this closes)
------------------------------------
PR #16545 (ONTOLOGY v3.47, Tilted-Beta epistemic engine) changed the meaning of
persisted edge message slots (``r.msg_alpha``, ``r.msg_beta``,
``r.back_msg_alpha``, ``r.back_msg_beta``) on ``IMPL|NAND`` edges:

  * Pre-v3.47 stored Beta natural-parameter increments ``(Δα, Δβ)`` (which
    could be simultaneously positive on both slots and used non-tilted scales).
  * v3.47 encodes signed log-tilt ``λ`` into ``(max(0, λ), max(0, -λ))`` so at
    most one slot is positive and node posteriors sum ``λ_i = msg_alpha - msg_beta``.

After upgrading the binary on an existing graph, local 2-hop EP passes
(``dream(mode="local")``, ``dream(mode="stale-first")``, ``compute_confidence``)
warm-start from persisted messages on unvisited edges outside their local
window — mixing old Beta increments with new Tilted-Beta log-tilts, while
unvisited claims retain pre-v3.47 posteriors indefinitely.

This rollout script performs the clean two-step cutover per graph:

  1. ``ep.invalidate_messages()`` — drops ``msg_alpha``, ``msg_beta``,
     ``back_msg_alpha``, ``back_msg_beta`` on all ``IMPL|NAND`` edges AND
     journals ``EdgeMessagesCleared("all")`` so journal rebuild stays in parity.
  2. ``sdk.dream(mode="full", warm_start=False, require_calibration=False)`` —
     recomputes whole-graph v3.47 Tilted-Beta beliefs from scratch from the
     durable baselines and operators, stamping ``lastDreamedAt`` and clearing
     stale dirty roots. If a large graph exceeds the per-chunk operator cap
     (``coverage < 1.0``), bounded cold ``stale-first`` passes continue until
     coverage reaches ``1.0`` (or fail closed if convergence stalls).

Safety & idempotency
--------------------
* **DRY-RUN by default** — inspects edge-message counts (including guaranteed
  pre-v3.47 dual-positive ``msg_alpha > 0 AND msg_beta > 0`` edges) without
  writing anything. Pass ``--apply`` to execute.
* **Non-test graph guard** — writing to any graph whose SDK-resolved name is
  not ``tortoise_test_*`` / ``test_*`` requires ``--yes`` alongside ``--apply``.
* **Idempotent** — safe to re-run; an already-migrated graph re-converges to
  identical v3.47 Tilted-Beta beliefs with ``dual_positive_edges == 0``.
* **Fail-closed** — exits non-zero if any graph fails to converge or retains
  dual-positive pre-v3.47 edge messages after apply.

Usage:
    # Single graph (TORTOISE_DB_URI or --uri), read-only dry-run (default):
    uv run python graph-scripts/16545_rollout_v347_ep_messages.py [--uri URI] [--namespace NS]

    # Single graph, apply rollout:
    uv run python graph-scripts/16545_rollout_v347_ep_messages.py --apply --yes [--uri URI] [--namespace NS]

    # Hosted multi-tenant rollout across all non-deleted orgs:
    uv run python graph-scripts/16545_rollout_v347_ep_messages.py --all-orgs
    uv run python graph-scripts/16545_rollout_v347_ep_messages.py --all-orgs --apply --yes [--limit N]
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before module imports below.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"graph-scripts/16545_rollout_v347_ep_messages.py requires Python >= 3.12 "
        f"(got {sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python graph-scripts/16545_rollout_v347_ep_messages.py`"
    )

import argparse
import json
import os
from typing import Any

# Allow running from the worktree root or from graph-scripts/.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from tortoise.live import _live_only  # noqa: E402

DEFAULT_URI = "docker://:falkordb@localhost:6379/tortoise"


def _scalar_int(rows: Any) -> int:
    if not rows or not rows[0] or rows[0][0] is None:
        return 0
    return int(rows[0][0])


def inspect_ep_messages(proj) -> dict[str, int]:
    """Read-only snapshot of persisted EP edge-message slots on ``proj``.

    Uses ``ro_query`` (fallback to ``query`` for minimal mocks) so dry-runs
    never open a write lane.
    """
    graph = getattr(proj, "g", proj)

    total_ep_edges = _scalar_int(
        graph.ro_query("MATCH ()-[r:IMPL|NAND]->() RETURN count(r)").result_set
    )
    edges_with_messages = _scalar_int(
        graph.ro_query(
            "MATCH ()-[r:IMPL|NAND]->() "
            "WHERE r.msg_alpha IS NOT NULL OR r.msg_beta IS NOT NULL "
            "   OR r.back_msg_alpha IS NOT NULL OR r.back_msg_beta IS NOT NULL "
            "RETURN count(r)"
        ).result_set
    )
    dual_positive_edges = _scalar_int(
        graph.ro_query(
            "MATCH ()-[r:IMPL|NAND]->() "
            "WHERE (coalesce(r.msg_alpha, 0.0) > 0.0 "
            "       AND coalesce(r.msg_beta, 0.0) > 0.0) "
            "   OR (coalesce(r.back_msg_alpha, 0.0) > 0.0 "
            "       AND coalesce(r.back_msg_beta, 0.0) > 0.0) "
            "RETURN count(r)"
        ).result_set
    )
    negative_slot_edges = _scalar_int(
        graph.ro_query(
            "MATCH ()-[r:IMPL|NAND]->() "
            "WHERE coalesce(r.msg_alpha, 0.0) < 0.0 "
            "   OR coalesce(r.msg_beta, 0.0) < 0.0 "
            "   OR coalesce(r.back_msg_alpha, 0.0) < 0.0 "
            "   OR coalesce(r.back_msg_beta, 0.0) < 0.0 "
            "RETURN count(r)"
        ).result_set
    )
    live_op = _live_only("op.status")
    live_operators = _scalar_int(
        graph.ro_query(
            "MATCH (op:Point) "
            f"WHERE (op.is_operator = true OR op.op_type IS NOT NULL) AND {live_op} "
            "RETURN count(op)"
        ).result_set
    )
    return {
        "total_ep_edges": total_ep_edges,
        "edges_with_messages": edges_with_messages,
        "dual_positive_edges": dual_positive_edges,
        "negative_slot_edges": negative_slot_edges,
        "live_operators": live_operators,
    }


def rollout_v347_ep_messages(
    sdk,
    *,
    dry_run: bool = True,
    max_hops: int = 2,
    budget: int | None = None,
    max_followup_windows: int = 50,
) -> dict[str, Any]:
    """Clear pre-v3.47 persisted edge messages and run a cold full dream pass.

    Importable so tests and ops runners can invoke it directly against an
    existing ``TortoiseSDK`` instance.
    """
    proj = sdk._get_proj()
    graph_name = getattr(getattr(proj, "g", None), "name", "<unknown>")
    before = inspect_ep_messages(proj)

    if dry_run:
        return {
            "graph": graph_name,
            "dry_run": True,
            "before": before,
            "cleared_edges": 0,
            "dream": None,
            "followup_passes": 0,
            "after": before,
            "converged": True,
        }

    # Step 1: Journaled drop of all persisted IMPL|NAND edge messages.
    ep = sdk._get_ep()
    cleared_edges = int(ep.invalidate_messages())

    # Step 2: Whole-graph cold dream pass from durable baselines + operators.
    dream_result = sdk._dream(
        mode="full",
        max_hops=max_hops,
        budget=budget,
        warm_start=False,
        require_calibration=False,
    )
    converged = bool(dream_result.get("converged_all", False))

    # Step 3: If a large graph hit the per-chunk operator cap during full mode
    # (coverage < 1.0 despite converging and affecting reachable claims), drain
    # remaining stale windows cold. Fail closed if the follow-up cap is hit.
    followup_passes = 0
    if (
        converged
        and int(dream_result.get("total_affected", 0) or 0) > 0
        and float(dream_result.get("coverage", 1.0) or 0.0) < 1.0
    ):
        drained = False
        for _ in range(max_followup_windows):
            win = sdk._dream(
                mode="stale-first",
                max_hops=max_hops,
                budget=budget,
                warm_start=False,
                require_calibration=False,
            )
            followup_passes += 1
            if not win.get("converged", False):
                converged = False
                break
            affected = win.get("affected_claims") or []
            if not affected or float(win.get("coverage", 0.0) or 0.0) >= 1.0:
                drained = True
                break
        if converged and not drained:
            converged = False

    after = inspect_ep_messages(proj)
    if after["dual_positive_edges"] > 0 or after["negative_slot_edges"] > 0:
        converged = False

    return {
        "graph": graph_name,
        "dry_run": False,
        "before": before,
        "cleared_edges": cleared_edges,
        "dream": dream_result,
        "followup_passes": followup_passes,
        "after": after,
        "converged": converged,
    }


def guard_target_graph(graph_name: str, yes: bool = False) -> None:
    """Safety gate: refuse writes on non-test graphs unless ``--yes`` is set."""
    if graph_name.startswith("tortoise_test_") or graph_name.startswith("test_"):
        return
    if yes:
        return
    print(
        f"\n⚠️  Target graph is '{graph_name}' — NOT a test graph.\n"
        "    --apply clears persisted EP edge messages (msg_alpha/msg_beta/\n"
        "    back_msg_alpha/back_msg_beta) and runs a cold full dream pass to\n"
        "    recompute v3.47 Tilted-Beta beliefs.\n"
        "    Re-run with --apply --yes to confirm, or omit --apply for dry-run.",
        file=sys.stderr,
    )
    sys.exit(1)


def _iter_org_graphs() -> list[dict[str, Any]]:
    """Enumerate every active graph across all non-deleted orgs.

    Returns ``[{org_id, graph_id, graph_name, kind}]`` with ``graph_name``
    ready for ``TortoiseSDK(graph_name=...)`` (handles both default graphs and
    custom/promoted ``org_<id>_g_<gid>`` graphs) and ``graph_id`` carrying the
    stable graph id for ``sdk._bind_record_tenant(org_id, graph_id)``.

    Fails closed when Supabase control-plane is enabled and either fails or
    returns an incomplete page walk — never silently falls back to an empty
    registry on a Supabase-hosted deployment.
    """
    from tortoise.supabase_control import (
        get_control_plane,
        graph_metadata,
        is_supabase_enabled,
    )

    seen: set[str] = set()
    targets: list[dict[str, Any]] = []

    if is_supabase_enabled():
        cp = get_control_plane()
        rows, complete = cp.query_all(
            "organizations",
            select=["id", "graph_name"],
            filters=[("deleted_at", "is", None)],
        )
        if not complete:
            raise RuntimeError(
                "Supabase organizations enumeration was incomplete — refusing partial rollout"
            )
        for org_row in rows:
            oid = org_row.get("id")
            if not oid:
                continue
            graphs = graph_metadata(cp, oid)
            if not graphs and org_row.get("graph_name"):
                graphs = [
                    {
                        "graph_id": "default",
                        "stable_id": None,
                        "namespace": org_row["graph_name"],
                        "kind": "default",
                    }
                ]
            for gr in graphs:
                gname = gr.get("namespace")
                if not gname or gname in seen:
                    continue
                seen.add(gname)
                stable = gr.get("stable_id") or gr.get("graph_id")
                if stable == "default":
                    stable = None
                targets.append(
                    {
                        "org_id": oid,
                        "graph_id": stable,
                        "graph_name": gname,
                        "kind": gr.get("kind") or "default",
                    }
                )
        return targets

    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK()
    try:
        reg = sdk._get_registry()
        team_rows = reg.ro_query(
            "MATCH (t:Team) WHERE t.deleted_at IS NULL RETURN t.id, t.graph_name"
        ).result_set
        for row in team_rows:
            if not row or not row[0]:
                continue
            oid = row[0]
            default_gname = row[1] if len(row) > 1 and row[1] else f"org_{oid}"
            graph_rows = reg.ro_query(
                "MATCH (g:Graph {org_id: $oid}) "
                "WHERE coalesce(g.status, 'active') <> 'deleted' "
                "RETURN g.id, g.namespace, g.kind",
                params={"oid": oid},
            ).result_set
            if graph_rows:
                for gr in graph_rows:
                    gid = gr[0] if len(gr) > 0 else None
                    gname = (gr[1] if len(gr) > 1 and gr[1] else None) or default_gname
                    kind = (gr[2] if len(gr) > 2 and gr[2] else None) or "custom"
                    if gname in seen:
                        continue
                    seen.add(gname)
                    targets.append(
                        {
                            "org_id": oid,
                            "graph_id": gid,
                            "graph_name": gname,
                            "kind": kind,
                        }
                    )
            elif default_gname not in seen:
                seen.add(default_gname)
                targets.append(
                    {
                        "org_id": oid,
                        "graph_id": None,
                        "graph_name": default_gname,
                        "kind": "default",
                    }
                )
        return targets
    finally:
        sdk.close()


def _iter_orgs() -> list[dict[str, Any]]:
    """Back-compatible wrapper returning active org graph entries."""
    return _iter_org_graphs()


def _format_report(report: dict[str, Any]) -> str:
    mode = "DRY-RUN" if report["dry_run"] else "APPLY"
    b = report["before"]
    a = report["after"]
    lines = [
        f"[{mode}] graph={report['graph']} converged={report['converged']}",
        (
            f"  before: ep_edges={b['total_ep_edges']} "
            f"with_messages={b['edges_with_messages']} "
            f"dual_positive={b['dual_positive_edges']} "
            f"negative_slots={b['negative_slot_edges']} "
            f"live_operators={b['live_operators']}"
        ),
    ]
    if not report["dry_run"]:
        dream = report.get("dream") or {}
        lines.append(
            f"  cleared_edges={report['cleared_edges']} "
            f"batches={dream.get('batches')} "
            f"total_affected={dream.get('total_affected')} "
            f"scanned_count={dream.get('scanned_count')} "
            f"coverage={dream.get('coverage')} "
            f"followup_passes={report['followup_passes']}"
        )
        lines.append(
            f"  after:  ep_edges={a['total_ep_edges']} "
            f"with_messages={a['edges_with_messages']} "
            f"dual_positive={a['dual_positive_edges']} "
            f"negative_slots={a['negative_slot_edges']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="#16545: clear pre-v3.47 persisted EP edge messages and run cold full dream"
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="execute edge-message clear + full cold dream (default is read-only DRY-RUN)",
    )
    ap.add_argument(
        "--yes",
        action="store_true",
        help="confirm writes on non-test graphs (required alongside --apply)",
    )
    ap.add_argument(
        "--uri",
        default=(
            os.environ.get("TORTOISE_DB_URI")
            or os.environ.get("FALKORDB_CLOUD_URI")
            or DEFAULT_URI
        ),
        help="target FalkorDB URI (defaults to TORTOISE_DB_URI, else FALKORDB_CLOUD_URI)",
    )
    ap.add_argument(
        "--db-path",
        default=None,
        help="optional local embedded FalkorDBLite .db file path (overrides --uri)",
    )
    ap.add_argument(
        "--namespace",
        default=None,
        help="optional single org/namespace to target",
    )
    ap.add_argument(
        "--graph-name",
        default=None,
        help="optional verbatim FalkorDB graph name (e.g. org_<id>_g_<gid>)",
    )
    ap.add_argument(
        "--all-orgs",
        action="store_true",
        help="enumerate and process every active graph across all non-deleted hosted orgs",
    )
    ap.add_argument(
        "--limit",
        type=int,
        default=0,
        help="with --all-orgs, process only the first N graphs",
    )
    ap.add_argument(
        "--max-hops",
        type=int,
        default=2,
        help="EP BFS hop bound passed to dream(mode='full') (default: 2)",
    )
    ap.add_argument(
        "--budget",
        type=int,
        default=None,
        help="optional explicit operator budget for full dream pass",
    )
    ap.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="print JSON summary to stdout (human logs go to stderr)",
    )
    args = ap.parse_args(argv)

    target_flags = sum(bool(x) for x in (args.all_orgs, args.namespace, args.graph_name))
    if target_flags > 1:
        ap.error("--all-orgs, --namespace, and --graph-name are mutually exclusive")
    if args.all_orgs and args.db_path:
        ap.error("--all-orgs and --db-path are mutually exclusive")

    if not args.db_path:
        os.environ["TORTOISE_DB_URI"] = args.uri
    from tortoise.config import _resolve_event_log_path
    from tortoise.sdk import TortoiseSDK

    log_stream = sys.stderr if args.json_output else sys.stdout
    dry_run = not args.apply

    targets: list[dict[str, Any]]
    if args.all_orgs:
        targets = _iter_org_graphs()
        if args.limit > 0:
            targets = targets[: args.limit]
        if not targets:
            print("No active org graphs found — nothing to roll out.", file=log_stream)
            if args.json_output:
                print(json.dumps({"dry_run": dry_run, "reports": [], "ok": True}))
            return 0
    elif args.graph_name:
        targets = [{"org_id": None, "graph_id": None, "graph_name": args.graph_name}]
    else:
        targets = [{"org_id": None, "graph_id": None, "namespace": args.namespace}]

    reports: list[dict[str, Any]] = []
    all_ok = True

    for spec in targets:
        ns = spec.get("namespace")
        gname = spec.get("graph_name")
        org_id = spec.get("org_id")
        graph_id = spec.get("graph_id")
        sdk_kwargs: dict[str, Any] = {}
        if gname:
            sdk_kwargs["graph_name"] = gname
        elif ns:
            sdk_kwargs["namespace"] = ns
        if args.db_path:
            sdk_kwargs["db_path"] = args.db_path
        else:
            event_log_path = _resolve_event_log_path(namespace=ns, graph_name=gname)
            if event_log_path:
                sdk_kwargs["event_log_path"] = event_log_path
        sdk = TortoiseSDK(**sdk_kwargs)
        try:
            if org_id and graph_id:
                sdk._bind_record_tenant(org_id, graph_id)
            proj = sdk._get_proj()
            target_graph = getattr(getattr(proj, "g", None), "name", "<unknown>")
            if not dry_run:
                guard_target_graph(target_graph, yes=args.yes)
            report = rollout_v347_ep_messages(
                sdk,
                dry_run=dry_run,
                max_hops=args.max_hops,
                budget=args.budget,
            )
            if org_id:
                report["org_id"] = org_id
            if graph_id:
                report["graph_id"] = graph_id
            if ns:
                report["namespace"] = ns
            reports.append(report)
            print(_format_report(report), file=log_stream, flush=True)
            if not report["converged"]:
                all_ok = False
        except Exception as exc:
            all_ok = False
            err_report = {
                "org_id": org_id,
                "graph_id": graph_id,
                "graph": gname or ns,
                "dry_run": dry_run,
                "error": f"{type(exc).__name__}: {exc}",
                "converged": False,
            }
            reports.append(err_report)
            print(
                f"[ERROR] target={gname or ns!r}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        finally:
            sdk.close()

    if args.json_output:
        print(json.dumps({"dry_run": dry_run, "reports": reports, "ok": all_ok}))
    elif dry_run:
        print(
            "\nDry-run complete — re-run with --apply --yes to clear edge "
            "messages and re-dream.",
            file=log_stream,
        )

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
