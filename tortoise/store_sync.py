"""#3515 piece 5 — the recovery sweep, as one command: ``tortoise store-sync``.

Two substrates hold a captured-but-not-yet-filed session, and they are drained
TOGETHER because a sweep that drains one and not the other leaves half the
death modes unhandled:

1. **The capture spool** (``~/.tortoise/session-events/`` + the per-session
   ``*.turns.jsonl`` entries) — written by the in-process hooks, including the
   turns they managed to observe before the process died. Drained by
   :func:`tortoise.capture_spool.flush_spool`, the SAME function
   ``tortoise session drain`` calls: this module adds no second drainer.
2. **Pi's own session log** (``~/.pi/agent/sessions/**/*.jsonl``) — the only
   copy that exists when the hook never ran at all. Drained by the store-sync
   worker (``tortoise/pi-hooks/store-sync.ts``) through its per-file cursor.

The worker is TypeScript because that is what the epic pins (``§4 #3515``:
"the Pi leg, ``tortoise/pi-hooks/store-sync.ts``") and because it must share
the hook's payload builder rather than re-implement it. This Python entry point
exists for the two reasons §C pins: it is the artifact the tests drive
(``subprocess.run``, so a cursor/restart property is proven at PROCESS level),
and it gives self-hosted users a manual sync command.

An unavailable ``node`` is not a capture failure to hide: the spool half still
runs and the receipt says the log half was skipped and why. A Pi user always
has node (Pi is a node program); a non-Pi user has no Pi session log to ship.

TWO DELIBERATE ASYMMETRIES between the halves, both stated so neither reads as
an oversight:

* **Consent.** The spool leg is a TRANSMISSION primitive and carries the #3615
  consent gate (``capture_consent_enabled``), exactly like ``session capture``,
  ``sessions import`` and ``session drain`` — this is the FOURTH upload path,
  and a host whose capture is off must not have its spool POSTed by a command
  it did not think of as an upload. The LOG leg keeps the Pi seam's own
  posture (per-install consent, ``pi-hooks/README.md``): the extension is
  installed only when the user consented to that install.
* **Credential.** The credential is resolved ONCE, at the CLI, and handed to
  BOTH halves (``_cmd_store_sync`` → ``api_key`` → :func:`run_worker`, which
  passes it to the worker in its ENVIRONMENT, never on argv). The worker still
  falls back to its own chain when no key is handed to it, so it stays runnable
  on a machine with no Python tortoise install — but a caller that already
  holds a credential never leaves the worker reading a DIFFERENT store, which
  would pair a key from one chain with a URL from another (#2369 D1.1).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

__all__ = [
    "RECEIPT_SENTINEL",
    "default_cursor_dir",
    "default_session_dir",
    "run_sweep",
    "worker_path",
]

RECEIPT_SENTINEL = "RECEIPT_JSON:"
# Leave headroom over the Node worker's 30-second cooperative budget.
WORKER_TIMEOUT_S = 45
_SESSION_EVENTS_BUDGET_S = 30
_SWEEP_CLAIM = re.compile(r"\.sweep-([1-9][0-9]*)-[0-9a-f-]{36}\.lock")



def worker_path() -> Path:
    """The shipped worker artifact (the object the artifact-guard test pins)."""
    return Path(__file__).resolve().parent / "pi-hooks" / "store-sync.ts"


def default_session_dir() -> Path:
    return Path.home() / ".pi" / "agent" / "sessions"


def default_cursor_dir() -> Path:
    """Where the backstop keeps its cursor — BESIDE the spool, never under ``HOME``.

    Derived from the spool root's PARENT (``<spool-parent>/store-sync``) because
    that is where EVERY other party already looks: ``capture_spool._store_sync_dir``
    reads the status file and the dead-letter count there, and the Pi extension
    spawns its sweep with exactly that ``--cursor-dir``. A ``~/.tortoise`` default
    made a manual ``tortoise store-sync`` write its cursor and its verdict where
    neither health-line reader looks — so a failed manual sweep's verdict was
    invisible (the line kept rendering the previous one), AND the manual run's
    cursor was a SECOND cursor over the same files, re-reading them from 0 and
    re-shipping turns the extension's cursor already covered.

    ``$HOME`` remains only the fallback for a spool root that cannot be derived —
    the point is that both parties derive ONE directory, from one input.
    """
    try:
        from tortoise.capture_spool import _store_sync_dir, spool_dir

        return _store_sync_dir(spool_dir())
    except Exception:  # a broken spool derivation must not disarm the sweep
        return Path.home() / ".tortoise" / "store-sync"


def _parse_receipt(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.splitlines()):
        if line.startswith(RECEIPT_SENTINEL):
            try:
                return json.loads(line[len(RECEIPT_SENTINEL):])
            except json.JSONDecodeError:
                return None
    return None


def run_worker(
    *,
    session_dir: Path | str | None = None,
    cursor_dir: Path | str | None = None,
    files: list[str] | None = None,
    max_files: int | None = None,
    max_requests: int | None = None,
    dry_run: bool = False,
    api_url: str | None = None,
    api_key: str | None = None,
    exclude_session_id: str | None = None,
    node: str | None = None,
    timeout: int = WORKER_TIMEOUT_S,
    _parent_claim: str | None = None,
) -> dict[str, Any]:
    """Run the store-sync worker as a PROCESS and return its receipt.

    Process-level on purpose: the cursor's crash-consistency claim is about a
    process that exits and a later process that resumes, which an in-process
    call cannot produce.

    ``api_key``/``api_url`` are the credential the CALLER resolved (env →
    ``~/.tortoise/credentials.json``). They are handed to the worker in its
    ENVIRONMENT — never argv, which every process on the box can read — so the
    worker cannot pair a key from one store with a URL from another. When both
    are absent the worker resolves its own chain, which is what keeps this
    module runnable on a machine that has no Python install.
    """
    artifact = worker_path()
    if not artifact.exists():  # pragma: no cover - the artifact guard covers this
        return {
            "ok": False,
            # `worker_status` is the NOT-RUN reason; `skipped` on a real receipt
            # is a COUNT (files already up to date), so overloading it made a
            # failed half report ok whenever any file was current.
            "worker_status": "worker_missing",
            "detail": f"the store-sync worker is absent at {artifact}",
            "files": [],
        }
    exe = node or shutil.which("node")
    if not exe:
        return {
            "ok": False,
            "worker_status": "node_unavailable",
            "detail": "no `node` on PATH — the Pi log half of the sweep did not run",
            "files": [],
        }
    argv = [exe, str(artifact)]
    if session_dir:
        argv += ["--session-dir", str(session_dir)]
    if cursor_dir:
        argv += ["--cursor-dir", str(cursor_dir)]
    for f in files or []:
        argv += ["--file", str(f)]
    if max_files is not None:
        argv += ["--max-files", str(max_files)]
    if max_requests is not None:
        argv += ["--max-requests", str(max_requests)]
    if api_url:
        argv += ["--api-url", str(api_url)]
    if exclude_session_id:
        argv += ["--exclude-session-id", str(exclude_session_id)]
    if dry_run:
        argv += ["--dry-run"]
    argv += ["--json"]
    env = None
    if api_key:
        # The worker's OWN resolution reads these, so the key and the URL come
        # from the SAME chain by construction (co-source, #2369 D1.1).
        env = {**os.environ, "TORTOISE_API_KEY": api_key}
        if api_url:
            env["TORTOISE_API_URL"] = api_url
    if _parent_claim:
        env = {**(env if env is not None else os.environ),
               "TORTOISE_STORE_SYNC_PARENT_CLAIM": _parent_claim}
    try:
        proc = subprocess.run(  # fixed argv, no shell
            argv, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "worker_status": "timeout",
                "detail": f"worker exceeded {timeout}s", "files": []}
    except OSError as exc:
        # An unusable `node` (a path that exists in PATH but not on disk, a
        # permission refusal) must be a NAMED not-run reason, not a traceback:
        # the sweep is spawned detached with stdio ignored, so an exception
        # here would silently end the recovery sweep (#3963's shape).
        return {"ok": False, "worker_status": "node_unavailable",
                "detail": f"cannot execute {exe}: {exc}", "files": []}
    receipt = _parse_receipt(proc.stdout or "")
    if receipt is None:
        return {
            "ok": False,
            "worker_status": "no_receipt",
            "detail": (proc.stderr or proc.stdout or "worker produced no receipt").strip()[-2000:],
            "files": [],
        }
    receipt["ok"] = proc.returncode == 0 and not receipt.get("errors")
    if proc.returncode != 0:
        receipt["detail"] = (proc.stderr or "").strip()[-2000:]
    return receipt


def _record_spool_outcome(receipt: dict[str, Any], summary_obj) -> None:
    """Store the spool half's receipt — and let a CRASHED pass say so.

    ``FlushSummary.filing_crashed`` is the pass verdict for "attempts were made,
    nothing filed, and every attempt raised an unclassified failure". Until this
    seam existed the summary was stored as-is, so such a pass kept the receipt's
    initial ``ok: true`` and :func:`write_sweep_status` persisted ``ok: true,
    reason: null`` — and the health line then read ``capture: OK`` over a drain
    that could file NOTHING. That is the false PASS the status file exists to
    prevent (its own docstring: a worker that RAN AND FAILED must not be
    indistinguishable from one that never ran), so the crash is folded into the
    receipt here, at the one place both spool call sites go through.

    ``spool.error`` is the reason source :func:`write_sweep_status` already
    consults on a not-ok receipt, and ``entry_failed`` is the ledger's own token
    (:data:`tortoise.capture_spool.DISCARD_ENTRY_FAILED`) — so the line says
    ``store-sync FAILED (entry_failed)`` and the exception text stays one grep
    away in ``<spool>/discarded.jsonl``. No new token: the vocabulary the
    operator needs already exists.

    ⛔ A pass that filed something is NOT a crash, however many entries failed —
    partial progress is progress, and inflating it would make the line red on
    every box with one bad entry (the fail-open direction is louder, not
    stricter).
    """
    from tortoise.capture_spool import DISCARD_ENTRY_FAILED

    receipt["spool"] = _summary_dict(summary_obj)
    if summary_obj.filing_crashed:
        receipt["spool"]["error"] = DISCARD_ENTRY_FAILED
        receipt["ok"] = False


def _sweep_pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # Python's os.kill(pid, 0) can terminate a Windows process.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER (no such PID)
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        return True
    return True


def _claim_sweep(directory: Path) -> Path | None:
    # Same publish-before-check protocol as the direct Node worker.
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    claim = directory / f".sweep-{os.getpid()}-{uuid.uuid4()}.lock"
    os.close(os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    acquired = False
    try:
        for other in directory.iterdir():
            match = _SWEEP_CLAIM.fullmatch(other.name)
            if other == claim or not match:
                continue
            if _sweep_pid_alive(int(match[1])):
                return None
            other.unlink(missing_ok=True)
        acquired = True
        return claim
    finally:
        if not acquired:
            claim.unlink(missing_ok=True)


def run_sweep(
    *,
    api_key: str | None = None,
    api_url: str | None = None,
    spool: bool = True,
    session_dir: Path | str | None = None,
    cursor_dir: Path | str | None = None,
    files: list[str] | None = None,
    max_files: int | None = None,
    max_requests: int | None = None,
    dry_run: bool = False,
    exclude_session_id: str | None = None,
    node: str | None = None,
    post=None,
    config: dict | None = None,
) -> dict[str, Any]:
    """Drain the capture substrates while holding the cursor directory claim."""
    directory = Path(cursor_dir) if cursor_dir is not None else default_cursor_dir()
    claim = None
    if not dry_run:
        try:
            claim = _claim_sweep(directory)
        except OSError as exc:
            return {"spool": None, "session_events": None, "ok": False,
                    "log": {"ok": False, "cursorWriteError": str(exc),
                            "withheld": "cursor_write_failed", "files": []}}
        if claim is None:
            return {"spool": None, "session_events": None, "ok": True,
                    "log": {"ok": True, "stopped": "already_running", "files": []}}
    try:
        return _run_sweep(
            api_key=api_key, api_url=api_url, spool=spool, session_dir=session_dir,
            cursor_dir=directory, files=files, max_files=max_files,
            max_requests=max_requests, dry_run=dry_run, exclude_session_id=exclude_session_id,
            node=node, post=post, config=config, _parent_claim=claim.name if claim else None,
        )
    finally:
        if claim is not None:
            claim.unlink(missing_ok=True)


def _run_sweep(
    *,
    api_key: str | None = None,
    api_url: str | None = None,
    spool: bool = True,
    session_dir: Path | str | None = None,
    cursor_dir: Path | str | None = None,
    files: list[str] | None = None,
    max_files: int | None = None,
    max_requests: int | None = None,
    dry_run: bool = False,
    exclude_session_id: str | None = None,
    node: str | None = None,
    post=None,
    config: dict | None = None,
    _parent_claim: str | None = None,
) -> dict[str, Any]:
    """The recovery sweep: drain the SPOOL, then the Pi session LOG.

    ``post``/``spool=False`` exist so tests can drive either half in isolation
    (a spool drain with a stubbed transport must not reach the network).

    ``dry_run`` is honoured by BOTH halves. The log half already reported
    without moving a cursor; the spool half used to be drained regardless, so a
    command advertised as "Plan only — POST nothing, move no cursor" uploaded
    every spooled transcript and stamped `filed_key` / backoff / terminal
    markers into the spool — an irreversible mutation of the very substrate the
    plan was asked to REPORT on, which made the plan unreproducible.
    """
    receipt: dict[str, Any] = {"spool": None, "session_events": None,
                              "log": None, "ok": True}
    try:
        from tortoise.project_routing import load_project_routing
        _routing = load_project_routing(Path.cwd())
    except Exception:
        _routing = None
    _routing_read_only = (
        _routing is not None and getattr(_routing, "read_only", False))
    if _routing_read_only:
        # The spool and session-events are destination-less; the Pi session log
        # is global and routed per file, so its writable-project sessions still
        # sweep from a read-only checkout.
        receipt["spool"] = {"status": "skipped",
                            "detail": "write_graph is null (read-only project)"}
    # `--file` names ONE session file for the LOG half; for the spool half the
    # equivalent is that session's spool entry. Both filters are forwarded so
    # neither flag is silently half-applied (#3515 review: `--exclude-session-id`
    # applied only to the log half still filed the LIVE session from the spool,
    # which makes the server skip extraction for every later turn of it).
    only_session_id: str | None = None
    if files and len(files) == 1:
        only_session_id = _session_id_from_filename(files[0])
    if spool and _routing_read_only:
        pass
    elif spool and dry_run:
        # No transport, no consent read, no spool mutation: a plan-only run must
        # leave the spool byte-identical (`flush_spool` POSTs each entry and then
        # stamps the entry's outcome, so merely "filing nothing on success" is
        # not enough — the stamp IS the mutation). The entries a real run would
        # file are still there afterwards; nothing is counted as drained.
        receipt["spool"] = {
            "status": "dry_run",
            "detail": (
                "plan only — the spool half was not drained; nothing was posted "
                "and no spool entry was stamped"
            ),
        }
    elif spool:
        try:
            # #3615: this command POSTs spooled turns, so it carries the SAME
            # consent gate as `session capture` / `session drain` /
            # `sessions import`. Without it a host that never consented to
            # capture had its locally-spooled (deliberately ungated) turns
            # uploaded by a command nobody classified as an upload path.
            from tortoise.capture_consent import (
                capture_consent_enabled,
                capture_declined_reason,
            )
            from tortoise.capture_spool import flush_spool, spool_dir

            if not capture_consent_enabled():
                receipt["spool"] = {
                    "status": "declined",
                    "detail": capture_declined_reason()
                    or "capture is off — the spool half was not drained",
                }
            elif post is None:
                from tortoise.__main__ import (
                    _project_routing_for_capture,
                    _resolve_destination_credential,
                    _resolve_transmit_config,
                    _session_post,
                    _session_post_for_destination,
                    _spool_has_destination_entries,
                )

                # Per-destination credentials may resolve even when the default
                # key is absent; only a spool with no destination-bound entries
                # (or no credential anywhere) falls into the legacy no-credential
                # receipt.
                _has_dest = _spool_has_destination_entries(spool_dir())
                if not api_key and not _has_dest:
                    receipt["spool"] = {
                        "status": "no_credential",
                        "detail": "no API key — the spool half was not drained",
                    }
                    # A substrate that was NOT drained is not a success.
                    receipt["ok"] = False
                else:
                    _dest_cache: dict = {}
                    _resolved_any = False
                    _resolver_called = False
                    _cfg = config
                    if _cfg is None:
                        try:
                            _p, _cfg, _k, _u = _resolve_transmit_config()
                        except Exception:
                            _cfg = None

                    def _destination_resolver(destination: dict):
                        nonlocal _resolved_any, _resolver_called
                        _resolver_called = True
                        try:
                            from tortoise.capture_spool import destination_key
                            base_key = destination_key(destination)
                            fp = (destination.get("_credential_fingerprint")
                                  if isinstance(destination, dict) else None)
                            asserted = (destination.get("org_asserted") is not False
                                        if isinstance(destination, dict) else True)
                            key = (base_key, asserted, fp) if base_key is not None else None
                        except Exception:
                            key = None
                        if key is not None and key in _dest_cache:
                            return _dest_cache[key]
                        cred = _resolve_destination_credential(
                            destination,
                            default_api_key=api_key,
                            default_api_url=api_url,
                            config=_cfg,
                            current_org=getattr(_project_routing_for_capture(), "org", None),
                        )
                        post_fn = (None if cred is None
                                   else _session_post_for_destination(cred, destination))
                        if post_fn is not None:
                            _resolved_any = True
                        if key is not None:
                            _dest_cache[key] = post_fn
                        return post_fn

                    base_post = _session_post(api_key or "", api_url or "")
                    summary_obj = flush_spool(
                        spool_dir(),
                        base_post,
                        only_session_id=only_session_id,
                        exclude_session_id=exclude_session_id,
                        destination_resolver=_destination_resolver,
                    )
                    if not api_key and _resolver_called and not _resolved_any:
                        receipt["spool"] = {
                            "status": "no_credential",
                            "detail": "no credential resolves for any spooled destination",
                        }
                        receipt["ok"] = False
                    else:
                        _record_spool_outcome(receipt, summary_obj)
            else:
                summary_obj = flush_spool(
                    spool_dir(),
                    post,
                    only_session_id=only_session_id,
                    exclude_session_id=exclude_session_id,
                )
                _record_spool_outcome(receipt, summary_obj)
        except Exception as exc:  # a broken spool must not kill the log half
            receipt["spool"] = {"error": f"{type(exc).__name__}: {exc}", "raised": True}
            receipt["ok"] = False
    # ── #6388: the THIRD substrate ───────────────────────────────────────────
    # `~/.tortoise/session-events/` — the day-addressed JSONL `reflect-hook`
    # appends on shutdown. This module's own docstring has named it as item 1
    # since #3515 while the spool leg only ever walked `<spool>/entries/`, so the
    # substrate had a writer and NO drain (#6388: 61,997 records / 516 MB, and
    # `~/.tortoise/store-sync/` never existed as proof that nothing consumed it).
    #
    # It is a LEG of this sweep, not a second drainer (#1178): the same consent
    # gate, the same credential, and the same transport callable the spool leg
    # files through. A dry run reports without moving its cursor, exactly like
    # the spool leg above.
    try:
        from tortoise.capture_consent import (
            capture_consent_enabled,
            capture_declined_reason,
        )
        from tortoise.session_events_drain import drain_session_events

        if dry_run:
            # A PLAN still answers "how big is the backlog": the leg counts what
            # it would drain and moves nothing.
            receipt["session_events"] = drain_session_events(
                lambda _payload: None, dry_run=True,
                store=cursor_dir if cursor_dir is not None else default_cursor_dir(),
                only_session_id=only_session_id)
        elif _routing is not None and (
                getattr(_routing, "read_only", False)
                or getattr(_routing, "org", None)
                or getattr(_routing, "write_graph_present", False)):
            receipt["session_events"] = {
                "status": "held",
                "detail": ("session-events records are destination-less; "
                           "held on a project-routed sweep"),
            }
        elif not capture_consent_enabled():
            receipt["session_events"] = {
                "status": "declined",
                "detail": capture_declined_reason()
                or "capture is off — the session-events leg was not drained",
            }
        else:
            transport = post
            if transport is None:
                if not api_key:
                    spool_ran_ok = (
                        spool
                        and isinstance(receipt.get("spool"), dict)
                        and receipt["spool"].get("status") not in
                        ("no_credential", "declined")
                    )
                    if spool_ran_ok:
                        # Per-destination spool credentials resolved; the
                        # destination-less events leg is held, not a failure.
                        receipt["session_events"] = {
                            "status": "held",
                            "detail": ("no API key — the session-events leg was "
                                       "held for a drain that has one"),
                        }
                    else:
                        receipt["session_events"] = {
                            "status": "no_credential",
                            "detail": ("no API key — the session-events leg was "
                                       "not drained"),
                        }
                        receipt["ok"] = False
                else:
                    from tortoise.__main__ import _session_post

                    transport = _session_post(api_key, api_url or "")
            if transport is not None:
                summary_events = drain_session_events(
                    transport,
                    store=cursor_dir if cursor_dir is not None
                    else default_cursor_dir(),
                    exclude_session_id=exclude_session_id,
                    # BOTH filters, for the reason the comment above gives: a
                    # `--file <session>` run that forwarded `exclude` only would
                    # drain every session's records from this substrate — the
                    # flag silently half-applied, which is the class that
                    # comment was written for (#3515 review).
                    only_session_id=only_session_id,
                    deadline=time.monotonic() + _SESSION_EVENTS_BUDGET_S,
                )
                receipt["session_events"] = summary_events
                if summary_events.get("cursor_error"):
                    # The backlog moved but its position could not be saved: the
                    # next sweep re-POSTs it. Reported, never swallowed.
                    receipt["ok"] = False
                # A record that can never be filed is dead-lettered, not a lost
                # capture and not a failure of the sweep; a TRANSIENT refusal
                # that stopped the leg is the same class as the log half's
                # `withheld` and does not fail the sweep either (the cursor did
                # not move, so nothing was lost).
    except Exception as exc:  # a broken substrate must not kill the other legs
        receipt["session_events"] = {"error": f"{type(exc).__name__}: {exc}"}
        receipt["ok"] = False

    receipt["log"] = run_worker(
        session_dir=session_dir if session_dir is not None else default_session_dir(),
        cursor_dir=cursor_dir if cursor_dir is not None else default_cursor_dir(),
        files=files,
        max_files=max_files,
        max_requests=max_requests,
        dry_run=dry_run,
        api_url=api_url,
        api_key=api_key,
        exclude_session_id=exclude_session_id,
        node=node,
        _parent_claim=_parent_claim,
    )
    # Gate on the worker's OWN verdict, not on a key that also carries a count.
    if receipt["log"] is not None and receipt["log"].get("ok") is False:
        receipt["ok"] = False
    # A batch the server RETAINED and a window REFUSED as shrunk both exit 0 with
    # no ``errors[]``, so the worker's own verdict is TRUE for a sweep that
    # delivered nothing. That made ``capture: OK`` the report over an inert
    # backstop — the false PASS this seam exists to end, one level down: a
    # rotated/expired key (401/403/407 are retained on purpose — crossing the
    # cursor would destroy the sessions), an exhausted quota (402), a 429/5xx
    # outage, or a recording toggle switched off (the policy 409). The turns are
    # SAFE either way (the cursor did not move); what must not happen is the only
    # user-visible surface calling that healthy.
    #
    # ALSO when ``errors[]`` already failed the sweep: the reason precedence in
    # ``write_sweep_status`` prefers ``withheld`` over the error token, so without
    # this the first error (often an unfixable ``no_header_id``) would mask the
    # actionable refusal filed in the same sweep.
    #
    # And a cursor that could not be PERSISTED is the same class: the turns posted
    # but the offset did not move, so the next sweep re-POSTs the same window. That
    # signal is named by the worker (``cursorWriteError``) and was only printed on
    # stderr, which the production caller discards.
    if receipt["log"] is not None and not receipt["log"].get("worker_status"):
        withheld = _withheld_token(receipt["log"])
        if not withheld and receipt["log"].get("cursorWriteError"):
            withheld = "cursor_write_failed"
        if withheld:
            receipt["log"]["withheld"] = withheld
            receipt["ok"] = False
    return receipt


#: Refusals that are NOT the backstop being inert, so they must not fail the
#: sweep.
#:
#: ``window_shrunk`` refuses ONE dead file by design (shipping the shorter window
#: would let the turn store hard-delete past it), and its refusal writes no cursor
#: row, so the same file is refused on every sweep for as long as it exists — 55 of
#: 292 real session files carry a `compaction`. Failing the sweep for it would paint
#: a PERMANENT red over a backstop working exactly as designed, and a permanent red
#: is how a line stops being read.
#:
#: ``no_header_id`` is already reported by the worker through ``errors[]``, so the
#: sweep is ``ok: false`` with that reason whether or not this function names it;
#: keeping it out of the withheld set means it cannot mask an actionable refusal
#: that is filed in the SAME sweep.
#:
#: ``409`` is deliberately NOT here. `POST /v1/sessions` answers 409 for TWO
#: different things and the worker cannot tell them apart AT THIS DECISION POINT:
#: `postCapture` keeps no headers, its own rule forbids matching prose, and although
#: the in-flight 409's body carries a machine-readable `code` (#14700), nothing in
#: this module CONSULTS one — `capture_spool.capacity_refusal`,
#: `capture_spool.conflict_refusal` and the naming helpers `refusal_code` /
#: `refusal_label` all read the server's code through `_parsed_refusal_code`, and
#: this module consults NONE of them, so its verdict here is unchanged by any of
#: them. ⛔ AND BOTH 409s ARE TYPED AS OF #14700 — the in-flight duplicate as
#: `capture_session_in_flight` (`_CAPTURE_SESSION_IN_FLIGHT_DETAIL`, now the
#: `message` of a typed body, carrying `Retry-After`) and "Session recording is
#: disabled for this team" as `capture_recording_disabled` — so "the client cannot
#: tell them apart" is a fact about THIS DECISION POINT (it reads no code), not
#: about the route. Their TRIGGERS are also not the same shape and must not be
#: stated as if they were: the CAPACITY classifier fires on a `429` OR on a body
#: naming `capture_capacity_saturated`, while the CONFLICT classifier (#14700) fires
#: on the STATUS `409` alone and uses the code only to NAME the class (and, for
#: `capture_recording_disabled` only, to route the spool's entry to the terminal
#: arm). So as this module reads them the benign in-flight duplicate AND the
#: recording-disabled policy — an org policy the user CAN reverse and which never
#: clears by retrying — arrive indistinguishable. Treating the 409 as benign would
#: report `capture: OK` for ever on a box whose recording is switched off, which is
#: the exact false PASS this verdict exists to end. Surfacing it is the fail-CLOSED
#: choice and it is self-clearing: an in-flight collision clears on the next sweep,
#: and a disabled toggle clears when the user enables it.
_NON_ACTIONABLE_REFUSALS = frozenset({"window_shrunk", "no_header_id"})


def _withheld_token(log: dict) -> str | None:
    """Why the log half HELD BACK turns it could not deliver (``None``: it held none).

    A not-run reason is its own verdict (``worker_status``) and is not "withheld",
    so it is not re-labelled here.

    A file is withheld when the worker recorded a ``failed`` outcome for it — the
    batch was RETAINED (401/402/403/407/409/429/5xx, whose ``status`` names the
    code) or refused. Non-actionable refusals are SKIPPED PER FILE and the loop keeps
    looking, because an ACTIONABLE refusal (a rotated key, an exhausted quota, a
    disabled recording toggle, an outage) must win on the same box: reporting the
    one thing nobody can act on would hide the thing they can.

    This is consulted whenever the log half RAN (``worker_status`` absent) — even
    when ``errors[]`` already failed the sweep — because ``errors[0]`` would
    otherwise mask the actionable refusal: one stray header-less ``.jsonl`` is enough
    to turn every sweep's reason into ``no_header_id`` while a rotated key goes
    unreported on every user-visible surface.
    """
    if not log or log.get("worker_status"):
        return None
    for outcome in log.get("files") or []:
        if not isinstance(outcome, dict) or outcome.get("action") != "failed":
            continue
        status = outcome.get("status")
        if isinstance(status, int) and status > 0:
            token = f"http_{status}"
        else:
            reason = outcome.get("reason")
            token = str(reason) if reason else "withheld"
        if token in _NON_ACTIONABLE_REFUSALS:
            continue
        return token
    return None


def _session_id_from_filename(path: str) -> str | None:
    """The session id a Pi/Claude session filename carries, or ``None``.

    Pi names the file after the session UUID (``2026-05-01T10-00-00Z_<uuid>.jsonl``)
    and the header ``id`` equals that UUID, so the filename is the spool key
    without reading the file. A name that carries no plausible id returns
    ``None`` rather than a guess: a wrong filter would drain the wrong entry.
    """
    stem = Path(str(path)).name
    for suffix in (".jsonl", ".json"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    tail = stem.rsplit("_", 1)[-1]
    return tail if len(tail) >= 8 and all(c.isalnum() or c in "-" for c in tail) else None


def _summary_dict(summary) -> dict[str, Any]:
    return {
        "filed": getattr(summary, "filed", 0),
        "deferred": getattr(summary, "deferred", 0),
        "skipped": getattr(summary, "skipped", 0),
        "held_back": getattr(summary, "held_back", 0),
        "held_by_backoff": getattr(summary, "held_by_backoff", 0),
        "terminal": getattr(summary, "terminal", 0),
        "discarded": len(getattr(summary, "discarded", []) or []),
        # #15020 follow-up: how many POST EVENTS this pass attempted. The writer
        # reads its PRESENCE to tell a receipt whose drain RAN from one that never
        # ran (`--no-spool` leaves `spool` None; `declined` / `dry_run` carry a dict
        # with no such key) — those are no evidence at all. ⛔ The clear/hold
        # decision itself keys on `filed`, not on this count: a pass can attempt
        # entries and file none (a transport outage, a `--file` pass), and such a
        # pass may NOT clear a recorded failure either. Not a count anyone reads
        # from the health line; it is a predicate input.
        "attempted": getattr(summary, "attempted", 0),
        # #14350 (D1): this leg drains the WHOLE spool, so it takes the same claim
        # the SessionStart drain does — and when that drain is already running,
        # this leg files nothing. Without these two keys the receipt would say
        # `filed: 0` with nothing explaining it, which is the silent-backlog
        # shape the claim exists to make visible. `getattr` keeps older fakes
        # working (they have no such fields).
        "held_by_claim": bool(getattr(summary, "held_by_claim", False)),
        "claim_unavailable": bool(getattr(summary, "claim_unavailable", False)),
        "lost_claim": bool(getattr(summary, "lost_claim", False)),
        # ⛔ WHY the pass lost its claim, so a WRITE FAILURE is distinguishable
        # from a peer TAKEOVER (#14518 follow-up): "write_failed" means the
        # restored record was still ours but its lease had expired and the refresh
        # could not be published; "takeover" means the record was not ours.
        "lost_claim_reason": getattr(summary, "lost_claim_reason", None),
        # #15054 review: the pass was TARGETED (`--file <one>`), so it looked at one
        # session and returned for every other entry with no counter at all. The
        # writer needs this: `attempted == 0` from a targeted pass says nothing
        # about the rest of the spool, and reading it as "nothing is due" let a
        # `--file` investigation pass erase a standing crash verdict (measured).
        "targeted": bool(getattr(summary, "targeted", False)),
        # #15054 review: how many entries were held back because they are `session
        # verify` PROBES. They are folded into `held_back` above, but they are not
        # pending work: a drain never files one and `prune_spool` never evicts an
        # undelivered entry, so a lingering probe would hold a red for ever. The
        # count is published so the writer can subtract them.
        "probe_refusals": len(getattr(summary, "probe_refusals", []) or []),
        # #15054 review (final round): a pass that could not LIST the spool has no
        # evidence at all — `_scan_spool` records `DISCARD_SPOOL_UNREADABLE` and
        # returns NO metas, so `attempted`/`held_by_backoff`/`held_back` are all zero
        # and the writer would read that as "nothing is due" and clear a standing
        # crash verdict. Published as a count because it arrives as a DISCARD, not a
        # failure (`filing_crashed` cannot see it): measured with `entries` as a
        # regular file (ENOTDIR) against an armed `entry_failed` -> cleared.
        "spool_unreadable": sum(
            1 for d in (getattr(summary, "discarded", []) or [])
            if isinstance(d, dict) and d.get("reason") in _SPOOL_UNREADABLE_DISCARDS),
        "capacity_stopped": bool(getattr(summary, "capacity_stopped", False)),
        # #17320: destination-bound entries held for a missing frozen destination
        # or an unresolvable per-destination credential are still WAITING work.
        "held_unresolved_destination": int(
            getattr(summary, "held_unresolved_destination", 0) or 0),
        "held_unresolved_credential": int(
            getattr(summary, "held_unresolved_credential", 0) or 0),
    }


#: Known failure classes -> TOKENS. The health line embeds the reason inside a
#: COMMA-DELIMITED field, so a token is what keeps its grammar intact.
_REASON_TOKENS = (
    ("TORTOISE_API_KEY", "no_credential"),
    ("no session header id", "no_header_id"),
    ("EACCES", "permission_denied"),
    ("EPERM", "permission_denied"),
    ("ENOSPC", "no_space"),
    ("Unexpected token", "bad_json"),
)


#: Punctuation that would break the health line's grammar. The line renders the
#: reason inside a COMMA-DELIMITED field, so a raw `,` forges a sibling term and
#: an unquoted `—` clause reads as prose in a list of counts.
_REASON_PUNCT = set(",;—–\"'()\n\t")


def _sanitise_reason(text: str) -> str:
    """Strip the punctuation that breaks `capture: … , store-sync FAILED (<reason>)`.

    Applied ONCE, at the single write site, so no future reason source can
    bypass it — a per-producer fix was the generation-13 shape, and `spool.error`
    (a raw exception message) walked straight past it.
    """
    cleaned = "".join("-" if ch in _REASON_PUNCT else ch for ch in text)
    return " ".join(cleaned.split())[:80]


#: Reasons the SPOOL half OWNS — the only verdicts `write_sweep_status` may carry
#: forward over a pass that had nothing to attempt. `entry_failed` is the crash
#: token this module writes from `FlushSummary.filing_crashed`; a LOG-half reason
#: is deliberately absent, because `run_sweep` only reports `ok` when the log half
#: succeeded — so holding one would repeat a cause the very same sweep disproved.
#: ⚠️ Spelled literally, not imported: `tortoise.capture_spool` is imported LAZILY
#: everywhere in this module (`_record_spool_outcome` does it inside the function),
#: so a module-level import here would add an import edge this module deliberately
#: does not have. `tests/test_store_sync_worker.py::test_the_spool_hold_token_IS_the_ledger_token`
#: pins it to `capture_spool.DISCARD_ENTRY_FAILED`, so a rename reds there instead
#: of silently disarming the hold.
_SPOOL_HOLD_REASONS = frozenset({"entry_failed"})

#: The spool's own read-refusal discard tokens, spelled literally for the same
#: lazy-import reason as the set above (`tests/test_store_sync_worker.py` pins
#: them to `capture_spool.DISCARD_SPOOL_UNREADABLE` / `DISCARD_META_UNREADABLE`).
#: A pass that recorded either read NOTHING, so its all-zero counters are not
#: evidence that nothing is due. ⛔ BOTH, not just the first: the scan emits TWO
#: read refusals — `spool_unreadable` when `entries/` itself cannot be listed, and
#: `meta_unreadable` when the listing worked but the entry metas could not be read
#: (the #12484 class, measured at 1,356 entries). Covering only the first left the
#: identical false PASS open one reason over: measured, two real entries with
#: undecodable metas -> `{filed: 0, attempted: 0, deferred: 0, spool_unreadable: 0}`
#: -> `ok: true` with both entries still on the spool. `meta_unreadable` is also
#: emitted by WRITE-path refusals, so counting it here can only ever hold slightly
#: longer on a genuinely damaged spool — fail-closed, and bounded by
#: `_HOLD_MAX_AGE_SECONDS` like every other hold.
_SPOOL_UNREADABLE_DISCARDS = frozenset({"spool_unreadable", "meta_unreadable"})

#: The ``status`` values the session-events leg reports when it did NOT drain
#: anything — the leg's own verdict, not an exception. Read by
#: :func:`_events_failure_reason` so a non-zero sweep can NAME this leg.
_EVENTS_NOT_DRAINED = frozenset({"declined", "no_credential"})


def _events_failure_reason(events: Any) -> str | None:
    """Why the SESSION-EVENTS leg did not drain, as a token — or ``None``.

    The reason chain in :func:`write_sweep_status` could only see the LOG half
    (``worker_status``/``withheld``/``errors``) and the SPOOL half
    (``spool.error``), so a failure that came ONLY from the events leg fell
    through to the generic ``"worker exited non-zero"`` — naming the node
    worker, a component that exited 0 and delivered its turns.

    Under ``--no-spool`` (the Pi extension's own cadence) the spool half is
    ``None`` entirely, so the generic fallback was the ONLY case there was: an
    events-leg failure read as a worker crash, and the leg that actually failed
    was named nowhere on the health line.

    ``status`` is consulted only for the NOT-DRAINED verdicts: a real pass
    reports ``"drained"`` / ``"dry_run"``, which are not failures. A real
    failure is the exception arm (``error``) or a cursor that could not be
    written (``cursor_error``).
    """
    if not isinstance(events, dict):
        return None
    return (events.get("cursor_error") or events.get("error")
            or (events.get("status") if events.get("status") in _EVENTS_NOT_DRAINED
                else None))


def _reason_token(errors: list[Any]) -> str | None:
    """The first ACTIONABLE error, as a known-class TOKEN or as its raw text.

    Non-actionable refusals (``_NON_ACTIONABLE_REFUSALS``) are skipped here for
    the same reason :func:`_withheld_token` skips them: they are PER-FILE and
    reported already, so returning one would mask an actionable cause resolved
    further down the chain. Measured: a healthy spool leg that had crashed, beside
    one header-less session file, persisted ``reason: "no_header_id"`` — the
    ``entry_failed`` verdict dropped from the only surface the operator reads.

    ⛔ The skip is PER ERROR AND PER NEEDLE, and only when EVERY error is benign
    does this return ``None``. Returning ``None`` as soon as ONE benign refusal was
    seen dropped a co-present RAW error (an unreadable/unparseable session file
    arrives as ``"<path>: <message>"``, which matches no known class and falls
    through as text) — one header-less file would then demote every real read error
    in the same sweep, which is the masking this function is here to stop, merely
    pointing the other way (measured).

    ⛔ Skipped here is not DROPPED: :func:`_non_actionable_token` is consulted
    further down the chain, so a sweep whose only problem is a benign per-file
    refusal still names it instead of falling through to the generic
    "worker exited non-zero".
    """
    if not errors:
        return None
    for error in errors:
        text = str(error)
        for needle, token in _REASON_TOKENS:
            if needle in text:
                if token in _NON_ACTIONABLE_REFUSALS:
                    # benign HERE — but keep scanning this TEXT's other needles,
                    # because one error string can carry both a benign refusal and
                    # a real class, and `break` would demote the real one.
                    continue
                return token
    # No KNOWN actionable class matched. An UNCLASSIFIED error is still actionable —
    # its own text is the only clue there is — so name the first error that is not a
    # benign per-file refusal, and fall through to ``None`` only when EVERY error was
    # one (then :func:`_non_actionable_token` names it as the last resort).
    #
    # ⛔ This loop exists because the earlier shape returned ``None`` as soon as ANY
    # error carried a benign token, which DROPPED an unclassified actionable error:
    # ``errors[0] = "Error: EMFILE: too many open files"`` beside one header-less
    # file persisted ``reason: no_header_id`` and the read failure was named nowhere
    # — the mask-in-reverse of the bug this function was widened to close (measured,
    # #15054 review).
    for error in errors:
        text = str(error)
        if _non_actionable_token([text]) is None:
            return text
    return None


def _non_actionable_token(errors: list[Any]) -> str | None:
    """A KNOWN-BENIGN per-file refusal in ``errors[]``, or ``None``.

    The last resort in the reason chain: it may name the sweep's condition only
    when nothing actionable was found, which is exactly what the pre-existing
    behaviour reported for a lone ``no_header_id`` box.
    """
    for error in errors:
        text = str(error)
        for needle, token in _REASON_TOKENS:
            if needle in text and token in _NON_ACTIONABLE_REFUSALS:
                return token
    return None


def _status_tmp_path(target: Path) -> Path:
    """The status write's temp path — UNIQUE PER PROCESS.

    TWO writers share this directory: this CLI, and the extension's own
    ``noteFailure`` (a detached sweep that never got as far as running). Both
    used the plain name ``sweep-status.json.tmp``, so the rename of one could
    publish the OTHER's payload: the extension records ``{ok: false,
    reason: "cli_missing"}``, a concurrent sweep's healthy write lands on the
    same temp, and the rename publishes the healthy content — the permanent
    failure is DROPPED and the line reads ``capture: OK``. The mirror interleave
    makes this side's ``replace`` raise ``ENOENT`` (swallowed, by contract) and
    the exit-0 corroboration then reports a hole on a box that swept fine.
    The pid is the same discriminator ``cursor-store.ts`` already uses for
    ``cursor.json``.
    """
    return target / f"sweep-status.json.tmp.{os.getpid()}"


def _prior_failure(target: Path) -> dict | None:
    """The FAILING record already on disk, or ``None``.

    Best-effort by contract, like every writer in this module: an unreadable or
    absent prior record is not a failure (and must never fail a sweep), so it
    answers ``None`` — which leaves the ordinary write path to replace it.
    """
    try:
        prior = json.loads((Path(target) / "sweep-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(prior, dict) and prior.get("ok") is False:
        return prior
    return None


#: How long a held verdict may outlive the sweep that armed it. An entry's backoff
#: never exceeds `capture_spool.RETRY_MAX_SECONDS` (6 h), so once that has passed no
#: entry can still be waiting out a window the crashed pass armed and the next
#: whole-spool pass MUST attempt something — which replaces the verdict with real
#: evidence. Without a bound, widening the hold to the `--no-spool`/`declined`
#: shapes would be the permanent pin the `terminal`/`skipped` exclusions exist to
#: avoid: on a Pi box only the MANUAL invocation runs a whole-spool pass, so nothing
#: routine would ever observe "nothing left to file" and clear it.
_HOLD_MAX_AGE_SECONDS = 6 * 60 * 60


def _hold_is_fresh(held: dict) -> bool:
    """Whether a held verdict is still young enough to be worth carrying.

    Reads ``held_at`` — the stamp the first held write froze from the arming record —
    and falls back to ``at`` only for a record written before that field existed.
    It must NOT read ``at`` alone: `at` is re-stamped on every write (deliberately,
    so the line never reports a stale backlog), which would make this measure the
    spacing between passes instead of the age of the verdict, and the bound would
    never fire on a busy box.

    Answers ``False`` for a record whose stamp is missing or unparseable: this
    writer always stamps one, so an absent one is corrupt, and the bounded failure
    mode is the safe one (the next crash re-arms within one sweep). The verdict is
    cheap to re-arm and expensive to pin.

    ⛔ The test is TWO-SIDED. A stamp in the FUTURE would satisfy a one-sided age
    test for its whole distance, so a backwards clock step, a hand-edited record or
    a record copied from another box would hold `store-sync FAILED (entry_failed)`
    indefinitely on a REPAIRED box — the false-BLOCK direction this bound exists to
    remove. The same tree already guards the future side elsewhere (`_flush_one`:
    "the safe reading of an unusable window is 'retry now'"); the fleet's
    `READ_PERSIST_FUTURE_SKEW_MS` drops a future stamp rather than trusting it.
    """
    try:
        at = float(held.get("held_at") or held.get("at"))
    except (TypeError, ValueError):
        return False
    age = time.time() - at
    return 0 <= age <= _HOLD_MAX_AGE_SECONDS


def write_sweep_status(receipt: dict, cursor_dir: Path | str | None) -> None:
    """Persist the last sweep's outcome where a caller that DISCARDED our output can read it.

    The production caller is the Pi extension, which spawns this as a detached
    child with ``stdio="ignore"`` — so ``stdout``/``stderr``, where every
    diagnosis in ``main`` is printed, go nowhere. Without this file a worker that
    RAN AND FAILED (a ``node`` too old for the shipped ``.ts`` worker, a missing
    artifact, a non-zero exit) is indistinguishable from one that never ran, and
    the box reports ``capture: OK`` while the crash/kill recovery it was
    installed for is inert. A status file is the smallest seam that closes it:
    the health line already reads this directory for the dead-letter count.

    Best-effort by contract: a sweep must never fail because bookkeeping could
    not be written.
    """
    log = receipt.get("log") or {}
    # A contending worker did no work, so it can neither clear a standing
    # failure nor invent a clean verdict. It must STILL write a fresh record:
    # the extension's exit-0 corroboration rejects a stale/absent ``at`` with
    # ``exit_0_without_status``. Carry the prior record forward, refresh ``at``.
    contended = log.get("stopped") == "already_running" and receipt.get("ok") is True
    try:
        target = Path(cursor_dir) if cursor_dir else default_cursor_dir()
        # `0o700`, like every other `~/.tortoise` subdirectory this tree creates
        # (and like the worker's own `mkdirSync(dir, { mode: 0o700 })`).
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        # `mkdir`'s `mode` applies ONLY when it creates the directory. An
        # upgraded box already has it, created 0755 by an earlier
        # generation — so without this the 0700 intent stays unmet forever
        # on any box whose sweeps SUCCEED (this writer is then the only one
        # that runs). Best-effort: bookkeeping never fails a sweep.
        with contextlib.suppress(OSError):
            target.chmod(0o700)
        if contended:
            prior_payload: dict = {}
            with contextlib.suppress(OSError, ValueError):
                loaded_prior = json.loads(
                    (target / "sweep-status.json").read_text(encoding="utf-8"))
                if isinstance(loaded_prior, dict):
                    prior_payload = loaded_prior
            payload = dict(prior_payload)
            payload.setdefault("version", 1)
            payload.setdefault("ok", True)
            payload.setdefault("reason", None)
            payload.setdefault("session_events", {})
            payload.setdefault("shipped", 0)
            payload["at"] = time.time()
            payload["contended"] = True
            tmp = _status_tmp_path(target)
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            with contextlib.suppress(OSError):
                tmp.chmod(0o600)
            tmp.replace(target / "sweep-status.json")
            return
        errors = log.get("errors") or []
        # The persisted reason is a TOKEN, because the health line embeds it in a
        # comma-delimited field: a free-form sentence there duplicated the line's
        # own "no TORTOISE_API_KEY" and put an unquoted em-dash clause inside a
        # comma-separated list. The full text is still on stderr and in --json.
        # ⛔ A WHOLE-PASS CRASH OUTRANKS A LOG/PRE-FILE CONDITION. The spool arm
        # below only runs `if not reason`, so a log-half failure on the SAME sweep
        # (a box with no usable `node` fails that half on EVERY sweep) REPLACED the
        # crash token — and since `_SPOOL_HOLD_REASONS` correctly refuses to carry a
        # log token, nothing ever recorded `entry_failed` and nothing could hold it.
        # Measured with the real writer: pass1 `spool.error='entry_failed'` persisted
        # as `reason='node_unavailable'`; pass2 (log healthy, entry in backoff)
        # `{filed: 0, attempted: 0, held_by_backoff: 1}` -> `{ok: true, reason:
        # null}` with the crashing entry still unfiled. The log reason is re-derived
        # on the next sweep anyway, so resolving the spool crash first loses nothing.
        # Only the hold's OWN verdicts are hoisted — its token, and a spool-half
        # RAISE (see `spool_raised` in the payload): benign/events precedence below
        # is untouched, and a non-crash `spool.error` still loses to a log verdict.
        spool_error = None
        if receipt.get("ok") is False:
            _spool = receipt.get("spool")
            if isinstance(_spool, dict) and (
                    str(_spool.get("error")) in _SPOOL_HOLD_REASONS
                    or _spool.get("raised")):
                spool_error = _spool.get("error")
        reason = (spool_error
                  or log.get("worker_status")
                  or log.get("withheld")
                  or _reason_token(errors))
        if not reason and receipt.get("ok") is False:
            spool = receipt.get("spool") or {}
            reason = spool.get("error") if isinstance(spool, dict) else None
        # ⛔ BEFORE the events arm, not after it. The benign token must keep the
        # precedence it already had over the events leg's NOT-DRAINED verdicts
        # (`declined`, `no_credential` — normal states on a box without consent),
        # or a header-less sweep that used to say `no_header_id` would start saying
        # `declined`. The ONLY precedence this changes is the spool arm above it,
        # which is the masking this exists to fix.
        if not reason and receipt.get("ok") is False:
            reason = _non_actionable_token(errors)
        if not reason and receipt.get("ok") is False:
            # #6388: the third leg, BEFORE the generic fallback — otherwise an
            # events-only failure is persisted as a worker crash it is not.
            reason = _events_failure_reason(receipt.get("session_events"))
        if not reason and receipt.get("ok") is False:
            reason = "worker exited non-zero"
        # ONE place, after all three sources are resolved: `errors[]`,
        # `worker_status`, and `spool.error` (a raw exception message, which is
        # how a comma and an em-dash reached the line in generation 13).
        if reason:
            reason = _sanitise_reason(str(reason))
        # #6388: how far the session-events backlog moved in this sweep. The
        # absence of a per-run count is why tens of thousands of records
        # accumulated invisibly; `queued` is the number an operator watches.
        events = receipt.get("session_events")
        events_counts = events if isinstance(events, dict) else {}
        payload = {
            "version": 1,
            "session_events": {
                "filed": events_counts.get("filed", 0),
                "dead_lettered": events_counts.get("dead_lettered", 0),
                "deferred": events_counts.get("deferred", 0),
                # `held` (a live session, left queued by design) and
                # `unselected` (another session under `--file`) were computed
                # every pass and persisted NOWHERE, so the health line could not
                # distinguish "nothing left" from "everything withheld".
                "held": events_counts.get("held", 0),
                "unselected": events_counts.get("unselected", 0),
                "degraded": events_counts.get("degraded", 0),
                "queued": events_counts.get("queued", 0),
                "stuck": events_counts.get("stuck", 0),
                "stopped": events_counts.get("stopped"),
                "cursor_error": events_counts.get("cursor_error"),
                "unreadable": len(events_counts.get("unreadable") or []),
            },
            # `at` is consumed for PRECEDENCE, not for freshness: the extension
            # reads it to decide whether a record is the CLI's own name for THIS
            # sweep (and must not be replaced by its exit code). What it does
            # NOT do is age an entry out. A sweep killed before it reaches this
            # write leaves the PREVIOUS verdict standing, so one `capture: OK`
            # line can survive a backstop that died with its parent (OOM,
            # shutdown) until the next sweep completes. Named rather than
            # papered over: closing it needs a `started` marker with no matching
            # completion, which is a heartbeat, not a status.
            "ok": bool(receipt.get("ok")),
            "reason": reason,
            # ⛔ A SPOOL-HALF RAISE IS ITS OWN VERDICT CLASS, and it must survive the
            # next pass or it dies on the exact "one interval" rule the rest of this
            # hold exists for. `run_sweep`'s `except Exception` arm above persists the
            # exception TEXT as the reason (`OSError: [Errno 28] No space left on
            # device`), which can never be a TOKEN — so `_SPOOL_HOLD_REASONS` cannot
            # match it and the very next no-evidence pass ERASED it (measured: pass1
            # `{ok: false, reason: 'OSError: …'}`, pass2 `{filed: 0, attempted: 0,
            # held_by_backoff: 1}` -> `{ok: true, reason: null}`, while the control
            # with `entry_failed` was held). The flag is what lets the reader carry it
            # WITHOUT weakening the set that gates token-based carries.
            "spool_raised": bool(isinstance(receipt.get("spool"), dict)
                                 and receipt["spool"].get("raised")),
            "shipped": log.get("shipped", 0),
            "at": time.time(),
        }
        # ⛔ A PASS THAT FILED NOTHING CANNOT CLEAR A RECORDED FAILURE.
        #
        # The crash verdict is armed by the pass that CRASHED, and the very next
        # pass sees every entry inside its new backoff window — nothing filed,
        # nothing failed — and used to overwrite the record with
        # `{ok: true, reason: null}`. So the failure survived at most one sweep
        # interval and the line went back to silence. Measured before this guard:
        # sweep #1 `reason: entry_failed`, sweep #2 `ok: true, reason: null`.
        #
        # ⛔ The predicate is `filed == 0`, NOT `attempted == 0`. "No evidence" is
        # about whether the pass PRODUCED a filing, and a pass can attempt entries and
        # still produce none: a transport outage defers every POST without raising
        # (#15053), and a `--file` pass touches one session at most. Gating on
        # `attempted` cleared a standing crash on exactly those two shapes — measured,
        # with the crashing entries still on the spool.
        #
        # Same rule `_record_capture_status` already applies to the spool's own
        # record ("an empty spool must not erase a recorded refusal"), and the same
        # shape `main` applies to `--dry-run`. It is SELF-HEALING, not sticky: the
        # next pass that actually attempts and succeeds writes `ok` as usual, so a
        # repaired box clears its own record — the record is only held while there
        # is no evidence either way.
        #
        # Narrow on purpose: only when the spool half RAN and filed nothing
        # (`attempted` present means a real drain ran — the `declined` /
        # `no_credential` / `dry_run` arms carry no such key, and `--no-spool`
        # leaves `spool` None). A log-only cadence must keep being able to clear a
        # standing failure; it is the spool's silence that proves nothing.
        spool_half = receipt.get("spool")
        # ⛔ IT STILL WRITES. Suppressing the write entirely froze the whole
        # record — `at` and the queue counts included — so the line reported a
        # stale backlog for ever, and the "self-healing" claim below was false on
        # the one box that matters: an EMPTY spool never attempts anything, so
        # `attempted == 0` is permanent there and a suppressed write would be
        # permanent too (measured: sweeps 3-5 over an empty spool kept the old
        # record and never advanced `at`). `_record_capture_status` already paid
        # for this shape in the other direction (#14423 cycle-8: a pass that wrote
        # nothing left the operator reading a stale obstruction) — the remedy is to
        # WRITE, carrying the verdict forward, not to skip.
        #
        # So `at`/counts refresh and only the VERDICT is held; and it is held only
        # while the spool still holds WORK THAT CAN STILL BE FILED (`filed == 0`
        # with work left is the backoff/deferral case that must not clear it). Once
        # nothing is left to file, the record clears: an empty spool is not proof of
        # health, but it is proof of nothing, and freezing a red on it would be the
        # false-block direction.
        #
        # ⛔ A PASS WITH NO EVIDENCE HOLDS THE VERDICT WHATEVER THE COUNTERS SAY.
        # Three shapes reach this with every counter at zero, and each one would
        # ERASE a recorded crash if the hold keyed on the counters alone:
        #
        #   * `held_by_claim` — returns BEFORE scanning (another drainer owns the
        #     spool), so it proves nothing; contention is routine (every SessionStart
        #     backgrounds a drain). `_flush_claimed`'s own comment says the same
        #     thing: "this pass observed nothing, and overwriting the holder's
        #     record with an empty one would erase the last thing actually known
        #     about the box".
        #   * `lost_claim` — set inside the entry loop, so entries existed; the pass
        #     simply stopped before touching them.
        #   * `targeted` — `--file <one>` examined ONE session and returned for every
        #     other entry with no counter at all, which is the path an operator uses
        #     WHILE investigating the red.
        #
        # ⚠️ `claim_unavailable` is NOT in that list, and putting it there was wrong:
        # those arms fall THROUGH to `_flush_claimed` (only `held_by_claim` returns
        # early), so the pass did scan. The obstruction is also durable — a
        # non-empty directory at the claim path persists until a human clears it — so
        # holding on it pinned `entry_failed` for ever on a spool with nothing left
        # to file (measured), the same false-BLOCK the key list below is careful
        # about.
        #
        # ⛔ `terminal` IS NOT WAITING WORK. A terminal entry was marked by a
        # PERMANENT refusal and is never retried (`_flush_one` skips it), so on a box
        # carrying one — the `window_shrunk`/too-large shape 55 of 292 measured
        # session files carry — `attempted` is 0 and `terminal` is 1 on every later
        # pass, and counting it pins the red for ever while naming the CRASH as the
        # cause.
        #
        # ⛔ `skipped` IS NOT A PER-PASS EVENT EITHER. `skipped` counts entries
        # ALREADY FILED that still sit on the spool until the ceiling prunes them
        # (`prune_spool` runs on the WRITE path, so a quiet box keeps them), which
        # makes `skipped > 0` persist across passes exactly like `terminal`.
        # Measured (review round 2): a filed-then-idle spool held `entry_failed`
        # indefinitely, and a LOG-half reason was held for ever over three fully
        # healthy passes. So the set is `deferred` (that entry is still on the spool
        # and can still be filed, however it failed — a transport outage lands there
        # without raising, #15053) plus `held_by_backoff` (a `entry_failed` entry
        # awaiting its next attempt — the honest signal) plus `held_back` MINUS its
        # probe refusals: `held_back` also counts `session verify` probes, which a
        # drain never files and `prune_spool` never evicts (it reaps nothing while
        # every candidate is undelivered), so a lingering probe would pin the red
        # for ever (measured).
        #
        # ⛔ AND THE HELD VERDICT MUST BE ONE THIS HALF CAN VOUCH FOR — only the
        # spool's own token. A held LOG-half reason (`node_unavailable`,
        # `no_header_id`, `http_401`) is by construction a cause the same sweep
        # re-derives for itself, and repeating a stale one tells the operator to
        # chase something already fixed while the condition actually pending is
        # named nowhere (measured: `node_unavailable` re-persisted with a healthy log
        # half and one entry in backoff). The spool half's own crash token needs the
        # hold because a quiet pass is no evidence about it; a log-half reason needs
        # none, because the log half reports itself on every sweep.
        held = None
        # ⛔ THE HOLD IS NOT GATED ON `receipt["ok"]` ANY MORE. It used to be, on the
        # reasoning that an `ok` receipt is the only pass that can "disprove" the
        # earlier verdict. That is true of the LOG half and false of the spool half:
        # a sweep whose log half failed AND whose spool half crashed used to
        # overwrite the arming record with the log reason (`node_unavailable`), and
        # because `_SPOOL_HOLD_REASONS` correctly refuses to carry a log token, the
        # next healed sweep wrote `{ok: true, reason: null}` over a crash-looping
        # spool. Measured with three real `run_sweep` passes: arm `entry_failed` ->
        # `node_unavailable` (log half down) -> `ok: true` with the crashed entry
        # still unfiled. So the hold runs on EVERY pass, and the spool-token +
        # freshness test below is what decides; a non-spool reason is still never
        # carried (the LOG half does not need the hold: its own reason is re-derived
        # on the next sweep, and a healthy `ok` receipt is evidence about it).
        #
        # Masking a LIVE log failure with the earlier crash token is deliberate and
        # consistent with the hoist above: the log condition survives on stderr and
        # in `--json` on its own sweep, while the crash is the thing a later pass can
        # no longer see at all.
        # ⛔ A PASS THAT DID NOT RUN THE SPOOL HALF IS NO EVIDENCE EITHER, and
        # leaving those shapes out was the largest hole in the first version of
        # this rule: `store-sync --no-spool` (the Pi extension's detached
        # backstop, spawned on EVERY session start against the SAME
        # `--cursor-dir` the health line reads) carries `spool: None`, and a
        # consent `declined` pass carries a dict with no `attempted` key. Both
        # arrive with `ok: true`, both used to fail the `isinstance`/`in` test
        # above and overwrite the record. Measured: a whole-spool sweep armed
        # `store-sync FAILED (entry_failed)`, the next `--no-spool` receipt
        # wrote `{ok: true, reason: null}` with the crashing entries still on the
        # spool — the false PASS this change exists to close, on the cadence that
        # runs most often.
        spool_ran = isinstance(spool_half, dict) and "attempted" in spool_half
        no_evidence = not spool_ran
        waiting = 0
        # ⛔ KEYED ON `filed`, NOT ON `attempted`. The question is "did this pass
        # PRODUCE EVIDENCE about the spool?" and only a FILING answers it: a pass
        # that attempted four entries and filed none (every POST deferred by a
        # transport outage — #15053's class, which lands in `deferred` and never
        # raises) observed exactly as little about the crash as a pass that
        # attempted nothing. Gating on `attempted` let it through, so the standing
        # `entry_failed` was replaced by `ok: true` with the crashing entries still
        # on the spool and no prior left for the next pass to hold — the false PASS
        # this file's hold exists to close. Measured (real writer, prior crash
        # armed, one following pass): `attempted=4, deferred=4, filed=0` →
        # `{ok: true, reason: null}`, and a `--file` pass that tried its one due
        # entry (`attempted=1, targeted=True`) did the same — contradicting the
        # documented behaviour of the targeted shape.
        targeted = spool_ran and bool(spool_half.get("targeted"))
        if spool_ran and (targeted or not spool_half.get("filed")):
            # ⛔ A TARGETED PASS IS NO EVIDENCE WHATEVER IT FILED. `--file
            # <one session>` computes a verdict for THAT session only, so it
            # proves nothing about the rest of the spool — that is what the
            # REACH table promises, and gating on `filed` alone broke the
            # promise for the shape an operator actually uses WHILE
            # investigating the red: measured, a targeted pass that FILED its
            # one target (`{attempted: 1, filed: 1, targeted: true}`) cleared a
            # standing whole-spool `entry_failed`, with the crashing entry still
            # unfiled on the spool. Forced here rather than left to the
            # `any(...)` arm below, because that arm is only consulted when
            # nothing was FILED — and this is precisely the pass that DID file.
            if targeted:
                no_evidence = True
            else:
                no_evidence = any(bool(spool_half.get(key)) for key in (
                    "held_by_claim", "lost_claim"))
            # ...and a pass that could not READ the spool has no evidence
            # either: `_scan_spool` returns no metas, so every counter above is
            # zero on a pass that examined nothing at all.
            if int(spool_half.get("spool_unreadable") or 0) > 0:
                no_evidence = True
            probes = int(spool_half.get("probe_refusals") or 0)
            # `deferred` belongs here: that entry is still on the spool and can
            # still be filed, so it is waiting work however it failed. `terminal`
            # and `skipped` deliberately do NOT (neither can ever be retried —
            # counting them pinned the red for ever).
            waiting = (int(spool_half.get("deferred") or 0)
                       + int(spool_half.get("held_by_backoff") or 0)
                       + max(int(spool_half.get("held_back") or 0) - probes, 0)
                       + int(spool_half.get("held_unresolved_destination") or 0)
                       + int(spool_half.get("held_unresolved_credential") or 0))
        if no_evidence or waiting > 0:
            prior = _prior_failure(target)
            if (prior is not None
                    and (str(prior.get("reason")) in _SPOOL_HOLD_REASONS
                         # ⛔ A spool-half RAISE (`run_sweep`'s `except Exception` arm)
                         # persists the exception TEXT — `OSError: [Errno 28] No space
                         # left on device` — which can never be a TOKEN, so the set
                         # above cannot match it and the next quiet pass ERASED it.
                         # Measured: pass1 `{ok: false, reason: 'OSError: …'}`, pass2
                         # `{filed: 0, attempted: 0, held_by_backoff: 1}` ->
                         # `{ok: true, reason: null}`, while the `entry_failed`
                         # control was held. Carried on its own marker rather than by
                         # widening the set, which would also carry LOG tokens — and
                         # those are correctly refused, because the log half
                         # re-derives its own reason on every sweep.
                         or prior.get("spool_raised"))
                    and _hold_is_fresh(prior)):
                held = prior
        if held is not None:
            payload["ok"] = False
            payload["reason"] = held.get("reason")
            # ⛔ THE AGE MUST BE CARRIED, NOT RE-STAMPED. `payload["at"]` is
            # `time.time()` — refreshed on EVERY write, held or not, because a stale
            # `at` would misreport the backlog. Ageing the verdict against that field
            # therefore measured the gap between two consecutive passes, never the
            # age of the verdict: on any cadence faster than the ceiling (including
            # the every-session `--no-spool` backstop this bound exists for) the gap
            # is ~0 and the bound NEVER fires. Measured with a fake clock at hourly
            # passes: the verdict was still pinned 12 h after it was armed, with
            # `at`-age 0.00 h at every step. So the first held write freezes the
            # prior `at` into `held_at`, and every later held write carries it.
            payload["held_at"] = held.get("held_at") or held.get("at") or payload["at"]
            # ⛔ AND THE CLASS MARKER MUST BE CARRIED WITH IT. `spool_raised` above is
            # computed from THIS receipt's spool half, which is quiet by construction on
            # a held pass (`filed: 0, attempted: 0, held_by_backoff: 1` carries no
            # `raised`), so the first held write published `spool_raised: false` — and
            # because the next pass reads the marker off the PRIOR RECORD, the hold could
            # not fire a second time. The raise's red therefore survived exactly two
            # passes: enough for the one-following-pass row to look green, not enough for
            # the bounded (6 h) hold the docs describe. Measured on the PRE-FIX tree with
            # the raise armed, reading the `ok` column of `sweep-status.json` across
            # successive writes — THE ARM, then three quiet passes: `[False, False, True,
            # True]`. The red is gone at the SECOND quiet pass. ⛔ TWO WAYS TO MISREAD THAT
            # ARRAY, and an earlier draft of this very comment got both wrong: its first
            # element is the ARM, not a quiet pass (so the three quiet passes alone are the
            # last three elements), and it is the `ok` column, NOT `spool_raised` — which
            # for that same run reads `[True, False, False, False]`, because the arm is the
            # one write that records `raised`. ⛔ AND `[False, True, True, True]` is NOT this
            # array minus its arm: it is a DIFFERENT run (an already-armed record followed
            # by four quiet passes). Against the `entry_failed` control's `[False, False,
            # False, False]`. Carrying it here makes a held record a faithful copy of the
            # class it holds.
            #
            # ⛔ AND THE CARRY MUST NOT OUTLIVE THE BOUND: it is inside `held is not None`,
            # so it only ever runs on a pass that is ALREADY holding, and the hold is
            # bounded by `_hold_is_fresh` against `held_at`. Measured with a fake clock on
            # the fixed tree: held through t+5h59, and at t+6h1 the pass publishes
            # `{ok: true, spool_raised: false}` — with NO `held_at` key at all, because that
            # key is assigned only inside the hold branch, so do not read its absence as a
            # `null` that a test can compare against. The marker is cleared once the bound
            # expires, so a recovered box cannot inherit a permanent red.
            payload["spool_raised"] = bool(payload["spool_raised"]
                                          or held.get("spool_raised"))
        tmp = _status_tmp_path(target)
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        # `write_text` uses the umask (0644), while the extension writes the
        # same file 0600 — so the SAME filename carried two modes, and the
        # COMMON one was the loose one. The directory is 0700 either way, so
        # this is consistency rather than exposure.
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        tmp.replace(target / "sweep-status.json")
    except OSError:
        pass


def main(args) -> int:
    """``tortoise store-sync`` — print a receipt; never raise into the CLI."""
    receipt = run_sweep(
        api_key=getattr(args, "api_key", None),
        api_url=getattr(args, "api_url", None),
        spool=not getattr(args, "no_spool", False),
        session_dir=getattr(args, "session_dir", None),
        cursor_dir=getattr(args, "cursor_dir", None),
        files=getattr(args, "file", None),
        max_files=getattr(args, "max_files", None),
        max_requests=getattr(args, "max_requests", None),
        dry_run=getattr(args, "dry_run", False),
        exclude_session_id=getattr(args, "exclude_session_id", None),
        config=getattr(args, "config", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(receipt, indent=1, sort_keys=True))
    else:
        log = receipt.get("log") or {}
        print(
            "store-sync: "
            f"{log.get('shipped', 0)} shipped, "
            f"{log.get('skipped', 0)} up to date, "
            f"{log.get('noTurns', 0)} awaiting a turn, "
            f"{log.get('shrunk', 0)} refused (shrunk window), "
            f"{log.get('deadLettered', 0)} dead-lettered, "
            f"{log.get('dropped', 0)} dropped"
        )
        for err in (log.get("errors") or [])[:10]:
            print(f"store-sync error: {err}", file=sys.stderr)
        # The durability signals must be VISIBLE on the human path too: a
        # production caller spawns this with stdio ignored, so a count that only
        # exists under --json is a count nobody reads.
        if log.get("cursorRecovered"):
            print(f"store-sync: cursor — {log['cursorRecovered']}", file=sys.stderr)
        if log.get("cursorWriteError"):
            print(f"store-sync: cursor write FAILED — {log['cursorWriteError']} "
                  "(the next run re-ships)", file=sys.stderr)
        if log.get("worker_status"):
            print(f"store-sync: log half not run — {log.get('detail', log.get('worker_status'))}",
                  file=sys.stderr)
        if log.get("withheld"):
            # The human path must name it too: the production caller discards
            # stdout, and a withheld batch that is only visible under `--json`
            # is a batch nobody is told about.
            print(f"store-sync: withheld — {log['withheld']} "
                  "(cursor retained; the turns ship when the server accepts them)",
                  file=sys.stderr)
        if receipt.get("spool"):
            print(f"store-sync: spool — {receipt['spool']}", file=sys.stderr)
        # #6388: the third leg reports on the human path too. It was persisted
        # in `sweep-status.json` and printed by `session drain`, but NEVER here —
        # so the Pi cadence (`store-sync --no-spool`, stdio ignored) and any
        # human `tortoise store-sync` got no line at all, including for `stuck`,
        # `held`, `unreadable` and `cursor_error`. A count that reaches only
        # `--json` is a count nobody reads.
        if receipt.get("session_events"):
            events = receipt["session_events"]
            if not isinstance(events, dict):
                events = {}
            if events.get("error"):
                print(f"store-sync: session-events FAILED — {events['error']}",
                      file=sys.stderr)
            elif events.get("status") in _EVENTS_NOT_DRAINED:
                print(f"store-sync: session-events not drained — "
                      f"{events.get('status')}: {events.get('detail', '')}",
                      file=sys.stderr)
            else:
                from tortoise.session_events_drain import format_progress

                print(format_progress(events), file=sys.stderr)
    if not getattr(args, "dry_run", False):
        # A `--dry-run` is a PLAN, not an outcome. `main` used to write the
        # status unconditionally, so a human running `tortoise store-sync
        # --dry-run` on a box whose real sweep had recorded `ok: false`
        # (no credential, no worker) turned it back into a HEALTHY status and
        # erased a failure that was still true and unaddressed.
        write_sweep_status(receipt, getattr(args, "cursor_dir", None))
    return 0 if receipt.get("ok") else 1
