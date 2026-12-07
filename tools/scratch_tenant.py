#!/usr/bin/env python3
"""scratch-tenant — a sanctioned DISPOSABLE tenant for exercising the write path (#15492).

WHY THIS EXISTS (measured, 2026-12-06/07)
------------------------------------------
`#15446` found synthetic `det-*`/`ctrl-*` claims inside the DOGFOOD tenant's live graph. The writer
was not a suite — it was an ad-hoc probe run outside pytest:

    python (inline) → POST https://api.premiselabs.co/v1/sessions
                       Authorization: Bearer $TORTOISE_API_KEY     <- the box's ambient credential

The pytest path was already isolated. The probe path was not, and it could not be: the box's ambient
credential IS the tenant's credential, so every process a lane starts inherits the ability to append
to a customer's memory, and nothing distinguishes "this is an experiment" from "this is the product"
at the moment of the call. Measured on this box (2026-12-07): the store in `~/.tortoise/
credentials.json` is a graph-scoped key bound to the production graph — a READ of
`/v1/sessions/ctrl-Kubernetes-a-1796573569` with it returns `200`, i.e. it addresses the tenant's
graph, and `GET /v1/team` answers `403 GRAPH_SCOPED_TEAM_SURFACE`.

The owner's ruling is that enforcement machinery in service of cleanliness is bloat — the right shape
is that the production credential is NOT the credential a lane reaches for. That leaves one thing
missing, and it is this file: a DESTINATION. A lane that wants to exercise the write path had no
sanctioned target, so "reuse the prod key" was the path of least resistance. This tool makes the
disposable target the EASIER path:

    uv run python tools/scratch_tenant.py init                 # mint a throwaway tenant (once)
    uv run python tools/scratch_tenant.py run -- python my_probe.py
    uv run python tools/scratch_tenant.py status               # what credential is in force here
    uv run python tools/scratch_tenant.py down                 # remove the local credential

WHY A SEPARATE TENANT AND NOT A FLAG
------------------------------------
Three shapes were on the table (`#15492`): a `TORTOISE_ALLOW_PROD_WRITE=1`-style gate; a per-write
"is this target disposable?" assertion; or a separate target + credential. The first two lose on
evidence, not on taste:

* The observed writer was **raw HTTP with a bearer token taken from the environment**. No client code
  was in the path, so a client-side flag polices only the callers that already behave — `curl` walks
  past it. Enforcing it *server*-side would be a new gate on the write path, which is exactly the
  machinery the ruling refuses.
* "Is this target disposable?" cannot be answered where the write happens: `POST /v1/sessions`
  carries no graph selector at all — **the credential decides the tenant** (verified on the request
  model, `SessionRequest`, and in the handler). The question is therefore about the CREDENTIAL, which
  is what this tool changes.
* The server already enforces the difference, with no new machinery: every write door calls
  `_require_scope(org, "graphs:write", …)`, and a graph-bound key writing another graph is refused
  with `GRAPH_SCOPED_KEY_CROSS_GRAPH`. So a credential that is not the tenant's simply cannot write
  the tenant's memory. **A scope is not a gate** — there is nothing to police, and nothing to bypass.

WHY THE STORE IS `./.tortoise`
------------------------------
`tortoise/mcp_client.py::resolve_connection` reads, in order: the environment
(`TORTOISE_API_KEY` / `TORTOISE_MCP_API_KEY`), then the PROJECT-LOCAL `./.tortoise`, then the global
`~/.tortoise/credentials.json`. The project-local slot is therefore the one place a credential can be
planted per-lane, per-worktree, without touching the box's identity — and it is gitignored, so it
cannot be committed. What it cannot do is win against the environment, which is why `run` exists: it
runs the child with the ambient names REMOVED, so the scratch credential is the only one resolvable.
That is a deliberate act by the lane, not a default — which is the whole point of "not ambient".

WHAT THIS TOOL REFUSES
----------------------
`run` refuses when the credential it would put in force is the PRODUCTION one — the project-local
store carrying the same `org_id` as the ambient resolution. Naming the tenant's own credential a
disposable target is the failure this file exists to prevent (`#15446`), and it is cheap to check
once, at the entry point, rather than per write. It is not a gate on the write path: it decides
whether `run` may claim "this is a disposable target", and nothing else.

WHAT IT DOES NOT DO
-------------------
It does not change the box's ambient credential, and it cannot: replacing it with a read-scoped one
needs `keys:manage`, which a graph-scoped key does not hold (measured: `GET /v1/team` → `403`). That
half is a provisioning act with a `keys:manage` credential — `#15492`'s escalation, not this tool's.

It also does not delete the tenant's data on `down`: `down --delete-org` does, through the tenant's
OWN full-access credential (`DELETE /v1/organizations/{org_id}`, status 202), and `down` alone leaves
the tenant alive with its key removed from this checkout.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.12+-only construct would otherwise fail first, and it would fail with a
# traceback instead of this message. The gate that enforces this shape is
# tests/test_entry_point_python_guard.py, not a style rule.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/scratch_tenant.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/scratch_tenant.py`"
    )

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_API_URL = "https://api.premiselabs.co"

#: The names a client resolves a credential from, in the order `mcp_client` tries them. `run` removes
#: every one of them from the child, because a single surviving name shadows `./.tortoise` — an
#: exported key that silently wins is the ambience this tool exists to break.
AMBIENT_KEY_NAMES = ("TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY")
AMBIENT_URL_NAMES = ("TORTOISE_API_URL", "TORTOISE_MCP_URL")

#: The project-local store (`mcp_client._credential_paths`, vetted there as repo-controlled).
SCRATCH_STORE = Path(".tortoise")

#: Marks a store as planted by THIS tool. `run` requires it, because the org comparison cannot see an
#: env-sourced ambient credential — a hand-copied production key carries no `minted_by`.
MINT_MARKER = "tools/scratch_tenant.py"

#: Where `signup` writes when HOME is redirected — the isolated mint's only output.
ISOLATED_STORE = Path(".tortoise") / "credentials.json"


class Refused(Exception):
    """A refusal the operator can act on — never a traceback."""


def _repo_root() -> Path:
    return Path.cwd()


def read_store(path: Path) -> dict | None:
    """One store, or None. Never raises: an unreadable store is absent, not a crash."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ambient_identity() -> dict | None:
    """The credential a child process would resolve WITHOUT this tool — env, then the global store.

    Deliberately not `mcp_client.resolve_connection()`: that function already prefers `./.tortoise`
    (the scratch store), so it cannot answer "what is ambient here". The question this answers is
    "what would a lane's `python -c` have used before `init`", which is env-then-global only.
    """
    for name in AMBIENT_KEY_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return {"api_key": value, "api_url": os.environ.get("TORTOISE_API_URL") or None,
                    "source": name}
    return read_store(Path.home() / ".tortoise" / "credentials.json")


def scratch_store() -> dict | None:
    return read_store(_repo_root() / SCRATCH_STORE)


def _redact(value: object) -> str:
    text = str(value or "")
    if not text:
        return "<none>"
    return f"{text[:7]}…({len(text)} chars)"


def _mint(argv: list[str]) -> int:
    """Run the product's own signup producer in an ISOLATED HOME, then plant its store here.

    ⛔ The producer is `tortoise signup` — not a re-implementation. A second producer for the same
    mint is the duplication `#3713` is about, and it would drift from the idempotency rules (#1708)
    the verb already carries.

    The isolated HOME matters for two reasons: the mint writes `~/.tortoise/credentials.json`, and a
    shared HOME would therefore overwrite THE BOX'S OWN CREDENTIAL with the throwaway one. The
    scrubbed environment matters for the same class of reason in the other direction: `signup`
    validates a stored key before minting, and an inherited production key could make it "reuse" the
    production tenant instead of minting a new one.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in AMBIENT_KEY_NAMES and k not in AMBIENT_URL_NAMES}
    tmp = Path(tempfile.mkdtemp(prefix="tortoise-scratch-"))
    try:
        env["HOME"] = str(tmp)
        env.setdefault("TORTOISE_API_URL", DEFAULT_API_URL)
        cmd = [sys.executable, "-m", "tortoise", "signup", *argv]
        print(f"→ minting a throwaway tenant: {' '.join(cmd[3:])} (isolated HOME={tmp})")
        completed = subprocess.run(cmd, cwd=tmp, env=env, check=False)
        minted = read_store(tmp / ISOLATED_STORE)
        if completed.returncode != 0 or not minted or not minted.get("api_key"):
            raise Refused(
                "the signup producer did not produce a usable credential "
                f"(exit {completed.returncode}). Nothing was written to {SCRATCH_STORE}.")
        return _plant(minted)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _plant(minted: dict) -> int:
    """Write the minted credential into the project-local store, refusing the production one."""
    ambient = ambient_identity() or {}
    if ambient.get("org_id") and minted.get("org_id") == ambient.get("org_id"):
        raise Refused(
            "the minted credential belongs to the SAME team as this box's ambient credential "
            f"(org_id {minted.get('org_id')}). A production credential is not a disposable target — "
            "nothing was written. Re-run with --force to mint a fresh team.")
    target = _repo_root() / SCRATCH_STORE
    target.write_text(json.dumps({
        # `minted_by` is what `run` requires: the store must be one THIS tool planted. The org
        # comparison below cannot see an env-sourced ambient credential (an env key carries no
        # org metadata), so without this a hand-copied production key in `./.tortoise` would pass.
        "minted_by": MINT_MARKER,
        "api_key": minted["api_key"],
        "api_url": (minted.get("api_url") or DEFAULT_API_URL).rstrip("/"),
        "org_id": minted.get("org_id"),
        "org_name": minted.get("org_name"),
        "device_id": minted.get("device_id"),
        "signup_token": minted.get("signup_token"),
    }, indent=2))
    target.chmod(0o600)
    print(f"✔ disposable tenant planted at {target} (org {minted.get('org_name') or minted.get('org_id')})")
    print("  The key is shown once and is stored only here. Exercise the write path with:")
    print("    uv run python tools/scratch_tenant.py run -- python your_probe.py")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    existing = scratch_store()
    if existing and existing.get("api_key") and not args.force:
        print(f"✔ a scratch credential is already planted at {_repo_root() / SCRATCH_STORE} "
              f"(org {existing.get('org_name') or existing.get('org_id')}) — reuse it, or pass "
              "--force to mint a new tenant.")
        return 0
    return _mint(["--force"])


def cmd_status(args: argparse.Namespace) -> int:
    ambient = ambient_identity() or {}
    scratch = scratch_store() or {}
    print("ambient (what a bare `python -c` on this box resolves):")
    print(f"  key    {_redact(ambient.get('api_key'))}  via {ambient.get('source') or '~/.tortoise/credentials.json'}")
    print(f"  org    {ambient.get('org_name') or ambient.get('org_id') or '<unknown>'}")
    print(f"  url    {ambient.get('api_url') or '<default>'}")
    print(f"scratch target ({_repo_root() / SCRATCH_STORE}):")
    if not scratch.get("api_key"):
        print("  absent — run `init` to mint a disposable tenant")
        return 0
    print(f"  key    {_redact(scratch.get('api_key'))}")
    print(f"  org    {scratch.get('org_name') or scratch.get('org_id') or '<unknown>'}")
    print(f"  url    {scratch.get('api_url') or '<default>'}")
    same = bool(ambient.get("org_id")) and ambient.get("org_id") == scratch.get("org_id")
    print(f"  isolated from the ambient tenant: {'NO — this IS the ambient tenant' if same else 'yes'}")
    print("  in force only under `run` — the environment shadows this store otherwise "
          "(that is what `run` removes).")
    return 0


def _guard_scratch_is_disposable() -> dict:
    scratch = scratch_store() or {}
    if not scratch.get("api_key"):
        raise Refused(
            f"no scratch credential at {_repo_root() / SCRATCH_STORE} — run `init` first. "
            "Refusing to run against the ambient credential: that is the production tenant, and "
            "reusing it for an experiment is the path #15446 closed.")
    if scratch.get("minted_by") != MINT_MARKER:
        raise Refused(
            f"the store at {SCRATCH_STORE} was not planted by this tool (no `minted_by` marker) — "
            "it is a credential someone copied here, and `run` will not call it a disposable target. "
            "Run `init` to mint a throwaway tenant.")
    ambient = ambient_identity() or {}
    if ambient.get("org_id") and ambient.get("org_id") == scratch.get("org_id"):
        raise Refused(
            f"the store at {SCRATCH_STORE} carries the SAME team as the ambient credential "
            f"(org_id {scratch.get('org_id')}). It is not a disposable target — refusing. "
            "Run `init --force` to mint a throwaway tenant.")
    return scratch


def cmd_run(args: argparse.Namespace) -> int:
    scratch = _guard_scratch_is_disposable()
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise Refused("nothing to run — usage: `run -- <command> [args…]`")
    env = {k: v for k, v in os.environ.items()
           if k not in AMBIENT_KEY_NAMES and k not in AMBIENT_URL_NAMES}
    # No credential is passed in the environment: the store carries both halves, and re-exporting
    # the key would recreate the ambience this tool removes.
    print(f"→ running against the disposable tenant "
          f"({scratch.get('org_name') or scratch.get('org_id')}) with the ambient credential names "
          f"removed: {' '.join(command)}", file=sys.stderr)
    return subprocess.run(command, cwd=_repo_root(), env=env, check=False).returncode


def cmd_down(args: argparse.Namespace) -> int:
    target = _repo_root() / SCRATCH_STORE
    store = read_store(target) or {}
    if not store.get("api_key"):
        print(f"nothing to remove — no credential at {target}")
        return 0
    if args.delete_org:
        org_id = store.get("org_id")
        if not org_id:
            raise Refused("the store records no org_id — cannot delete the tenant")
        url = f"{(store.get('api_url') or DEFAULT_API_URL).rstrip('/')}/v1/organizations/{org_id}"
        req = urllib.request.Request(
            url, method="DELETE",
            headers={"Authorization": f"Bearer {store['api_key']}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                print(f"✔ tenant deletion accepted (HTTP {resp.status}) — {url}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:200] if exc.fp else ""
            raise Refused(f"tenant deletion refused (HTTP {exc.code}): {body}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise Refused(f"tenant deletion could not be requested: {exc}") from exc
    target.unlink()
    print(f"✔ removed {target} (the tenant itself is untouched; pass --delete-org to delete it)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scratch_tenant",
        description="A sanctioned disposable tenant for exercising the hosted write path (#15492).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init_p = sub.add_parser("init", help="mint a throwaway tenant and plant it at ./.tortoise")
    init_p.add_argument("--force", action="store_true",
                        help="mint a NEW tenant even if a scratch credential is already planted")
    init_p.set_defaults(func=cmd_init)

    status_p = sub.add_parser("status", help="show the ambient credential vs the scratch target")
    status_p.set_defaults(func=cmd_status)

    run_p = sub.add_parser("run", help="run a command against the disposable tenant")
    run_p.add_argument("command", nargs=argparse.REMAINDER,
                       help="-- <command> [args…]")
    run_p.set_defaults(func=cmd_run)

    down_p = sub.add_parser("down", help="remove the local scratch credential")
    down_p.add_argument("--delete-org", action="store_true",
                        help="also delete the throwaway tenant (DELETE /v1/organizations/{id})")
    down_p.set_defaults(func=cmd_down)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Refused as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
