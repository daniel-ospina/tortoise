#!/usr/bin/env python3
"""#1908 — one-time backfill: delete pre-#1880 invite-{iid} ghost memberships.

Registry invites mint a fake `Membership(user_id='invite-{iid}')` row so
list_members can show the 'invited' placeholder. #1880 wired deletion into
accept/rescind/decline; the EXPIRY path and everything created before the
#1880 deploy were left behind — a consumed/expired/revoked invite keeps its
ghost row forever.

This sweep deletes `invite-*` Membership rows whose backing Invitation node
is TERMINAL:
  - consumed   (accepted_at set / status='accepted')
  - expired    (expires_at past / status='expired')
  - revoked    (status='revoked')
  - orphaned   (no Invitation node exists)
Rows backing a still-pending, unexpired invite are KEPT (the legit
'invited' placeholder). Supabase mode REFUSES (exit 0) and opens nothing: the
fake rows are registry-only so there is nothing to sweep there, and OPENING the
registry namespace would auto-create `registry_control_plane` — the graph the
#669 flip deliberately deleted (see `_supabase_lane_refusal`).

Idempotent — re-running finds nothing. `--dry-run` reports without writing.

Usage:
    uv run python graph-scripts/backfill_invite_ghost_members.py [--dry-run] [--yes] [--uri URI]

Defaults to TORTOISE_DB_URI env var (or docker://:falkordb@localhost:6379/tortoise).
Test safety: the guard runs on the graph the sweep ACTUALLY writes (the
SDK-resolved registry graph), never on the URI path — so a test-prefixed
`--uri` never auto-approves a write to the shared registry graph, and `--yes`
is required for a real run (#5188). #5233: the guard runs on the SDK's
NAME-ONLY derivation (`_registry_graph_name()`) BEFORE the graph is opened, so
a REFUSED run creates nothing — opening first materialized both
`registry_tortoise` and `registry_control_plane`
(docs/ops/669-post-flip-verification.md).
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"graph-scripts/backfill_invite_ghost_members.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python graph-scripts/backfill_invite_ghost_members.py`"
    )

import argparse
import os

# Allow running from worktree root or graph-scripts/ dir
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

DEFAULT_URI = "docker://:falkordb@localhost:6379/tortoise"


def _supabase_lane_refusal() -> str | None:
    """The #669 resurrection guard, same as clear_max_sessions_4010.py: a
    Supabase-mode control plane has NO registry graph — `registry_control_plane`
    is the graph the flip DELETED, and opening it would auto-create it and then
    report "0 rows — graph is clean" about the graph it just created. #5233:
    the #4010 script carried this refusal and this one did not; the asymmetry
    was not deliberate (Supabase has no registry Membership placeholders).
    """
    try:
        from tortoise.supabase_control import registry_lane_refusal
    except Exception as exc:  # pragma: no cover - exercised via monkeypatch
        return ("control plane mode could not be determined "
                f"({type(exc).__name__}: {exc}) — refusing to open the "
                "registry graph. Re-run once tortoise.supabase_control "
                "imports.")
    return registry_lane_refusal(
        "invite ghost rows are registry-only")


def test_guard(graph_name: str, yes: bool = False) -> None:
    """Safety gate: must be given the graph the sweep ACTUALLY writes.

    The key difference here — and the reason this guard takes the RESOLVED
    name, NOT the URI path — is that `TortoiseSDK(namespace="registry")`
    resolves to `<ns>_control_plane` (`registry_control_plane`) whatever the
    URI path says. Gating on the URI path auto-approves a run whose path
    merely LOOKS test-prefixed while the write lands on the shared registry
    graph (#5188). Because that resolved name is never test-prefixed on the
    no-`path=` CLI path this script uses, a real write must always pass
    `--yes`.
    """
    if graph_name.startswith("tortoise_test_") or graph_name.startswith("test_"):
        print(f"✅ Test graph detected ({graph_name}) — proceeding")
        return
    if yes:
        print(f"⚠️  Production graph ({graph_name}) — --yes flag set, proceeding")
        return
    print(f"\n⚠️  Target graph is '{graph_name}' — NOT a test graph.")
    print("    This script DELETES ghost invite-* Membership rows whose")
    print("    Invitation is consumed/expired/revoked/orphaned.")
    print("    Run with --yes to confirm, or use a test-prefixed graph.")
    sys.exit(1)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="#1908: Backfill sweep for invite-{iid} ghost memberships")
    ap.add_argument("--dry-run", action="store_true",
                    help="report only, no writes")
    ap.add_argument("--yes", action="store_true",
                    help="skip confirmation (required for non-test graphs)")
    ap.add_argument("--uri", default=os.environ.get("TORTOISE_DB_URI", DEFAULT_URI))
    args = ap.parse_args()

    # The #669 resurrection guard runs BEFORE any connection: opening the
    # registry namespace in Supabase mode would create the graph the flip
    # deleted.
    refusal = _supabase_lane_refusal()
    if refusal is not None:
        print(f"⛔ {refusal}")
        return 0

    # Connect through the SDK (registry namespace) so the sweep shares the
    # exact registry graph + namespace logic as the invite endpoints — and so
    # the printed registry name comes from that SAME derivation. #3634: do
    # not re-derive it here; a second copy drifts from sdk._get_registry.
    os.environ["TORTOISE_DB_URI"] = args.uri
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(namespace="registry")
    try:
        # #5233: the guard runs on the NAME-ONLY derivation, BEFORE anything is
        # opened. `_get_registry()` materializes `registry_tortoise` (via
        # `_get_proj`) and `registry_control_plane` (via
        # `_ensure_registry_indexes`), so gating after it made "the guard
        # refused" and "nothing happened" different statements.
        target = sdk._registry_graph_name()
        # The URI path never names this graph — `TortoiseSDK(namespace="registry")`
        # derives the registry name from the NAMESPACE, not from the URI path.
        # #5188: gate on the RESOLVED name, never the URI path — a test-prefixed
        # `--uri` used to auto-approve a sweep of the shared registry graph.
        test_guard(target, args.yes)
        reg = sdk._get_registry()
        if reg.name != target:
            # The operator consented to `target`; the SDK opened another graph.
            # Never sweep a graph the guard did not approve (#5188's contract).
            print(f"⛔ refusing to sweep: the guard approved '{target}' but the "
                  f"SDK resolved '{reg.name}'.")
            return 1
        print(f"Registry graph (SDK-resolved): {target}")
        result = sdk._sweep_invite_ghost_memberships(dry_run=args.dry_run)
    finally:
        sdk.close()

    mode = "DRY-RUN" if args.dry_run else "SWEEP"
    print(f"[{mode}] invite-* membership rows found:    {result['found']}")
    print(f"[{mode}] terminal-state ghosts (deletable): {result['ghosts']}")
    print(f"[{mode}] rows deleted:                      {result['deleted']}")
    if args.dry_run:
        print("\nDry-run complete — re-run without --dry-run to delete.")
    elif result["ghosts"] == 0:
        print("\nNo ghosts — graph is clean (idempotent sweep, safe to re-run).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
