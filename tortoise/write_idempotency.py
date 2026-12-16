"""#13173 Step 2 — optional write-surface idempotency keys.

Owner-approved 2026-12-16 (`daniel-ospina/tortoise#13173`,
`issuecomment-7775963781`): write surfaces may accept an optional
``idempotency_key`` so a client whose request was refused or lost at the
transport wait bound can replay it without minting a second Point or Operator.

This module reuses ``demand.idempotency_fingerprint`` for the stored identity
(a SHA-256 of the server-built scoped key, never the client's raw string, so
nothing in the ledger or a log line reveals or replays the key). It owns its
own ``WriteIdempotencyStore`` — it does NOT import ``identity_hold`` — but
models its claim → confirm lifecycle on ``identity_hold``'s
(``pending``/``claimed``/``resolved``, append-only last-line-wins log): a key
is claimed before the write, bound to the created result ONLY on success, and
released on failure so a retry after a real error can still write.

Scope is per ``(org_id, graph_id, operation, idempotency_key)``. An unkeyed
call (``idempotency_key=None`` / blank) NEVER touches the ledger and keeps 100%
of the pre-existing behaviour — in particular distinct unkeyed operators are
never folded together (`docs/architecture/CHOICE-SETS.md` §6.2).

⚠️ CONTRACT LIMITATION (payload binding): the fingerprint covers
``(org_id, graph_id, operation, idempotency_key)`` and NOT the request body or
arguments. Reusing one key for a DIFFERENT request replays the first result
verbatim (the key identifies the write attempt, not its payload) — it does not
refuse, so clients must not reuse a key for a different payload. An operation
names its arm (e.g. ``mcp.tortoise_link_entities.operator`` vs ``.edge``) so
the same key cannot replay across arms.

Concurrency contract:
* a replay of a RESOLVED key returns the stored result verbatim;
* a second request carrying the same key while the first is CLAIMED waits for
  the first to settle (then replays its result) instead of minting a duplicate;
* a PARTIAL record (primary write committed, a secondary step still pending,
  e.g. an about edge) is completed by exactly ONE retry — which claims the
  completion, finishes the secondary write and confirms — while concurrent
  retries wait and then replay the completed result;
* if the holder neither resolves nor releases within the wait window, the
  second request raises :class:`IdempotencyInFlight` (refused safely — nothing
  is minted);
* a COMPLETION claim (``phase == "complete"``, finishing a PARTIAL record's
  secondary write) left by a dead process is reclaimed when older than
  :data:`WRITE_IDEMPOTENCY_STALE_CLAIM_S`;
* a PRIMARY claim (``phase == "write"``) left by a dead process is NOT
  re-executed: the graph write may already have committed, so re-running it
  could mint a duplicate. A retry past the stale window raises
  :class:`IdempotencyAmbiguous` (fail closed) instead of minting again; the
  key stays ambiguous until the record expires after
  :data:`WRITE_IDEMPOTENCY_TTL_S` (the same retention window as a RESOLVED
  key), and a stale claimant's late confirm/release is refused by its
  per-claim ownership token (it can never erase or overwrite the reclaiming
  holder's result).

The durable store is an append-only JSONL log with a companion ``flock`` lock
file: same-process callers share one instance/lock, and cross-process callers
serialize claim/confirm/release through the file lock and re-read the log
before deciding. Records carry only the fingerprint, state, owner token and
result — never the raw key. Every record — RESOLVED, PARTIAL and CLAIMED —
expires after :data:`WRITE_IDEMPOTENCY_TTL_S` so an abandoned claim cannot
grow the JSONL forever; the log is compacted when pruning drops records
(including during a long-lived process).
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from tortoise.demand import idempotency_fingerprint as _demand_fingerprint

__all__ = [
    "IDEMPOTENCY_KEY_MAX_LEN",
    "WRITE_IDEMPOTENCY_COMPACT_TOMBSTONES",
    "WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S",
    "WRITE_IDEMPOTENCY_MAX_RECORDS",
    "WRITE_IDEMPOTENCY_STALE_CLAIM_S",
    "WRITE_IDEMPOTENCY_TTL_S",
    "IdempotencyAmbiguous",
    "IdempotencyInFlight",
    "IdempotencyStoreUnavailable",
    "WriteIdempotencyStore",
    "execute_idempotent",
    "fingerprint_for_write",
    "graph_identity_for_sdk",
    "normalize_idempotency_key",
    "open_store",
]

_logger = logging.getLogger(__name__)

#: Stripe's documented ceiling for an idempotency key (and the one enforced on
#: the REST door). Refused at the door rather than silently truncated.
IDEMPOTENCY_KEY_MAX_LEN = 255

#: How long a second request waits for a live holder to settle before refusing.
WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S = 30.0

#: A CLAIMED record older than this is treated as abandoned (process died).
WRITE_IDEMPOTENCY_STALE_CLAIM_S = 300.0

#: A RESOLVED record is retained for replay for this window (Stripe's documented
#: v1 idempotency retention is 24 h); expired records are pruned on load/access.
WRITE_IDEMPOTENCY_TTL_S = 86400.0

#: Hard cap on retained records in one process/ledger; the oldest RESOLVED
#: records are evicted past this bound (CLAIMED records are never evicted).
WRITE_IDEMPOTENCY_MAX_RECORDS = 10_000

#: Released tombstones before a rewrite compacts them (avoids rewriting the
#: whole ledger on every failed/aborted keyed write).
WRITE_IDEMPOTENCY_COMPACT_TOMBSTONES = 64

_STATE_CLAIMED = "claimed"
_STATE_PARTIAL = "partial"
_STATE_RESOLVED = "resolved"
_STATE_RELEASED = "released"


class IdempotencyInFlight(RuntimeError):
    """The same key is currently being written by a peer and did not settle."""


class IdempotencyAmbiguous(RuntimeError):
    """A stale primary write claim has an unknown commit outcome.

    Re-claiming it could mint a duplicate of a write that committed before the
    process died, so the key refuses instead of retrying blindly. Only a
    stale COMPLETION claim (primary result already stored) is auto-resumed.
    """


class IdempotencyStoreUnavailable(RuntimeError):
    """The ledger's cross-process lock could not be established.

    Fail-closed: an unlocked ledger must never be mutated, because two
    processes could both read "no record" and both mint for one key.
    """


def normalize_idempotency_key(value: Any) -> str:
    """Return the trimmed key, or ``""`` for an unkeyed call.

    Raises ``TypeError`` for a non-string and ``ValueError`` for a non-blank
    key over the length ceiling. ``None`` and a blank string are the unkeyed
    arm and keep all existing behaviour.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError("idempotency_key must be a string or None")
    key = value.strip()
    if not key:
        return ""
    if len(key) > IDEMPOTENCY_KEY_MAX_LEN:
        raise ValueError(
            f"idempotency_key must be at most {IDEMPOTENCY_KEY_MAX_LEN} characters")
    return key


def fingerprint_for_write(*, org_id: str, graph_id: str, operation: str,
                          idempotency_key: str) -> str:
    """Server-side, non-reversible identity of one keyed write scope.

    Reuses ``demand.idempotency_fingerprint`` so the stored value is the same
    SHA-256 fingerprint contract the ``/v1/demand`` route already uses, and
    never the client-supplied key itself.
    """
    key = normalize_idempotency_key(idempotency_key)
    if not key:
        raise ValueError("fingerprint_for_write requires a non-empty idempotency_key")
    raw = "\0".join((
        "write-idem:v1",
        str(org_id or ""),
        str(graph_id or ""),
        str(operation or ""),
        key,
    ))
    return _demand_fingerprint(raw)


def graph_identity_for_sdk(sdk: Any = None, *, graph_ref: str | None = None) -> str:
    """A stable graph-instance identity for scope isolation.

    Includes the target graph name/namespace AND the backend target (resolved
    DB path for embedded, hashed URI for remote) so the same key on two
    different local DB files or a changed DB target cannot replay across
    graphs. The URI is hashed, never stored raw.
    """
    graph = graph_ref
    db_uri = None
    db_path = None
    if sdk is not None:
        db_uri = getattr(sdk, "_db_uri", None)
        db_path = getattr(sdk, "_db_path", None)
        if not graph:
            graph = (getattr(sdk, "_graph_name", None)
                     or getattr(sdk, "_namespace", None)
                     or "default")
    else:
        db_uri = os.environ.get("TORTOISE_DB_URI") or None
        db_path = os.environ.get("TORTOISE_DB_PATH") or None
        graph = graph or "default"
    target = ""
    if db_uri:
        target = "uri:" + hashlib.sha256(str(db_uri).encode("utf-8")).hexdigest()[:16]
    elif db_path:
        target = "path:" + str(Path(str(db_path)).expanduser().resolve())
    return f"{graph}|{target}" if target else str(graph)


#: One instance per resolved path (like identity_hold.open_store), so two
#: callers cannot accidentally hold competing in-memory views of one log.
_STORES: dict[str, WriteIdempotencyStore] = {}
_STORES_LOCK = threading.RLock()


class WriteIdempotencyStore:
    """Thread-safe and flock-serialized claim/confirm ledger for keyed writes."""

    def __new__(cls, path: str | Path) -> WriteIdempotencyStore:
        resolved = str(Path(path).expanduser().resolve())
        with _STORES_LOCK:
            existing = _STORES.get(resolved)
            if existing is not None:
                return existing
            inst = super().__new__(cls)
            inst._initialised = False  # type: ignore[attr-defined]
            # Initialize UNDER the registry lock so a second caller can never
            # observe (or return) a half-built instance and race two locks/maps.
            inst._setup(Path(path))
            inst._initialised = True  # type: ignore[attr-defined]
            _STORES[resolved] = inst
            return inst

    def __init__(self, path: str | Path) -> None:
        # All construction is completed atomically in __new__ under _STORES_LOCK.
        return

    def _setup(self, path: Path) -> None:
        self.path = path
        self._lock_path = path.with_name(path.name + ".lock")
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._records: dict[str, dict[str, Any]] = {}
        self._tombstones = 0
        self._disk_sig: tuple[int, int] | None = None
        with self._process_lock():
            self._disk_sig = self._stat_sig()
            dropped = self._load_records_locked()
            if self._prune_locked(time.time()):
                dropped = True
            if dropped:
                self._rewrite_locked()

    # ── persistence ────────────────────────────────────────────────────────
    def _stat_sig(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    @contextlib.contextmanager
    def _process_lock(self) -> Iterator[None]:
        """Cross-process exclusion around log reads/mutations (POSIX flock)."""
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover - non-POSIX
            raise IdempotencyStoreUnavailable(
                "idempotency ledger cross-process lock unavailable on this platform") from exc
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(str(self._lock_path),
                         os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise IdempotencyStoreUnavailable(
                f"idempotency ledger lock unavailable: {exc}") from exc
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _sync_from_disk_locked(self) -> None:
        current = self._stat_sig()
        if current == self._disk_sig:
            return
        self._disk_sig = current
        dropped = self._load_records_locked()
        pruned = self._prune_locked(time.time())
        if dropped or pruned:
            self._rewrite_locked()

    def _load_records_locked(self) -> bool:
        """Read the log into memory; returns True if non-current lines existed."""
        dropped = False
        released_seen = 0
        records: dict[str, dict[str, Any]] = {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            self._records = records
            return False
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                dropped = True
                continue
            if not isinstance(rec, dict):
                dropped = True
                continue
            fp = rec.get("fingerprint")
            if not isinstance(fp, str) or not fp:
                dropped = True
                continue
            if rec.get("state") == _STATE_RELEASED:
                records.pop(fp, None)
                released_seen += 1
                dropped = True
            else:
                records[fp] = rec
        self._records = records
        self._tombstones = released_seen
        return dropped

    def _rewrite_locked(self, *, strict: bool = False) -> None:
        """Compact the append-only file to the live record set (best effort)."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = self.path.with_name(
                f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for rec in self._records.values():
                    fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
                fh.flush()
            os.replace(tmp, self.path)
            self._disk_sig = self._stat_sig()
            self._tombstones = 0
        except OSError as exc:
            if strict:
                raise IdempotencyStoreUnavailable(
                    f"idempotency ledger rewrite unavailable: {exc}") from exc
            _logger.warning("write-idempotency ledger compaction failed: %s", exc)

    def _append_locked(self, rec: dict[str, Any], *,
                       strict: bool = False) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A crash can leave a torn trailing line (no newline). Appending
            # directly would concatenate the next record onto it and lose BOTH
            # lines on reload — including a fresh CLAIMED record. Repair the
            # tail first (strict path rewrites; non-strict isolates with a
            # leading newline so the new record still parses).
            prefix = ""
            if self.path.exists() and self.path.stat().st_size > 0:
                with self.path.open("rb") as prober:
                    prober.seek(-1, os.SEEK_END)
                    if prober.read(1) != b"\n":
                        if strict:
                            self._rewrite_locked(strict=True)
                        else:
                            prefix = "\n"
            fd = os.open(str(self.path),
                         os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(prefix + json.dumps(rec, sort_keys=True, default=str) + "\n")
                fh.flush()
            self._disk_sig = self._stat_sig()
        except OSError as exc:
            if strict:
                # A CLAIMED record that cannot be persisted must fail closed
                # BEFORE any graph write: another process reading the log would
                # see no claim and could mint a duplicate for the same key.
                raise IdempotencyStoreUnavailable(
                    f"idempotency ledger append unavailable: {exc}") from exc
            # Post-write transitions stay best-effort (the graph write already
            # committed); the in-memory record serves same-process replay and
            # the failure is logged loudly, never silent.
            _logger.error(
                "write-idempotency ledger append failed (in-memory replay only): %s",
                exc)

    @staticmethod
    def _is_expired(rec: dict[str, Any], now: float) -> bool:
        state = rec.get("state")
        if state == _STATE_RESOLVED:
            stamp_key = "resolved_at"
        elif state == _STATE_PARTIAL:
            stamp_key = "partial_at"
        else:
            stamp_key = "claimed_at"
        try:
            stamp = float(rec.get(stamp_key))
        except (TypeError, ValueError):
            return True
        return (now - stamp) >= WRITE_IDEMPOTENCY_TTL_S

    def _prune_locked(self, now: float) -> bool:
        """Drop records past the TTL (any state), plus over-cap RESOLVED ones."""
        changed = False
        for fp, rec in list(self._records.items()):
            if self._is_expired(rec, now):
                self._records.pop(fp, None)
                changed = True
        if len(self._records) > WRITE_IDEMPOTENCY_MAX_RECORDS:
            resolved = sorted(
                ((float(r.get("resolved_at") or 0.0), fp)
                 for fp, r in self._records.items()
                 if r.get("state") == _STATE_RESOLVED))
            excess = len(self._records) - WRITE_IDEMPOTENCY_MAX_RECORDS
            for _ts, fp in resolved[:excess]:
                self._records.pop(fp, None)
                changed = True
        return changed

    def _set_locked(self, fp: str, rec: dict[str, Any], *,
                    strict: bool = False,
                    keep_on_error: bool = False) -> None:
        previous = self._records.get(fp)
        self._records[fp] = rec
        try:
            self._append_locked(rec, strict=strict)
        except BaseException:
            if not keep_on_error:
                if previous is None:
                    self._records.pop(fp, None)
                else:
                    self._records[fp] = previous
            raise
        self._condition.notify_all()

    def _prune_and_compact_locked(self) -> None:
        if self._prune_locked(time.time()):
            self._rewrite_locked()

    # ── claim / confirm / release ──────────────────────────────────────────
    def acquire(self, fingerprint: str, *,
                wait_s: float | None = None) -> tuple[str, Any]:
        """Claim ``fingerprint`` or replay its result.

        Returns:
        * ``("resolved", result)`` for a completed write;
        * ``("acquired", owner_token)`` for a fresh primary write;
        * ``("acquired_pending", (owner_token, result, pending))`` when a
          PARTIAL record needs its secondary write completed (exactly one
          retry gets this arm; concurrent retries wait then replay).

        Raises :class:`IdempotencyInFlight` if a live peer holds the claim for
        longer than the wait bound. The returned token must be passed to
        :meth:`confirm` / :meth:`release` / :meth:`mark_pending`; a stale
        claimant whose claim was reclaimed has its token rejected.
        """
        wait = (WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S
                if wait_s is None else float(wait_s))
        deadline = time.monotonic() + max(0.0, wait)
        with self._condition:
            while True:
                with self._process_lock():
                    self._sync_from_disk_locked()
                    self._prune_and_compact_locked()
                    rec = self._records.get(fingerprint)
                    state = rec.get("state") if rec else None
                    if rec is None or state == _STATE_RELEASED:
                        token = secrets.token_hex(12)
                        self._set_locked(fingerprint, {
                            "fingerprint": fingerprint,
                            "state": _STATE_CLAIMED,
                            "phase": "write",
                            "owner": token,
                            "claimed_at": time.time(),
                        }, strict=True)
                        return ("acquired", token)
                    if state == _STATE_RESOLVED:
                        return ("resolved", copy.deepcopy(rec.get("result")))
                    if state == _STATE_PARTIAL:
                        token = secrets.token_hex(12)
                        self._set_locked(fingerprint, {
                            **rec,
                            "state": _STATE_CLAIMED,
                            "phase": "complete",
                            "owner": token,
                            "claimed_at": time.time(),
                        }, strict=True)
                        return ("acquired_pending", (
                            token,
                            copy.deepcopy(rec.get("result")),
                            copy.deepcopy(rec.get("pending")),
                        ))
                    if state == _STATE_CLAIMED:
                        claimed_at = rec.get("claimed_at")
                        try:
                            age = time.time() - float(claimed_at)
                        except (TypeError, ValueError):
                            age = WRITE_IDEMPOTENCY_STALE_CLAIM_S
                        if age >= WRITE_IDEMPOTENCY_STALE_CLAIM_S:
                            # A stale COMPLETION claim (the primary result is
                            # already recorded) is safe to resume. A stale
                            # PRIMARY claim has an unknown commit outcome: do NOT
                            # hand out a fresh write claim (that could mint a
                            # duplicate of a write that committed before death).
                            if rec.get("phase") != "complete":
                                raise IdempotencyAmbiguous(
                                    "a previous attempt for this idempotency_key has an "
                                    "unknown commit outcome; reconcile before reusing the key")
                            token = secrets.token_hex(12)
                            new_rec = {
                                **rec,
                                "owner": token,
                                "claimed_at": time.time(),
                            }
                            self._set_locked(fingerprint, new_rec, strict=True)
                            return ("acquired_pending", (
                                token,
                                copy.deepcopy(rec.get("result")),
                                copy.deepcopy(rec.get("pending")),
                            ))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise IdempotencyInFlight(
                        "another request with this idempotency_key is still in flight")
                # Poll briefly so a holder in ANOTHER process (which cannot
                # notify this Condition) is still observed as resolved.
                self._condition.wait(timeout=min(remaining, 0.1))

    def mark_pending(self, fingerprint: str, result: Any, pending: dict,
                     *, owner: str | None = None) -> None:
        """Record a PARTIAL state after a primary write committed.

        ``pending`` carries the metadata needed to finish the secondary write
        on a retry; another retry will claim the completion exactly once.
        """
        with self._condition, self._process_lock():
            self._sync_from_disk_locked()
            rec = self._records.get(fingerprint)
            if rec is None or rec.get("state") != _STATE_CLAIMED:
                raise ValueError(
                    f"idempotency key {fingerprint[:12]!r} is not claimed")
            if owner is None or rec.get("owner") != owner:
                raise ValueError(
                    f"idempotency claim for {fingerprint[:12]!r} is no longer owned "
                    "by this caller")
            self._set_locked(fingerprint, {
                "fingerprint": fingerprint,
                "state": _STATE_PARTIAL,
                "result": result,
                "pending": pending,
                "partial_at": time.time(),
            }, strict=True, keep_on_error=True)

    def confirm(self, fingerprint: str, result: Any, *,
                owner: str | None = None) -> None:
        """Bind a claimed key to the result it created.

        Refuses to overwrite a RESOLVED record with a different result/id
        (mirroring ``identity_hold.HoldStore.confirm``) and refuses a stale
        claimant whose ownership token no longer matches the live claim.
        """
        with self._condition, self._process_lock():
            self._sync_from_disk_locked()
            rec = self._records.get(fingerprint)
            if rec is not None and rec.get("state") == _STATE_RESOLVED:
                old = rec.get("result")
                if old == result or (
                        isinstance(old, dict) and isinstance(result, dict)
                        and old.get("id") == result.get("id")):
                    self._condition.notify_all()
                    return
                raise ValueError(
                    f"idempotency key {fingerprint[:12]!r} is already resolved "
                    "to a different result; refusing to fork")
            if rec is None or rec.get("state") != _STATE_CLAIMED:
                raise ValueError(
                    f"idempotency key {fingerprint[:12]!r} is not claimed")
            if owner is None or rec.get("owner") != owner:
                raise ValueError(
                    f"idempotency claim for {fingerprint[:12]!r} is no longer owned "
                    "by this caller")
            self._set_locked(fingerprint, {
                "fingerprint": fingerprint,
                "state": _STATE_RESOLVED,
                "result": result,
                "resolved_at": time.time(),
            }, strict=True, keep_on_error=True)

    def release(self, fingerprint: str, owner: str | None = None) -> bool:
        """Return a CLAIMED key after a write that produced nothing.

        A completion claim over a PARTIAL record returns to PARTIAL (the point
        already committed; only the secondary write is retryable). Only a
        CLAIMED record owned by ``owner`` may be released; a RESOLVED record is
        terminal and a stale claimant cannot delete someone else's result.
        """
        with self._condition, self._process_lock():
            self._sync_from_disk_locked()
            rec = self._records.get(fingerprint)
            if rec is None or rec.get("state") != _STATE_CLAIMED:
                return False
            if owner is None or rec.get("owner") != owner:
                return False
            if rec.get("phase") == "complete":
                self._set_locked(fingerprint, {
                    "fingerprint": fingerprint,
                    "state": _STATE_PARTIAL,
                    "result": rec.get("result"),
                    "pending": rec.get("pending"),
                    "partial_at": time.time(),
                })
            else:
                self._records.pop(fingerprint, None)
                # Append a released tombstone (cheap); compact only when the
                # tombstone count crosses a threshold so a failure path does not
                # rewrite a large ledger on every request.
                self._append_locked({"fingerprint": fingerprint,
                                     "state": _STATE_RELEASED})
                self._tombstones += 1
                if self._tombstones >= WRITE_IDEMPOTENCY_COMPACT_TOMBSTONES:
                    self._rewrite_locked()
                self._condition.notify_all()
            return True

    def get(self, fingerprint: str) -> dict[str, Any] | None:
        with self._condition, self._process_lock():
            self._sync_from_disk_locked()
            self._prune_and_compact_locked()
            rec = self._records.get(fingerprint)
            return dict(rec) if rec else None

    def lookup_resolved(self, fingerprint: str) -> tuple[bool, Any]:
        """Fast non-blocking replay lookup: ``(True, result)`` when RESOLVED."""
        with self._condition, self._process_lock():
            self._sync_from_disk_locked()
            self._prune_and_compact_locked()
            rec = self._records.get(fingerprint)
            if rec is not None and rec.get("state") == _STATE_RESOLVED:
                return True, copy.deepcopy(rec.get("result"))
            return False, None


def open_store(root: str | Path | None = None) -> WriteIdempotencyStore:
    """Return the process-wide ledger for ``root`` (env-overridable)."""
    base = root or os.environ.get("TORTOISE_WRITE_IDEMPOTENCY_DIR") or (
        Path.home() / ".tortoise" / "write-idempotency")
    return WriteIdempotencyStore(Path(base) / "write-idempotency.jsonl")


def execute_idempotent(
    *,
    org_id: str,
    graph_id: str,
    operation: str,
    idempotency_key: str | None,
    write_fn: Callable[[], Any],
    should_cache: Callable[[Any], bool] | None = None,
    cache_transform: Callable[[Any], Any] | None = None,
    complete_pending: Callable[[Any, Any], Any] | None = None,
    store: WriteIdempotencyStore | None = None,
) -> Any:
    """Run ``write_fn`` under an optional idempotency key.

    Unkeyed calls are a direct pass-through — no claim, no store touch. A
    PARTIAL record is completed by exactly one caller through
    ``complete_pending(result, pending)``; when that callback is not supplied
    the claim is released and a RuntimeError is raised (never a second write).
    """
    key = normalize_idempotency_key(idempotency_key)
    if not key:
        return write_fn()
    fp = fingerprint_for_write(
        org_id=org_id, graph_id=graph_id, operation=operation,
        idempotency_key=key)
    ledger = store or open_store()
    state, payload = ledger.acquire(fp)
    if state == _STATE_RESOLVED:
        return payload
    if state == "acquired_pending":
        owner, partial_result, pending = payload
        owner = str(owner)
        if complete_pending is None:
            ledger.release(fp, owner)
            raise RuntimeError(
                "idempotency record is PARTIAL but no complete_pending handler was supplied")
        try:
            result = complete_pending(partial_result, pending)
        except BaseException:
            ledger.release(fp, owner)
            raise
        ledger.confirm(fp, result, owner=owner)
        return result
    owner = str(payload)
    try:
        result = write_fn()
    except BaseException:
        ledger.release(fp, owner)
        raise
    if cache_transform is not None:
        result = cache_transform(result)
    if should_cache is not None and not should_cache(result):
        ledger.release(fp, owner)
        return result
    ledger.confirm(fp, result, owner=owner)
    return result
