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
runs the child with the ambient names REMOVED, so the scratch credential is the one every ENV-FIRST
resolver picks (`mcp_client.resolve_connection`, and `tortoise/__main__.py::_resolve_config_path` with
`include_env=True`) — which is every surface a write probe uses.

⛔ Scope, because "the credential in force" is not one question. The surfaces that exclude BOTH the
environment and `./.tortoise` — the session-start hosted digest and the per-turn volunteer reflex
(`include_env=False, global_only=True`, `#2369` D1.2, so a repo-controlled store cannot re-aim a
transmitted prompt) — keep reading `~/.tortoise/credentials.json` under `run`, by design; neither
writes memory. The capture/upload verbs (`session capture|drain|import`, …) exclude only
`./.tortoise`, so they DO follow `run`'s environment key. That is a deliberate act by the lane, not a
default — which is the whole point of "not ambient".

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

It also does not delete the tenant on `down`: there is no key-authenticated org delete to call.
`DELETE /v1/organizations/{org_id}` depends on a signed-in SESSION (`get_current_user`), so a `tt_`
bearer answers `401 Invalid session token` — an unreachable destructive verb is worse than none, so
`down` removes the local credential and the throwaway tenant is simply abandoned.

The `minted_by` marker is one of three checks, never provenance on its own: a self-declared literal
cannot prove anything, and an env-sourced ambient key carries no team to compare against. What closes
the realistic path is that `init` plants a key this box has never seen, and `run` compares keys.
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
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

#: ⛔ THESE ARE THE PRODUCT'S NAMES, IMPORTED RATHER THAN RE-TYPED for the reason stated below at
#: `_ENV_KEY_NAMES`: a copy drifts silently, and drift here is a door left open — the record stores
#: (`RECORD_*`) and the mirror bucket (`_MIRROR_REQUIRED`) are destinations a child would otherwise
#: inherit. This is exactly how the asymmetry this scrub closes was introduced (the SCRATCH sibling
#: was listed, the PRIMARY was not).
#: ⚠️ `tortoise/selfhost.py`'s `_OFF_BOX_TARGET_ENVS` is the one set that is copied instead of
#: imported, and the reason is NOT that importing it is always impossible — it is CONDITIONAL, and
#: the condition holds on the very box this tool runs on: importing `selfhost.py` boots the app
#: (`tortoise/auth` runs at import and RAISES there when a hosted key is set with no
#: `TORTOISE_SECRET_PEPPER` — the fleet-box shape), and where it does import it drags in the embedded
#: FalkorDB and off-box-backup boot warnings. Either way it is a dependency a credential helper
#: should not take. So
#: its five names are copied below with a source-level drift test instead.
from tortoise.backup_config import _MIRROR_REQUIRED

# ⛔ THE KEY NAMES ARE DERIVED, never re-listed. `resolve_connection` iterates
# `mcp_client._ENV_KEY_NAMES`, so a copy here is the fail-open #5200 grew once already: a third name
# added upstream would be inherited by the child under `run` — a surviving ambient name shadows the
# disposable store — and would resolve the PRODUCTION key, defeating the one property this tool
# exists for. `mcp_selfcheck` derives its tuple for the same reason ("importing the tuple makes the
# drift impossible rather than asserted").
from tortoise.mcp_client import _ENV_KEY_NAMES as _CLIENT_KEY_NAMES
from tortoise.record_backup import RECORD_BACKUP_DSN_ENV
from tortoise.record_writer import RECORD_DSN_ENV
from tortoise.supabase_control import _SERVICE_KEY_ENV

DEFAULT_API_URL = "https://api.premiselabs.co"

#: The names a client resolves a credential from, in the order `mcp_client` tries them. `run` removes
#: every one of them from the child, because a single surviving name shadows `./.tortoise` — an
#: exported key that silently wins is the ambience this tool exists to break.
AMBIENT_KEY_NAMES: tuple[str, ...] = tuple(_CLIENT_KEY_NAMES)
AMBIENT_URL_NAMES = ("TORTOISE_API_URL", "TORTOISE_MCP_URL")

#: ⛔ The credential names are not the only door to a REAL graph. `#15429`'s review measured that a
#: child of `run` still inherited `TORTOISE_DB_URI`, `TORTOISE_DB_PATH` and
#: `TORTOISE_RECORD_SCRATCH_DSN` — so an experiment that constructs a `TortoiseSDK()` directly wrote
#: whatever graph the ambient DSN named, which is the "production write credential, ambient" failure
#: one door over from the one this tool exists to close. Removed for the same reason as the keys; a
#: lane that genuinely wants the local graph states it explicitly (`run -- env TORTOISE_DB_URI=… …`),
#: which makes the destination a stated choice instead of an inheritance.
#:
#: ⛔ AND THE WHOLE DOOR, not the one the review happened to name: the record writer
#: (`RECORD_DSN_ENV`), its backup (`RECORD_BACKUP_DSN_ENV`) and the audit log (`TORTOISE_AUDIT_DSN`,
#: a literal in `tortoise/audit_events.py` — the module exposes no constant) are Postgres
#: destinations in exactly the same sense, and scrubbing the SCRATCH sibling while INHERITING the
#: primary would have been the asymmetry that reads as deliberate scope and is not.
#:
#: ⛔ AND THE LEGACY GRAPH TRIO, which is a SECOND graph address the same review missed. Scrubbing
#: `TORTOISE_DB_URI` is not enough on a box configured from this repo's own `.env.example`: when it
#: is absent, `tortoise/__main__.py` honours `FALKORDB_HOST` / `FALKORDB_PORT` /
#: `FALKORDB_PASSWORD` as a `docker://` target (documented in `.env.example` — commented out by
#: default since #15905 — and still probed by
#: `doctor`), so `tortoise init` / `tortoise index` in the child would write the REAL graph while the
#: banner said the graph names were removed. Scrubbing the modern name and INHERITING its legacy
#: fallback is the same asymmetry as the SCRATCH/primary split above, one level down.
AMBIENT_GRAPH_NAMES = (
    "TORTOISE_DB_URI",
    "TORTOISE_DB_PATH",
    "TORTOISE_RECORD_SCRATCH_DSN",
    RECORD_DSN_ENV,
    RECORD_BACKUP_DSN_ENV,
    "TORTOISE_AUDIT_DSN",
    # `tortoise/__main__.py`'s legacy trio, honoured as a graph address when the URI above is unset.
    "FALKORDB_HOST",
    "FALKORDB_PORT",
    "FALKORDB_PASSWORD",
)

#: ⛔ The CONTROL PLANE is the third door, and it reaches FURTHER than either of the others: a
#: service-role Supabase credential mints and revokes API keys and patches org rows
#: (`tortoise/supabase_control.py` — `POST api_keys`, `revoke_api_key`, the org `PATCH`/`POST`),
#: so an inherited one lets a child mint a key for the PRODUCTION org. Imported, not re-typed, for
#: the same drift reason as the record names. `SUPABASE_ANON_KEY` is deliberately NOT here, and the
#: reason is NOT that it is safe to leak: it is not, by construct, the thing this scrub exists to
#: withhold. It grants nothing beyond what the anon client already may do (only Row Level Security
#: bounds it), so an experiment inheriting one cannot address this tenant's data on its own.
#: Scrubbing it would close nothing here while breaking a child that legitimately loads the
#: public config once the URL is restored by a stated choice. ⚠️ Do NOT read the `SUPABASE_URL` scrub
#: above as a fence around the project, and never as "no URL, no backend": `tortoise/session_auth.py`
#: resolves `SUPABASE_URL` with a HARDCODED production default and fetches the project's JWKS from it,
#: so a child with no URL still names this backend through that path (server-side token
#: verification, not a data path — but the address is not withheld, which is the whole claim the scrub
#: makes). (⚠️ Do NOT justify the anon key's inclusion by calling it "the public half every browser
#: holds": that claim is stale in this repo — `tortoise/consent_token.py`
#: records that `#3524` §9 step 4 deleted the only page that ever embedded it and this app does not
#: ship it at all.)
AMBIENT_CONTROL_NAMES: tuple[str, ...] = (*_SERVICE_KEY_ENV, "SUPABASE_URL")

#: ⛔ The OFF-BOX OBJECT STORE is a write destination too, and it is the destructive one:
#: `prune_record_backups` DELETES whole backup artifacts, and `alert_store._write_json` calls
#: `storage.upload(...)` into whatever bucket the ambient credentials open (`tortoise/alert_store.py` —
#: a MODULE-level function there, not a method of `AlertStore`; `R2Storage` is defined in
#: `tortoise/hosted_backup.py`) — both from `R2Storage()`, which reads the environment
#: (`tortoise/alert_channel.py`, `tortoise/record_backup.py`). The mirror half is
#: IMPORTED from the product (`tortoise.backup_config._MIRROR_REQUIRED`), so those four cannot
#: drift. The primary half is copied with a pointer rather than imported because
#: `tortoise/selfhost.py` is the SERVER module: importing it boots the app (fastapi, env reads, the
#: embedded-FalkorDB and off-box-backup boot warnings — all observed) and `tortoise/auth` raises at
#: import when a hosted key is set with no `TORTOISE_SECRET_PEPPER` — so it is not a dependency this
#: helper should take. Drift is closed by a SOURCE-level test instead
#: (`tests/test_scratch_tenant.py`, which reads `_OFF_BOX_TARGET_ENVS` out of the product file).
_OFF_BOX_TARGET_NAMES: tuple[str, ...] = (
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "TORTOISE_BACKUP_KEY",
)
AMBIENT_STORE_NAMES: tuple[str, ...] = (
    *_OFF_BOX_TARGET_NAMES, *_MIRROR_REQUIRED, "R2_MIRROR_ENDPOINT",
)

#: Every name `run`/`init` removes from a child — one tuple, so the scrub sites cannot drift apart.
AMBIENT_NAMES: tuple[str, ...] = (
    *AMBIENT_KEY_NAMES, *AMBIENT_URL_NAMES, *AMBIENT_GRAPH_NAMES, *AMBIENT_CONTROL_NAMES,
    *AMBIENT_STORE_NAMES,
)

#: The project-local store (`mcp_client._credential_paths`, vetted there as repo-controlled).
SCRATCH_STORE = Path(".tortoise")

#: The BOX-shared store path the docs' own recipe names (`export SCRATCH_TENANT_STORE="$HOME/
#: .tortoise-scratch"`, `AGENTS.md`). Read ONLY by `_box_shared_store_notice` — `_store_target()`
#: never falls back to it: the default stays project-local because that is what bounds `down`'s
#: blast radius to one checkout. The notice exists because `SCRATCH_TENANT_STORE` is a PER-SHELL
#: setting and every pi bash tool call is a fresh shell (measured 2026-12-15 on the `cmux` box:
#: `~/keys.env` exports no such name, so the export dies with the call that made it).
BOX_STORE = ".tortoise-scratch"

#: Opt-in override for WHERE the scratch credential lives, so ONE mint can serve a whole box.
#: The default stays the project-local `./.tortoise` — it is what bounds `down`'s blast radius to one
#: checkout — but `_repo_root()` resolves `git rev-parse --show-toplevel`, which in a LINKED WORKTREE
#: is that worktree, so the default needs one mint PER WORKTREE. The signup budget is 2 per IP per
#: 86400 s (`hosted_api.py`'s signup bucket), so a fleet box with more than two fresh checkouts in a
#: day exhausts it and the sanctioned destination becomes unavailable — which is the state that sends
#: a lane back to the ambient credential, i.e. the `#15446` path. Point this at one absolute path
#: (e.g. `~/.tortoise-scratch`) and every checkout on the box shares the mint.
STORE_ENV = "SCRATCH_TENANT_STORE"

#: Marks a store as planted by THIS tool. `run` requires it, because the org comparison cannot see an
#: env-sourced ambient credential — a hand-copied production key carries no `minted_by`.
MINT_MARKER = "tools/scratch_tenant.py"

#: Where `signup` writes when HOME is redirected — the isolated mint's only output.
ISOLATED_STORE = Path(".tortoise") / "credentials.json"


class Refused(Exception):
    """A refusal the operator can act on — never a traceback."""


class PlantFailed(Refused):
    """The mint succeeded but the credential could not be WRITTEN to the checkout.

    Deliberately distinct from `Refused`: this is the one failure that strands a tenant. The isolated
    HOME holds the only copy of its `signup_token` and the mint budget is 2 teams/IP/24h, so `_mint`
    keeps that directory and names it. A same-team `SameTeamRefused` is a DECISION, not a loss —
    there is nothing to recover, and its credential is the box's own production one, which must not
    be left in a temp directory for anyone to pick up.
    """


class SameTeamRefused(Refused):
    """The minted credential belongs to THIS box's own production team — a DECISION, not a loss.

    ⛔ Its OWN class so that only this verdict may discard a mint. `_mint`'s isolated HOME holds the
    only copy of the credential and its `signup_token`, so every other refusal — including one raised
    while this tool resolves the STORE TARGET (which shells out to `git`) — must KEEP it. A bare
    `except Refused` there deleted the mint and then told the operator the directory had held their
    production credential, which it never did.
    """


def _repo_root() -> Path:
    """The CHECKOUT, not the cwd — one scratch store per checkout.

    The MINT budget is per-IP (2 teams/24h), so a per-cwd store invites a second mint from `tools/`;
    the tool therefore resolves the top level and writes there.

    ⛔ The other half, stated because it is a trap: the PRODUCT resolves `Path.cwd()/.tortoise`, so a
    client invoked from a SUBDIRECTORY of the checkout does NOT see this store — it falls through to
    the global `~/.tortoise/credentials.json`. `run` is what makes the disposable key the one in force
    (it passes it in the environment, so the cwd does not matter); `cmd_init`/`cmd_status` name the gap
    whenever the cwd is not the checkout root. The earlier wording claimed the client "still finds it
    because a child runs from the checkout root" — `cmd_run` deliberately KEEPS the caller's cwd, so
    that was false.
    """
    try:
        completed = subprocess.run(
            ["git", "-C", str(Path.cwd()), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, check=False,
            stdin=subprocess.DEVNULL,
            # ⛔ The ambient environment is not an input: an inherited `GIT_DIR` / `GIT_WORK_TREE`
            # makes git answer about a DIFFERENT checkout, and the credential would land there.
            # `mcp_client._git_tracks` scrubs the same names for the same reason.
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except (OSError, subprocess.SubprocessError):
        return Path.cwd()
    top = completed.stdout.strip() if completed.returncode == 0 else ""
    return Path(top) if top else Path.cwd()


def _existing_ancestor(path: Path) -> Path:
    """The path itself if it exists, else its nearest existing ancestor (for `git -C`)."""
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return Path.cwd()


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess | None:
    """One `git` read with the ambient `GIT_*` names SCRUBBED — or None when git could not run.

    ⛔ `_repo_root` scrubs the same names for the same reason: an inherited `GIT_DIR` /
    `GIT_WORK_TREE` makes git answer about a DIFFERENT checkout, and a guard that believes it either
    refuses a safe path (a false block on the sanctioned destination, which is what sends a lane back
    to the ambient credential) or accepts an unsafe one.
    """
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=5, check=False,
            stdin=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except (OSError, subprocess.SubprocessError):
        return None


def _has_git_ancestor(path: Path) -> bool:
    """Is any ancestor a git work tree — answered by the FILESYSTEM, not by asking git.

    ⛔ This is how the guard tells "outside every repo" (safe: allow) from "git FAILED" (unknown:
    refuse). `rev-parse` exits non-zero for BOTH, so reading its exit code alone is a fail-OPEN — a
    corrupt index, a `dubious ownership` refusal or an index race would silently license a
    committable store (measured: with `rev-parse` answering 128 the tool planted at a committable
    path and exited 0).
    """
    return any((candidate / ".git").exists() for candidate in (path, *path.parents))


def _refuse_a_committable_store(path: Path) -> None:
    """An explicit store inside a git work tree must be IGNORED — otherwise the key is committable.

    The default `./.tortoise` is covered by `.gitignore`, and `_plant` relies on that. An override is
    not covered by that reasoning, so `<checkout>/.tortoise-scratch` would put a plaintext API key AND
    recovery token at a path `git add` happily takes.

    ⛔ The TEMP SIBLING is checked too. `_plant` writes `<name>.<rand>.tmp` beside the store, so a
    SIGKILL between that write and the `os.replace` leaves the key in the sibling — the store being
    ignored does not ignore its own leftovers, and the default family only works because this repo's
    `.gitignore` carries the `.<name>.*.tmp` rule as well.
    """
    base = _existing_ancestor(path)
    toplevel = _git(["rev-parse", "--show-toplevel"], base)
    top = ""
    if toplevel is not None and toplevel.returncode == 0:
        top = (toplevel.stdout or "").strip()
    if not top:
        if _has_git_ancestor(base):
            raise Refused(
                f"{STORE_ENV}={path} is inside a git work tree but `git rev-parse` could not answer, "
                "so this tool cannot prove the path is ignored — refusing rather than planting a key "
                "at a possibly-committable path. Fix the repository state (a corrupt index and a "
                "dubious-ownership refusal are the usual causes), or point the override outside the "
                "work tree (e.g. $HOME/.tortoise-scratch).")
        return  # no `.git` anywhere above: there is nothing to commit the file into
    for candidate in (path, path.parent / f"{path.name}.probe.tmp"):
        ignored = _git(["check-ignore", "-q", "--", str(candidate)], Path(top))
        if ignored is None or ignored.returncode != 0:
            raise Refused(
                f"{STORE_ENV}={path} and its `{path.name}.*.tmp` sibling must both be gitignored "
                f"inside the work tree at {top}: planting there would put a plaintext key and "
                "recovery token at a COMMITTABLE path, and a kill mid-plant would leave them at the "
                f"temp name. Add `{path.name}` and `{path.name}.*.tmp` to .gitignore, or point the "
                "override outside the work tree (e.g. $HOME/.tortoise-scratch).")


def _store_target() -> Path:
    """Where the scratch credential lives: the explicit override, else the checkout's `./.tortoise`.

    ⛔ ONE definition, because six call sites read it and the store is the thing every verb decides
    on. An explicit override must be ABSOLUTE: a relative one stays cwd-relative, so `status`/`run`
    from a subdirectory would resolve a DIFFERENT file — silently turning "one mint per box" into
    "one mint per cwd", re-spending the budget this exists to conserve. And it must not be a
    committable path inside a work tree (see `_refuse_a_committable_store`).
    """
    override = (os.environ.get(STORE_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise Refused(
                f"{STORE_ENV} must be an ABSOLUTE path (got {override!r}). A relative value stays "
                "cwd-relative, so the verbs would disagree about which file they mean and the "
                "one-mint-per-box property would silently become one mint per cwd.")
        _refuse_a_committable_store(path)
        return path
    return _repo_root() / SCRATCH_STORE


def _store_is_explicit() -> bool:
    """True when `SCRATCH_TENANT_STORE` names the store, so the cwd-relative trap cannot apply."""
    return bool((os.environ.get(STORE_ENV) or "").strip())


def read_store(path: Path) -> dict | None:
    """One store, or None. Never raises: an unreadable store is absent, not a crash."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        # ⛔ `RecursionError` (a RuntimeError, NOT a ValueError) is what `json.loads` raises on a
        # pathologically nested store — the exact exception both product readers guard, for the same
        # reason (`tortoise/mcp_client.py`, `tortoise/__main__.py::_read_config_state`): without it
        # "never raises" is false and every verb tracebacks instead of refusing.
        return None
    return data if isinstance(data, dict) else None


def ambient_identity() -> dict | None:
    """The credential a child process would resolve WITHOUT this tool — env, then the global store.

    Deliberately not `mcp_client.resolve_connection()`: that function already prefers `./.tortoise`
    (the scratch store), so it cannot answer "what is ambient here". The question this answers is
    "what would a lane's `python -c` have used before `init`", which is env-then-global only.

    ⛔ An ENV key carries no org metadata, so identity alone cannot compare it with the scratch
    store. `ambient_credentials()` returns every ambient credential this process can see, and the
    guard compares BOTH the literal key and the org — the key comparison is what closes the
    env-sourced case, which is the shape every fleet box actually has (`~/keys.env`).
    """
    for name in AMBIENT_KEY_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return {"api_key": value, "api_url": os.environ.get("TORTOISE_API_URL") or None,
                    "source": name}
    return read_store(Path.home() / ".tortoise" / "credentials.json") if _home() else None


def _home() -> Path | None:
    """`$HOME`, or None. `Path.home()` raises `RuntimeError` on an unresolvable HOME (a container on
    an arbitrary UID), which `mcp_client._credential_paths` guards for the same reason — a diagnostic
    must not become a traceback."""
    try:
        return Path.home()
    except (RuntimeError, OSError):
        return None


def ambient_credentials() -> list[dict]:
    """Every ambient credential visible here: the env names AND the global store."""
    found: list[dict] = []
    for name in AMBIENT_KEY_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            found.append({"api_key": value, "source": name})
    home = _home()
    if home:
        stored = read_store(home / ".tortoise" / "credentials.json")
        if stored and stored.get("api_key"):
            found.append({**stored, "source": str(home / ".tortoise" / "credentials.json")})
    return found


def _has_usable_key(store: dict) -> bool:
    """Is this store's `api_key` a credential? THE PRODUCT'S rule, not truthiness.

    ⛔ `mcp_client` and `tortoise/__main__` both treat a blank or whitespace value as ABSENT — "never
    as an empty credential", and "empty/whitespace env TORTOISE_API_KEY (.strip()) is treated as
    unset". A truthiness test here therefore classified `api_key: "  "` as a REAL credential: `run`
    announced the disposable tenant and exported `TORTOISE_API_KEY="  "`, the child's resolver read
    that as unset and fell through `./.tortoise` to the global store — the PRODUCTION key — while the
    banner claimed isolation. That is the one property this tool exists for, defeated silently. The
    tool and the resolver must not hold two stories about one file.
    """
    key = store.get("api_key")
    # ⛔ The product's rule has TWO halves: blank/whitespace is ABSENT, and a non-`str` key is
    # CORRUPT (`tortoise/__main__.py::_resolve_config_path` raises `_ConfigError`, `mcp_client`
    # skips it as "no config here"). A truthiness test accepted a numeric key here and `run` then
    # exported it, so the tool called a store usable that the CLI refuses with `Invalid config`.
    return isinstance(key, str) and bool(key.strip())


def _same_key(a: object, b: object) -> bool:
    """Two spellings of the SAME credential. The RESOLVER strips, so the guard must too.

    ⛔ `mcp_client.resolve_connection` returns `value.strip()`, so `"tt_live "` and `"tt_live"` are
    ONE credential to the client this tool aims. Comparing raw spellings made a hand-copied ambient
    key (`$(cat key)`, a pasted line — the `~/keys.env` shape the key comparison exists for) look
    DIFFERENT from the store's copy, so the guard accepted the store and `run` announced the
    disposable tenant while the child resolved the PRODUCTION key.
    """
    left = str(a or "").strip()
    return bool(left) and left == str(b or "").strip()


def _presence(value: object) -> str:
    """`present` / `<none>` — the key ITSELF never reaches a stream, not even a prefix.

    ⛔ A prefix is still a credential echo, and `#15492` is about credentials escaping into places they
    were not meant to go: an `api_key` field flowing into `print` is exactly what CodeQL's
    clear-text-logging rule reds on, and it is right to. Nothing here needs the characters — the org
    name identifies the tenant, and `different tenant from the ambient credential` answers the question
    a reader actually has.
    """
    return "present" if str(value or "") else "<none>"


def _mint(argv: list[str], *, target: Path) -> int:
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
    # ⛔ Resolved BEFORE the producer runs, so `_plant` is pure memory once a mint exists: the ambient
    # identity is a `~/.tortoise` READ and the repo root a `git rev-parse` SUBPROCESS — both
    # interruptible, and an interrupt there would have to decide the keep/delete verdict while holding
    # the only copy of a fresh token.
    ambient = ambient_identity() or {}
    env = {k: v for k, v in os.environ.items() if k not in AMBIENT_NAMES}
    try:
        tmp = Path(tempfile.mkdtemp(prefix="tortoise-scratch-"))
    except OSError as exc:
        # ⛔ The `Refused` contract is "a refusal the operator can act on — never a traceback", and
        # this call sits BEFORE the `try:` that keeps a mint, so an unwritable/full TMPDIR escaped
        # `main()`'s handler entirely (measured: `ESCAPED main(): PermissionError`). Nothing has been
        # minted at this point, so there is no state to keep and a plain refusal is the whole story.
        raise Refused(
            f"could not create an isolated HOME under {tempfile.gettempdir()}: {exc} — "
            "the mint needs a writable temporary directory (TMPDIR)"
        ) from exc
    keep = False
    # Set only on the deliberate same-team refusal, so the cleanup warning below can name what it is
    # actually leaving behind: a PRODUCTION credential, not a disposable one.
    refused_production = False
    try:
        env["HOME"] = str(tmp)
        env.setdefault("TORTOISE_API_URL", DEFAULT_API_URL)
        cmd = [sys.executable, "-m", "tortoise", "signup", *argv]
        print(f"→ minting a throwaway tenant: {' '.join(cmd[3:])} (isolated HOME={tmp})")
        try:
            completed = subprocess.run(cmd, cwd=tmp, env=env, check=False)
        except BaseException:
            # ⛔ A Ctrl-C (or a supervisor's SIGINT) can land AFTER the producer wrote the credential
            # — that write is its LAST step, so the multi-second region where an interrupt actually
            # arrives is here.
            #
            # ⛔ KEEP is the DECISION, and it is taken BEFORE the scan. `_stranded_material` does real
            # `glob`/`stat` I/O, and a SECOND signal delivered inside it would otherwise reach the
            # `finally` with `keep = False` and delete the only copy of the mint — the same hazard the
            # main path fixed by moving the default above the read-back. Only a PROVEN absence may
            # revert it, and a scan that could not look is not a proof of absence.
            keep = True
            material = _stranded_material(tmp)
            if material is None:
                keep = False  # PROVEN: the scan succeeded and the producer wrote nothing
            else:
                # ⛔ Name the DIRECTORY, not `material`: on a failed scan `material` is the
                # `SCAN_FAILED` sentinel, and `_keep_stranded` would print "are in <scan failed>" —
                # dropping the one datum the message exists to deliver, in exactly the case where the
                # location is all the operator has.
                _keep_stranded(tmp / ISOLATED_STORE.parent,
                               Refused("the signup producer was interrupted"))
            raise
        # ⛔ From here to the plant, EVERY step touches the only copy of the mint, and `read_store` /
        # `_stranded_material` do real file I/O — a signal delivered inside either would reach the
        # `finally` with the old `keep = False` and delete it. So the DEFAULT after the producer has
        # returned is KEEP; only a PROVEN absence (below) or a completed plant may discard it.
        keep = True
        minted = read_store(tmp / ISOLATED_STORE)
        material = _stranded_material(tmp)
        if material is SCAN_FAILED:
            # ⛔ Not a proof of absence: the store could not be read. Keep it and say where.
            _keep_stranded(tmp / ISOLATED_STORE.parent,
                           Refused("the isolated store could not be read after the producer "
                                   "finished"))
            raise Refused(
                "the signup producer's output could not be read, so a mint cannot be ruled out — "
                f"the isolated HOME is kept at {tmp}")
        if material is None:
            keep = False  # PROVEN: the scan succeeded and the producer wrote nothing
            # ⛔ Name the LIKELY cause, not just the symptom. A spent signup budget writes nothing
            # and exits 1 (`tortoise signup` prints "Signup rate limit reached" and returns 1), which
            # is indistinguishable here from any other producer failure — but it is the one cause a
            # fleet box hits routinely, because the default store is PER WORKTREE and the budget is
            # 2 per IP per 24 h. Reporting it as a producer fault sends the lane nowhere, and the
            # remaining path is the ambient credential — the `#15446` path this tool exists to close.
            raise Refused(
                "the signup producer wrote nothing "
                f"(exit {completed.returncode}). Nothing was written to {target}.\n"
                "      The usual cause on a box that has minted before in the last 24 h is the\n"
                "      2-teams-per-IP-per-24h signup budget. If that is it: reuse a planted store\n"
                f"      (any checkout's `{SCRATCH_STORE}` works — `run` accepts it), or set\n"
                f"      `{STORE_ENV}` to ONE absolute path so every checkout shares a single mint,\n"
                "      then wait for the window.")
        if minted and not _has_usable_key(minted):
            # ⛔ A credential whose `api_key` is blank/whitespace is not a credential the product
            # would resolve — planting it would print ✔ for a store `run` then cannot use, and the
            # child would fall through to the global (production) store. Kept, like every other
            # post-mint refusal: the isolated HOME is the only copy.
            keep = True
            _keep_stranded(tmp / ISOLATED_STORE,
                           Refused("the minted credential carries no usable api_key"))
            raise PlantFailed(
                "the signup producer returned a credential with no usable `api_key` (blank or "
                f"whitespace), so the child would fall through to the global store. It is in "
                f"{tmp / ISOLATED_STORE}, not planted.")
        if not minted:
            # ⛔ Key material exists but is not at the final name: `signup` writes
            # `credentials.json.tmp-<uuid>` (0600, the FULL config — key AND recovery token) and only
            # then `os.replace`s it, so a kill inside that window leaves the tenant's only copy under
            # the temp name. Reporting "nothing was written" there would discard it.
            keep = True
            _keep_stranded(material, Refused("the signup producer did not finish renaming its "
                                             "credential into place"))
            raise Refused(
                "the signup producer minted a credential but did not finish writing it into place "
                f"— it is in {material}, not planted")
        if ambient.get("org_id") and minted.get("org_id") == ambient.get("org_id"):
            # ⛔ The same-team verdict belongs HERE, before any "move that file, do not re-mint"
            # advice: that advice is right for a throwaway tenant and exactly wrong for the box's own
            # production credential, which must not be preserved anywhere but its real store.
            keep = False
            refused_production = True
            raise Refused(
                "the minted credential belongs to the SAME team as this box's ambient credential "
                f"(org_id {minted.get('org_id')}). A production credential is not a disposable "
                "target — nothing was written. Re-run to mint a fresh team.")
        if completed.returncode != 0:
            # ⛔ The producer SAVED the credential and then exited non-zero — it does that when its
            # own stdout dies after `os.replace` (`tortoise/__main__.py::_cmd_signup` prints on the
            # success path). The store in the isolated HOME is the ONLY copy, so it is kept and named.
            keep = True
            _keep_stranded(
                tmp / ISOLATED_STORE,
                Refused(f"the signup producer exited {completed.returncode} after saving the "
                        "credential"))
            raise Refused(
                f"the signup producer exited {completed.returncode} AFTER saving the credential — "
                f"it is in {tmp / ISOLATED_STORE}, not planted")
        # ⛔ The isolated HOME holds the ONLY copy of the minted `signup_token`, and the mint budget
        # is 2 teams/IP/24h. If planting fails, deleting it strands a tenant that cannot be recovered
        # — so the directory is KEPT and named.
        try:
            rc = _plant(minted, ambient=ambient, target=target)
        except PlantFailed as exc:
            keep = True  # the DECISION, before anything fallible runs
            _keep_stranded(material, exc)
            raise
        except SameTeamRefused:
            # The same-team DECISION: a production credential must not linger in `/tmp`. Only THIS
            # verdict may discard the mint — the isolated HOME is the only copy of a real credential.
            keep = False
            refused_production = True
            raise
        except Refused as exc:
            # ⛔ ANY OTHER refusal after the producer ran is NOT a production verdict. `_plant` used
            # to re-resolve the store target here (a `git` shell-out), so a changed or failed git
            # answer raised `Refused` and this handler deleted the only copy of a fresh mint while
            # reporting that the directory had held a PRODUCTION credential — which it never did.
            keep = True
            _keep_stranded(material, exc)
            raise
        except BaseException:
            # ANY other failure after a successful mint (Ctrl-C, an OSError inside a hook) leaves the
            # token recoverable rather than deleted: the only thing allowed to discard it is the
            # deliberate same-team refusal above.
            keep = True
            raise
        keep = False  # planted: the store holds the key AND the recovery token
        return rc
    finally:
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
            if tmp.exists():
                # ⛔ `ignore_errors=True` for the ordinary case (a throwaway tenant whose plant
                # succeeded), but a cleanup that FAILED on the same-team path leaves the box's own
                # production credential in /tmp — unobserved, that reads to the operator as "nothing
                # was written". Name it, and do not print the "move that file" advice here.
                with contextlib.suppress(Exception):
                    print(
                        (f"⚠️  {tmp} could not be deleted — it still holds THIS BOX'S PRODUCTION "
                         "credential, not a disposable one. Delete it now:\n"
                         if refused_production else
                         "note: the temporary directory could not be removed:\n")
                        + f"    rm -rf {tmp}", file=sys.stderr)


class _ScanFailed:
    """The isolated store could not be LOOKED AT — distinct from "looked, found nothing".

    ⛔ The distinction is the whole point: `None` is read by the callers as PROOF that the producer
    wrote nothing, and that proof discards the directory. Folding a failed `scandir`/`stat` into
    `None` therefore turns "I could not tell" into "delete it" — irreversible loss of the only copy
    of a fresh tenant's key and recovery token, plus one of the 2 mints/IP/24h.
    """

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return "<scan failed>"


SCAN_FAILED = _ScanFailed()


def _stranded_material(tmp: Path) -> Path | _ScanFailed | None:
    """The producer's key material in the isolated HOME — the store, or its pre-rename temp.

    `signup` writes `credentials.json.tmp-<uuid>` (0600, the full config: `api_key` AND
    `signup_token`) and only THEN `os.replace`s it into place; a kill inside that window leaves the
    freshly minted tenant's only copy under the temp name. Testing the final name alone reads that as
    "nothing was saved" and discards it. Returns `SCAN_FAILED` rather than raising, so a caller can
    keep the directory instead of mistaking a failed read for an empty one.
    """
    try:
        candidates = sorted(p for p in (tmp / ISOLATED_STORE.parent).glob("credentials.json*")
                            if p.is_file())
    except OSError:
        return SCAN_FAILED
    return candidates[0] if candidates else None


def _keep_stranded(store: Path, exc: BaseException) -> None:
    """Say where the minted-but-unplanted credential is, and NEVER raise doing it.

    "Never raise" is load-bearing: this runs inside the handler that has already decided to KEEP the
    isolated HOME, and a diagnostic that raises (fd 2 closed by a supervisor, `EPIPE` from a pipeline,
    `ENOSPC` on a redirected log) would abort the handler before the flag was set — deleting the only
    copy of the recovery token while trying to warn about it.
    """
    with contextlib.suppress(Exception):
        print(f"⚠️  the tenant was minted but NOT planted ({exc}).\n"
              f"   Its only credential and recovery token are in {store} — move that file, "
              "do not re-mint.", file=sys.stderr)


def _plant(minted: dict, *, ambient: dict, target: Path) -> int:
    """Write the minted credential into the project-local store, atomically and at 0600.

    ⛔ `write_text` + `chmod` is the shape `tortoise/__main__.py::_cmd_signup` (#1708) already rejected
    for the SAME KIND of file (the global `~/.tortoise/credentials.json`): the file is created at
    umask (0644) with the plaintext key in it, and a failed write truncates the store. One `O_EXCL`
    temp file at 0600 and an `os.replace` gives neither window. (The project-local writer,
    `_cmd_init --api-key`, still uses that shape, and its store has NO recovery token — which is why
    neither `down` nor this function may touch a store this tool did not plant.)
    """
    # ⛔ Both inputs are RESOLVED BEFORE the producer runs (`cmd_init`) and passed in, so this function
    # is pure memory up to the moment the decision is made. Reading `~/.tortoise` or shelling out to
    # `git rev-parse` here would put an interruptible window between "the mint exists" and
    # "keep-or-delete it" — and a signal there either strands the only copy of the token (throwaway
    # mint) or leaves the box's PRODUCTION credential in `/tmp` (same-team mint), silently.
    # A SECOND, defensive copy of the same-team decision: `_mint` owns it (it also owns the
    # keep/delete verdict for the isolated HOME) and raises before this function is reached, so this
    # fires only for a direct `_plant` caller. Kept as a last resort on a write of a production
    # credential — but it must not DIVERGE from `_mint`'s wording, which it did (it offered `--force`
    # advice the live one does not).
    if ambient.get("org_id") and minted.get("org_id") == ambient.get("org_id"):
        raise SameTeamRefused(
            "the minted credential belongs to the SAME team as this box's ambient credential "
            f"(org_id {minted.get('org_id')}). A production credential is not a disposable target — "
            "nothing was written.")
    # ⛔ `target` arrives RESOLVED, and is never re-read here. `_store_target()` shells out to `git`
    # for the committability guard, and this function runs AFTER the producer minted: a second read
    # is an interruptible window that can also ANSWER DIFFERENTLY, and `_mint` would then delete the
    # only copy of the credential on a refusal that never proved anything about the team.
    # ⛔ A mint with no `org_id` cannot be shown to be a DIFFERENT tenant, so `_ambient_conflict`
    # refuses it — planting it would print a ✔ for a store `run` then rejects, and spend one of the
    # 2 mints/IP/24h on an unusable target. The producer's contract admits it (it requires only a
    # `key` in the mint response), so it is checked here, where `PlantFailed` keeps and names the
    # isolated HOME so the tenant and its `signup_token` are recoverable.
    if not minted.get("org_id"):
        raise PlantFailed(
            "the minted credential carries no org_id, so it cannot be shown to be a different "
            f"tenant — `run` would refuse it. Nothing was written to {target}.")
    # ⛔ LAST-RESORT overwrite guard (the live one is in `cmd_init`, before the mint, so a refusal
    # there costs no mint). Replacing an operator's own `./.tortoise` — what `tortoise init --api-key`
    # writes, with no recovery token — is unrecoverable, so an unreadable or unmarked store is never
    # replaced, even by a direct `_plant` caller.
    if target.exists() or target.is_symlink():
        prior = read_store(target)
        if prior is None or prior.get("minted_by") != MINT_MARKER:
            raise PlantFailed(
                f"{target} already holds a credential this tool did not plant — refusing to overwrite "
                "it (it has no recovery token, so the loss would be permanent)")
    payload = json.dumps({
        # `minted_by` records that this tool planted the store; it is one of three checks `run`
        # makes, never the only one (a self-declared literal is not provenance).
        "minted_by": MINT_MARKER,
        "api_key": minted["api_key"],
        "api_url": (minted.get("api_url") or DEFAULT_API_URL).rstrip("/"),
        "org_id": minted.get("org_id"),
        "org_name": minted.get("org_name"),
        "device_id": minted.get("device_id"),
        "signup_token": minted.get("signup_token"),
    }, indent=2)
    # ⛔ A UNIQUE temp name (`mkstemp`, already 0600): a fixed `.tortoise.tmp` collides with a
    # concurrent `init`, and a SIGKILLed run leaves it behind so every later `init` fails with
    # FileExistsError AFTER the mint — stranding a tenant whose recovery token lived only in the
    # isolated HOME. The name has to stay under the `.tortoise.*` gitignore family for the same
    # reason the store does: a plaintext key must never sit at a committable path.
    try:
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.",
                                       suffix=".tmp")
    except OSError as exc:
        raise PlantFailed(f"could not create a credential file beside {target}: {exc}") from exc
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise PlantFailed(f"could not write the credential to {target}: {exc}") from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # ⛔ The store is ALREADY planted. A stdout that dies here (BrokenPipeError, a closed fd) must
    # not turn a successful plant into a traceback — `main` catches only `Refused`, and the failure
    # arm would keep a second, unnamed copy of the key in /tmp while telling the operator nothing.
    with contextlib.suppress(Exception):
        print(f"✔ disposable tenant planted at {target} "
              f"(org {minted.get('org_name') or minted.get('org_id')})")
        print("  It is stored only here and is never printed. Exercise the write path with:")
        # ⛔ The override is a PER-SHELL setting and the command printed here is run in ANOTHER
        # shell (every pi bash tool call is fresh): `run` there would resolve the project-local
        # `./.tortoise`, find it absent, and advise `init` — spending a second of the 2/IP/24h
        # mints. Carry the override on the command so the printed line works as printed —
        # `shlex.quote`, because an unquoted path with a space splits into two shell words.
        prefix = (f"{STORE_ENV}={shlex.quote(str(target))} "
                  if _store_is_explicit() else "")
        print(f"    {prefix}uv run python tools/scratch_tenant.py run -- python your_probe.py")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    # ⛔ BEFORE the mint: `./.tortoise` can be a DIRECTORY (a repo's own state dir — `mcp_client`
    # anticipates exactly that), and failing after the mint would strand the tenant: the isolated
    # HOME is the only copy of its `signup_token`, and `_mint` deletes it on the way out.
    if (target := _store_target()).is_dir():
        raise Refused(
            f"{target} is a DIRECTORY, and this tool needs it as a credential FILE. Nothing was "
            "minted (the tenant's recovery token would have had nowhere to live).")
    # ⛔ AND THE PARENT MUST EXIST BEFORE THE MINT, for the same reason — one directory up. `_plant`
    # creates its temp file BESIDE the target (`mkstemp(dir=target.parent)`), so a nested override
    # whose directory has not been created yet is discovered only AFTER a mint is spent, and the
    # mint is the scarce resource (2 teams/IP/24h) this whole tool exists to keep a lane from
    # spending on production. `is_dir()` above catches the store ITSELF being a directory; this
    # catches the commoner shape — `SCRATCH_TENANT_STORE=$HOME/.config/tortoise/scratch` with no
    # `.config/tortoise` yet, which the docs' own `export` advice invites.
    if not target.parent.is_dir():
        raise Refused(
            f"{target}'s directory {target.parent} does not exist, and this tool plants the "
            "credential beside it. Nothing was minted — create the directory and re-run.")
    # ⛔ The store at `./.tortoise` may be the OPERATOR's own credential (`tortoise init --api-key`
    # writes exactly this path, and that store has no recovery token), so `init` — with or without
    # `--force` — must never replace what this tool did not plant. The refusal is BEFORE the mint on
    # purpose: failing after it would strand the tenant's only `signup_token` and cost one of the
    # 2 mints/IP/24h.
    state, existing = _store_state(target)
    if state == "unreadable":
        raise Refused(
            f"{target} exists but could not be read as a credential store. Refusing to overwrite "
            "it — fix or remove it yourself, then re-run.")
    if state == "no-key":
        # ⛔ A store that parses but has no `api_key` may hold a RECOVERY TOKEN (#1756), so the
        # "no recovery token" wording below does not apply to it, and it is still not ours to
        # overwrite.
        raise Refused(
            f"{target} exists and carries no `api_key` — it may hold a recovery token, so it is "
            "NOT absent and `init` will not overwrite it (`tortoise signup` can recover it, or "
            "remove the file yourself).")
    if state in ("keys", "no-key") and existing.get("minted_by") != MINT_MARKER:
        raise Refused(
            f"{target} was NOT planted by this tool (no `minted_by` marker) — it is a real "
            "credential, and it has no recovery token, so overwriting it is unrecoverable. Move or "
            "remove the file yourself if you are sure; `init` will not delete it (and neither will "
            "`init --force`).")
    if existing and existing.get("api_key") and not args.force:
        # ⛔ `init` is a THIRD reader of the one decision `run` and `status` already share
        # (`_ambient_conflict`). Short-circuiting on `api_key` alone blessed whatever sat at that
        # path — including a hand-copied PRODUCTION store, which is the exact state this tool exists
        # to prevent: `run` refuses that store, yet `init` printed "✔ … reuse it". The ✔ is printed
        # only when the shared decision ACCEPTS the store.
        conflict = _ambient_conflict(existing)
        if conflict is None:
            print(f"✔ a scratch credential is already planted at {target} "
                  f"(org {existing.get('org_name') or existing.get('org_id')}) — reuse it, or pass "
                  "--force to mint a new tenant.")
            # ⛔ The SAME trap the mint path names: the store resolves against the CWD, so a lane
            # that reuses it from a subdirectory and then runs a bare CLI/SDK call falls through to
            # the GLOBAL (production) store — the #15446 path. Announcing a reusable target without
            # that warning is the one branch where `init` would say ✔ and stay silent about it.
            _note_cwd_store_gap()
            return 0
        raise Refused(
            f"{target} holds a credential that is NOT a disposable target — {conflict}. Nothing "
            "was minted. Run `init --force` to replace it with a throwaway tenant.")
    # ⛔ A BOX-shared store already exists and this shell is resolving the project-local default.
    # Minting here spends one of the 2-teams/IP/24h signups that the destination exists to conserve
    # — and a lane that has just done that is one 429 away from the ambient production credential
    # (#15446). Refuse BEFORE the mint; `--force` is the deliberate override.
    if state == "absent" and not args.force and _box_shared_store_notice() is not None:
        shared = _home() / BOX_STORE
        raise Refused(
            f"a box-shared scratch store is already planted at {shared} — use it and spend no "
            f"mint. Put `{STORE_ENV}={shared}` on the command, or pass --force to mint another "
            "tenant for this checkout.")
    rc = _mint(["--force"], target=target)
    if rc == 0:
        _note_cwd_store_gap()
    return rc


def _store_state(target: Path) -> tuple[str, dict]:
    """ONE classifier for every verb: `absent` | `unreadable` | `no-key` | `keys`, plus the store.

    ⛔ `absent` is the ONLY state that may be answered with "nothing here". Two of the others were
    each answered as absent by some verb before this existed:

    * `unreadable` — a file that is there and does not parse. `read_store`'s `None` folds it into
      "missing", so `down`/`init` hard-coded `target.exists() or target.is_symlink()` and
      `status`/`run` did not. That is how the same file got two different stories.
    * `no-key` — a file that PARSES but carries no usable `api_key`. Not hypothetical: the product
      names it as the recoverable config-loss state (`tortoise/__main__.py::_token_only_config_path`,
      "#1756" — a `./.tortoise` holding a `signup_token` and no key) and `_resolve_config_path`
      raises `_ConfigError` for it rather than treating it as absent. Reporting it as absent is the
      worst of the three: the operator is told there is no credential at a file that holds the only
      copy of a recovery token.

    Three inline copies of this logic had already drifted apart; one classifier is what stops that.
    """
    store = read_store(target)
    if store is None:
        return ("unreadable" if (target.exists() or target.is_symlink()) else "absent"), {}
    if not _has_usable_key(store):
        return "no-key", store
    return "keys", store


def _unlink_store(target: Path) -> None:
    """Remove one local credential file, or REFUSE — never a traceback.

    ⛔ `Refused`'s contract is "a refusal the operator can act on — never a traceback", and `main`
    catches ONLY `Refused`. An unwrapped `unlink` on a read-only checkout, an immutable file or a
    cleared directory turns the one destructive verb in this tool into a raw `PermissionError` stack
    frame, with the credential still on disk — the opposite of both halves.
    """
    try:
        target.unlink()
    except OSError as exc:
        raise Refused(
            f"could not remove {target}: {exc} — the credential is still there.") from exc


#: What each non-`keys` state SAYS. Kept beside the classifier so a verb cannot invent its own story.
_NON_KEY_STATE_LINE = {
    "absent": "  absent — run `init` to mint a disposable tenant",
    "unreadable": ("  PRESENT but unreadable — not a credential store this tool can report on, and "
                   "NOT absent. Fix or remove it yourself."),
    "no-key": ("  PRESENT but carries no `api_key` — not usable as a disposable target. It may hold "
               "a recovery token (the recoverable state `tortoise signup` handles); it is NOT "
               "absent."),
}


def cmd_status(args: argparse.Namespace) -> int:
    ambient = ambient_identity() or {}
    target = _store_target()
    state, scratch = _store_state(target)
    print("ambient (what a bare `python -c` on this box resolves):")
    print(f"  key    {_presence(ambient.get('api_key'))}  via "
          f"{ambient.get('source') or '~/.tortoise/credentials.json'}")
    print(f"  org    {ambient.get('org_name') or ambient.get('org_id') or '<unknown>'}")
    print(f"  url    {ambient.get('api_url') or '<default>'}")
    print(f"scratch target ({target}):")
    if state != "keys":
        print(_NON_KEY_STATE_LINE[state])
        # ⛔ `absent` is the state whose printed remedy is `init` — the one that can spend a mint.
        # Name an already-planted box-shared store before the lane mints a second tenant.
        if state == "absent" and (notice := _box_shared_store_notice()):
            print(notice, file=sys.stderr)
        # ⛔ Named on EVERY early return, not only the success path: "absent, run `init`" printed
        # from a subdirectory is advice to mint at a store the caller's own cwd cannot resolve.
        _note_cwd_store_gap()
        return 0
    print(f"  key    {_presence(scratch.get('api_key'))}")
    print(f"  org    {scratch.get('org_name') or scratch.get('org_id') or '<unknown>'}")
    print(f"  url    {scratch.get('api_url') or '<default>'}")
    # Two different questions, two different answers: "is this a DIFFERENT tenant" is the key/team
    # comparison, while "may `run` use it" is the whole guard (which also wants the mint marker). They
    # were one line, so a store that IS isolated could be reported as not isolated because it was not
    # planted by this tool.
    isolated = not any(
        _same_key(a.get("api_key"), scratch.get("api_key"))
        or (a.get("org_id") and a.get("org_id") == scratch.get("org_id"))
        for a in ambient_credentials())
    print(f"  different tenant from the ambient credential: {'yes' if isolated else 'NO'}")
    conflict = _ambient_conflict(scratch)
    print(f"  usable as a disposable target: {'yes' if conflict is None else f'NO — {conflict}'}")
    print("  in force only under `run` — the environment shadows this store otherwise "
          "(that is what `run` removes).")
    _note_cwd_store_gap()
    return 0


def _box_shared_store_notice() -> str | None:
    """Name a planted BOX-shared store when this shell is resolving the project-local default.

    ⛔ `SCRATCH_TENANT_STORE` is a PER-SHELL override and every pi bash tool call is a fresh shell,
    and (measured 2026-12-15 on the `cmux` box) nothing puts it in the box's environment: `~/keys.env`
    exports no such name and no profile sets one. So a lane that minted once into
    `$HOME/.tortoise-scratch` and then runs `status`/`run` in its next tool call resolves the
    project-local `./.tortoise`, is told "absent — run `init`", and mints a SECOND of the
    2-teams-per-IP-per-24h signups (or hits 429) — the state that sends it back to the ambient
    production credential, i.e. the `#15446` path this tool exists to close.

    ⛔ This is a DIAGNOSTIC, never a fallback target: `_store_target()` is unchanged, because the
    recorded decision keeps the default project-local so `down`'s blast radius stays one checkout
    (`docs/ops/15492-credential-ambience.md`). Only a store that `_ambient_conflict` ACCEPTS is
    named, so the notice never recommends a store whose credential `run` would reject as ambient or
    non-disposable; `run` also applies its own committability guard (`_refuse_a_committable_store`),
    which this diagnostic does not re-prove. The key is never printed.
    """
    if _store_is_explicit():
        return None
    home = _home()
    if home is None:
        return None
    shared = home / BOX_STORE
    state, store = _store_state(shared)
    if state != "keys" or _ambient_conflict(store) is not None:
        return None
    return (
        f"note: a box-shared scratch store is planted at {shared} "
        f"(org {store.get('org_name') or store.get('org_id')}), and this shell does not inherit "
        f"another one's `{STORE_ENV}` export — reuse it instead of minting:\n"
        f"      {STORE_ENV}={shlex.quote(str(shared))} uv run python tools/scratch_tenant.py "
        f"run -- <command>")


def _note_cwd_store_gap() -> None:
    """Say it out loud when the cwd cannot resolve the store this tool just wrote.

    `./.tortoise` is resolved relative to the CURRENT DIRECTORY by every product consumer
    (`mcp_client._credential_paths`, `tortoise/__main__.py::_resolve_config_path`), while this tool
    writes at the CHECKOUT root (one store per checkout, because the mint budget is per-IP). Those
    agree only when the caller is at the root. From a subdirectory a bare CLI/SDK call falls through
    to the global store — the production credential — which is exactly the `#15446` path, so the gap
    is named rather than left for a lane to discover by writing to production.
    """
    if _store_is_explicit():
        # An explicit absolute store is cwd-independent, so there is no gap to name.
        return
    root = _repo_root()
    try:
        here = Path.cwd().resolve()
        if here == root.resolve():
            return
    except OSError:
        return
    with contextlib.suppress(Exception):
        print(f"note: {SCRATCH_STORE} resolves against the CURRENT DIRECTORY, and you are in {here}\n"
              f"      — a bare CLI/SDK call from here will NOT see the store at {root}: it would "
              "use the global one.\n"
              "      Use `run -- …` (which passes the key in the environment), or run from "
              f"{root}.", file=sys.stderr)


def _ambient_conflict(scratch: dict) -> str | None:
    """Why this store is NOT a disposable target, or None. The one decision `run` and `status` share,
    so the diagnostic can never say "isolated: yes" about a store the guard refuses."""
    if not _has_usable_key(scratch):
        return "no credential"
    if not scratch.get("org_id"):
        return "the store records no org_id, so it cannot be shown to be a different tenant"
    if scratch.get("minted_by") != MINT_MARKER:
        return "the store was not planted by this tool (no `minted_by` marker)"
    # ⛔ BOTH comparisons, on EVERY ambient credential visible. An env-sourced key carries no org_id,
    # so the team check alone is dead on exactly the boxes this exists for — the literal key
    # comparison is what catches the production credential arriving through `~/keys.env`.
    for ambient in ambient_credentials():
        if _same_key(ambient.get("api_key"), scratch.get("api_key")):
            return f"it holds the SAME key as the ambient credential ({ambient.get('source')})"
        if ambient.get("org_id") and ambient["org_id"] == scratch.get("org_id"):
            return (f"it carries the SAME team as the ambient credential "
                    f"(org_id {scratch.get('org_id')})")
    return None


def _guard_scratch_is_disposable() -> dict:
    target = _store_target()
    state, store = _store_state(target)
    if state == "unreadable":
        # ⛔ Not "no credential": there IS something there. The pre-fix wording advised `init`,
        # which then refuses to overwrite it — a loop with two different stories about one file.
        raise Refused(
            f"{target} exists but could not be read as a credential store — refusing to run "
            "against it. Fix or remove it yourself (an unreadable store is not an absent one).")
    if state == "no-key":
        raise Refused(
            f"{target} exists but carries no `api_key` — refusing to run against it. It may hold a "
            "recovery token, so it is NOT absent; `tortoise signup` can recover it, or remove the "
            "file yourself.")
    scratch = store
    conflict = _ambient_conflict(scratch)
    if conflict == "no credential":
        # ⛔ When a BOX-shared store is planted, "run `init` first" is advice to spend another of
        # the 2/IP/24h mints — name the store that already exists instead of asking for a new one.
        notice = _box_shared_store_notice()
        if notice:
            raise Refused(
                f"no scratch credential at {target} — refusing to run against the ambient "
                "credential: that is the production tenant, and reusing it for an experiment is "
                f"the path #15446 closed.\n      {notice}")
        raise Refused(
            f"no scratch credential at {target} — run `init` first. "
            "Refusing to run against the ambient credential: that is the production tenant, and "
            "reusing it for an experiment is the path #15446 closed.")
    if conflict:
        # ⛔ `init --force` can only replace a store THIS tool planted: `init` refuses an unmarked
        # store outright (overwriting one is unrecoverable), so the remedy must not name a command
        # that will decline — or, worse, a command that once deleted the operator's own credential.
        remedy = ("Refusing. Run `init --force` to mint a throwaway tenant."
                  if (scratch.get("minted_by") == MINT_MARKER) else
                  "Refusing. That is not this tool's store, so `init` will not overwrite it — move "
                  "or remove the file yourself if it is not needed, then run `init`.")
        raise Refused(
            f"the store at {target} is not a disposable target — {conflict}. "
            + remedy)
    return scratch


def cmd_run(args: argparse.Namespace) -> int:
    scratch = _guard_scratch_is_disposable()
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise Refused("nothing to run — usage: `run -- <command> [args…]`")
    env = {k: v for k, v in os.environ.items() if k not in AMBIENT_NAMES}
    # The DISPOSABLE credential is passed in the environment — deliberately. It is not ambient in the
    # sense this issue is about (a production credential every process inherits); it is the target the
    # lane just asked for, and passing it is what keeps the guarantee TRUE for a child that `cd`s
    # somewhere else, where the cwd-relative `./.tortoise` would otherwise stop resolving and the
    # global store would answer instead.
    base = str(scratch.get("api_url") or DEFAULT_API_URL).rstrip("/")
    env["TORTOISE_API_KEY"] = str(scratch["api_key"])
    # BOTH key names too: `mcp_client` tries the canonical one first, but in-repo consumers read the
    # alias alone (`graph-scripts/business_map_13880/file_map.py`), and with the alias merely REMOVED
    # their refusal tells the lane to load `~/keys.env` — the production credential file.
    env["TORTOISE_MCP_API_KEY"] = env["TORTOISE_API_KEY"]
    # BOTH endpoint names, because they are not interchangeable: the CLI/SDK read `TORTOISE_API_URL`,
    # while `mcp_client.resolve_connection` reads only `TORTOISE_MCP_URL` and falls back to
    # `http://localhost:8000/mcp` — so setting the first alone would have the MCP surface talking to
    # a local server while this line announced the disposable tenant.
    env["TORTOISE_API_URL"] = base
    env["TORTOISE_MCP_URL"] = f"{base}/mcp/"
    print(f"→ running against the disposable tenant "
          f"({scratch.get('org_name') or scratch.get('org_id')}) at {base} with the ambient "
          f"credential, endpoint, graph, record, control-plane and object-store names "
          f"removed: {' '.join(command)}",
          file=sys.stderr)
    # ⛔ A NUL in any exported value makes `subprocess.run` raise `ValueError` ("embedded null
    # byte"), which is neither `OSError` nor `Refused` — so it escaped `main()` as a raw traceback.
    # A NUL-bearing key cannot be a credential the product resolves, so refuse it by name, and widen
    # the handler below for the same class.
    for name in (*AMBIENT_NAMES,):
        if "\0" in str(env.get(name) or ""):
            raise Refused(
                f"the store at {_store_target()} supplies a value for {name} containing a NUL "
                "byte, which cannot be a usable credential or URL. Refusing to run rather than "
                "starting a child that the OS would reject mid-exec.")
    try:
        # The CALLER's cwd is kept: relative arguments must mean what they meant before, and the
        # credential/endpoint no longer depend on where the child is.
        return subprocess.run(command, env=env, check=False).returncode
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot execute {command[0]!r}: {exc}") from exc


def cmd_down(args: argparse.Namespace) -> int:
    """Remove the credential THIS tool planted. Nothing else.

    ⛔ `./.tortoise` is ALSO the store `tortoise init --api-key` writes
    (`tortoise/__main__.py::_cmd_init`), and that store holds a live key with no recovery token —
    deleting it is unrecoverable. The `minted_by` marker is what separates the throwaway target from
    the operator's own credential, so `down` requires it and `--force` is the deliberate override.
    The throwaway tenant itself is left alone: there is no key-authenticated org delete
    (`DELETE /v1/organizations/{org_id}` depends on a signed-in SESSION, so a `tt_` bearer gets
    `401 Invalid session token`). An unreachable destructive verb would be worse than none.
    """
    target = _store_target()
    state, store = _store_state(target)
    if state == "unreadable":
        # ⛔ "Could not read" is not "absent": the verb's contract is removal, and reporting an
        # unreadable store as nothing-to-remove leaves a credential the operator asked to delete.
        raise Refused(
            f"{target} exists but could not be read as a credential store — refusing to report "
            "it as absent. Fix or remove it yourself.")
    if state == "absent":
        print(f"nothing to remove — no credential at {target}")
        return 0
    if state == "no-key":
        # ⛔ PARSES but carries no `api_key` — the `#1756` token-only state, which may hold the only
        # copy of a recovery token. Present, unmarked, so it is not "nothing to remove": `--force` is
        # the deliberate override, and the message says what was removed. (An UNREADABLE store is
        # refused even then — we cannot establish what it is.)
        if not args.force:
            raise Refused(
                f"{target} exists but carries no `api_key` (it may hold a recovery token) — "
                "refusing to report it as absent. Pass --force to remove it.")
        _unlink_store(target)
        print(f"✔ removed {target} (--force; it carried no `api_key`)")
        return 0
    if store.get("minted_by") != MINT_MARKER and not args.force:
        raise Refused(
            f"{target} was NOT planted by this tool (no `minted_by` marker) — it is a real "
            "credential, and removing it is unrecoverable. Refusing; pass --force if you really "
            "mean to delete that store.")
    try:
        target.unlink()
    except OSError as exc:
        raise Refused(
            f"could not remove {target}: {exc} — the credential is still there.") from exc
    print(f"✔ removed {target}"
          + (" (a throwaway tenant's credential — the tenant is abandoned, not deleted)"
             if store.get("minted_by") == MINT_MARKER else " (--force)"))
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
    down_p.add_argument("--force", action="store_true",
                        help="remove a `./.tortoise` THIS tool did not plant (unrecoverable)")
    down_p.set_defaults(func=cmd_down)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Refused as exc:
        # Delivery is best-effort here too: a refusal whose message cannot be written is still a
        # refusal, and raising from the handler would replace a one-line explanation with a traceback.
        with contextlib.suppress(Exception):
            print(f"✖ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
