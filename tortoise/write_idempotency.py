"""#13173 Step 2 — optional write-surface idempotency keys.

Owner-approved 2026-12-16 (`daniel-ospina/tortoise#13173`,
`issuecomment-7775963781`): write surfaces may accept an optional
``idempotency_key`` so a client whose request was refused or lost at the
transport wait bound can replay it without minting a second Point or Operator.

This module reuses the two contracts the issue named:

* ``demand.idempotency_fingerprint`` — the stored identity is a SHA-256 of the
  server-built scoped key, never the client's raw string, so nothing in the
  ledger (or a log line) reveals or replays the key; and
* ``identity_hold``'s claim → confirm lifecycle (``pending``/``claimed``/
  ``resolved``, append-only last-line-wins log) — a key is claimed before the
  write, bound to the created result ONLY on success, and released on failure
  so a retry after a real error can still write.

Scope is per ``(org_id, graph_id, operation, idempotency_key)``. An unkeyed
call (``idempotency_key=None`` / blank) NEVER touches the ledger and keeps 100%
of the pre-existing behaviour — in particular distinct unkeyed operators are
never folded together (`docs/architecture/CHOICE-SETS.md` §6.2).

Concurrency contract:
* a replay of a RESOLVED key returns the stored result verbatim;
* a second request carrying the same key while the first is CLAIMED waits for
  the first to settle (then replays its result) instead of minting a duplicate;
* if the holder neither resolves nor releases within the wait window, the
  second request raises :class:`IdempotencyInFlight` (refused safely — nothing
  is minted);
* a claim left by a dead process is reclaimed when older than
  :data:`WRITE_IDEMPOTENCY_STALE_CLAIM_S`.

The durable store is process-local (one instance per resolved path, like
``identity_hold.HoldStore``); cross-process exclusion is not claimed. The file
is an append-only JSONL log whose records carry only the fingerprint, state and
result — never the raw key.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tortoise.demand import idempotency_fingerprint as _demand_fingerprint

__all__ = [
    "IDEMPOTENCY_KEY_MAX_LEN",
    "WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S",
    "WRITE_IDEMPOTENCY_MAX_RECORDS",
    "WRITE_IDEMPOTENCY_STALE_CLAIM_S",
    "WRITE_IDEMPOTENCY_TTL_S",
    "IdempotencyInFlight",
    "WriteIdempotencyStore",
    "execute_idempotent",
    "fingerprint_for_write",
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

_STATE_CLAIMED = "claimed"
_STATE_RESOLVED = "resolved"
_STATE_RELEASED = "released"


class IdempotencyInFlight(RuntimeError):
    """The same key is currently being written by a peer and did not settle."""


def normalize_idempotency_key(value: Any) -> str:
    """Return the trimmed key, or ``""`` for an unkeyed call.

    Raises ``TypeError`` for a non-string and ``ValueError`` for an empty-after-
    strip key that is not ``None`` or over the length ceiling. ``None`` and a
    blank string are the unkeyed arm and keep all existing behaviour.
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


#: One instance per resolved path (like identity_hold.open_store), so two
#: callers cannot accidentally hold competing in-memory views of one log.
_STORES: dict[str, WriteIdempotencyStore] = {}
_STORES_LOCK = threading.RLock()


class WriteIdempotencyStore:
    """Thread-safe, append-only claim/confirm ledger for keyed writes."""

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
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    # ── persistence ────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return
        dropped = False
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
                self._records.pop(fp, None)
                dropped = True
            else:
                self._records[fp] = rec
        if self._prune_locked(time.time()):
            dropped = True
        if dropped:
            self._rewrite_locked()

    def _rewrite_locked(self) -> None:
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
        except OSError as exc:
            _logger.warning("write-idempotency ledger compaction failed: %s", exc)

    def _append(self, rec: dict[str, Any]) -> None:
        # Persistence is best-effort after the durable graph write has already
        # committed: an unwritable state dir must not turn a successful write
        # into a 500. The in-memory record still serves same-process replay.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(str(self.path),
                         os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
                fh.flush()
        except OSError as exc:
            _logger.warning(
                "write-idempotency ledger append failed (in-memory replay still works): %s",
                exc)

    @staticmethod
    def _is_expired(rec: dict[str, Any], now: float) -> bool:
        if rec.get("state") != _STATE_RESOLVED:
            return False
        try:
            resolved_at = float(rec.get("resolved_at"))
        except (TypeError, ValueError):
            return True
        return (now - resolved_at) >= WRITE_IDEMPOTENCY_TTL_S

    def _prune_locked(self, now: float) -> bool:
        """Drop expired/over-cap RESOLVED records; never evict a CLAIMED one."""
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

    def _set(self, fp: str, rec: dict[str, Any]) -> None:
        self._records[fp] = rec
        self._append(rec)
        self._condition.notify_all()

    # ── claim / confirm / release ──────────────────────────────────────────
    def acquire(self, fingerprint: str, *,
                wait_s: float | None = None) -> tuple[str, Any]:
        """Claim ``fingerprint`` or replay its result.

        Returns ``("resolved", result)`` for a completed write, or
        ``("acquired", None)`` when this caller now owns the claim. Raises
        :class:`IdempotencyInFlight` if a live peer holds the claim for longer
        than the wait bound.
        """
        wait = (WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S
                if wait_s is None else float(wait_s))
        deadline = time.monotonic() + max(0.0, wait)
        with self._condition:
            self._prune_locked(time.time())
            while True:
                rec = self._records.get(fingerprint)
                if rec is None or rec.get("state") == _STATE_RELEASED:
                    self._set(fingerprint, {
                        "fingerprint": fingerprint,
                        "state": _STATE_CLAIMED,
                        "claimed_at": time.time(),
                    })
                    return ("acquired", None)
                if rec.get("state") == _STATE_RESOLVED:
                    return ("resolved", copy.deepcopy(rec.get("result")))
                if rec.get("state") == _STATE_CLAIMED:
                    claimed_at = rec.get("claimed_at")
                    try:
                        age = time.time() - float(claimed_at)
                    except (TypeError, ValueError):
                        age = WRITE_IDEMPOTENCY_STALE_CLAIM_S
                    if age >= WRITE_IDEMPOTENCY_STALE_CLAIM_S:
                        # The holder is gone (or the claim predates timestamps):
                        # reclaim rather than leave the key wedged forever.
                        self._set(fingerprint, {
                            "fingerprint": fingerprint,
                            "state": _STATE_CLAIMED,
                            "claimed_at": time.time(),
                        })
                        return ("acquired", None)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise IdempotencyInFlight(
                            "another request with this idempotency_key is still in flight")
                    self._condition.wait(timeout=remaining)
                    continue
                # Unknown state: treat as a fresh, claimable record.
                self._set(fingerprint, {
                    "fingerprint": fingerprint,
                    "state": _STATE_CLAIMED,
                    "claimed_at": time.time(),
                })
                return ("acquired", None)

    def confirm(self, fingerprint: str, result: Any) -> None:
        """Bind a claimed key to the result it created."""
        with self._condition:
            self._set(fingerprint, {
                "fingerprint": fingerprint,
                "state": _STATE_RESOLVED,
                "result": result,
                "resolved_at": time.time(),
            })

    def release(self, fingerprint: str) -> bool:
        """Return a CLAIMED key after a write that produced nothing."""
        with self._condition:
            rec = self._records.get(fingerprint)
            if rec is None:
                return False
            self._records.pop(fingerprint, None)
            self._append({"fingerprint": fingerprint,
                          "state": _STATE_RELEASED})
            self._condition.notify_all()
            return True

    def get(self, fingerprint: str) -> dict[str, Any] | None:
        with self._condition:
            self._prune_locked(time.time())
            rec = self._records.get(fingerprint)
            return dict(rec) if rec else None

    def lookup_resolved(self, fingerprint: str) -> tuple[bool, Any]:
        """Fast non-blocking replay lookup: ``(True, result)`` when resolved."""
        with self._condition:
            self._prune_locked(time.time())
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
    store: WriteIdempotencyStore | None = None,
) -> Any:
    """Run ``write_fn`` under an optional idempotency key.

    Unkeyed calls are a direct pass-through — no claim, no store touch.
    """
    key = normalize_idempotency_key(idempotency_key)
    if not key:
        return write_fn()
    fp = fingerprint_for_write(
        org_id=org_id, graph_id=graph_id, operation=operation,
        idempotency_key=key)
    ledger = store or open_store()
    state, stored = ledger.acquire(fp)
    if state == _STATE_RESOLVED:
        return stored
    try:
        result = write_fn()
    except BaseException:
        ledger.release(fp)
        raise
    if should_cache is not None and not should_cache(result):
        ledger.release(fp)
        return result
    ledger.confirm(fp, result)
    return result
