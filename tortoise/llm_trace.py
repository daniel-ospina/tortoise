"""LLM request trace with a metadata-only mode (#16917 item 2).

Every chat-adapter call can leave one trace row (provider, model, token counts,
cache hits, latency, status). The mode is one env knob:

* ``TORTOISE_LLM_TRACE=off`` (default) — nothing is recorded; zero cost.
* ``TORTOISE_LLM_TRACE=metadata`` — usage/timing ONLY. Prompt, reply, request
  parameters and the error's message are never written; only the error's class
  name is kept. This is the mode an operator who must not store prompts turns
  on to keep usage history.
* ``TORTOISE_LLM_TRACE=full`` — the same row plus the prompt and reply, for
  debugging. A reader still gets previews from ``list_traces`` and must fetch
  the detail row with ``get_trace`` to see the bodies.

Unknown values fail CLOSED to ``off``: a typo never silently starts storing
prompts.

Rows are buffered in memory and appended to a JSONL file in batches by a
background thread (the OTel-buffered span pattern) so a slow disk never sits on
the model-call path. ``flush()`` writes the buffer synchronously.

Preview-list + detail-fetch: ``list_traces`` returns metadata-only previews
(never bodies); ``get_trace(trace_id)`` returns the stored row.
"""
from __future__ import annotations

import atexit
import collections
import functools
import json
import logging
import os
import threading
import time
from pathlib import Path

_logger = logging.getLogger("tortoise.llm_trace")

MODE_ENV = "TORTOISE_LLM_TRACE"
PATH_ENV = "TORTOISE_LLM_TRACE_PATH"
FLUSH_MS_ENV = "TORTOISE_LLM_TRACE_FLUSH_MS"

#: The closed set of modes. ``off`` is the default and the fail-closed fallback.
MODES = frozenset({"off", "metadata", "full"})

#: Bounded buffer: a stalled disk drops the OLDEST rows rather than growing
#: without limit in the process. Dropped rows are counted, never silent.
MAX_BUFFER = 5000
_BATCH_THRESHOLD = 100
_DEFAULT_FLUSH_MS = 500

#: The row fields a PREVIEW carries (``list_traces``). Anything that can quote
#: user content is absent by construction — the preview dict is built from this
#: allowlist, never by popping keys from the stored row.
_PREVIEW_KEYS = (
    "id", "ts", "provider", "model", "status", "error_type",
    "prompt_tokens", "completion_tokens", "cached_tokens", "total_tokens",
    "duration_ms",
)


@functools.lru_cache(maxsize=8)
def _warned_invalid(raw: str) -> None:
    _logger.warning(
        "%s=%r is not one of %s — LLM tracing stays OFF",
        MODE_ENV, raw, sorted(MODES))


def trace_mode() -> str:
    """The active mode: ``off`` | ``metadata`` | ``full`` (fail-closed)."""
    raw = (os.environ.get(MODE_ENV) or "").strip().lower()
    if not raw or raw in ("off", "0", "false", "no"):
        return "off"
    if raw in MODES:
        return raw
    _warned_invalid(raw)
    return "off"


def trace_path() -> Path:
    raw = (os.environ.get(PATH_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".tortoise" / "llm_trace.jsonl"


def _flush_interval_s() -> float:
    raw = (os.environ.get(FLUSH_MS_ENV) or "").strip()
    try:
        ms = float(raw) if raw else _DEFAULT_FLUSH_MS
    except ValueError:
        ms = _DEFAULT_FLUSH_MS
    return max(10.0, ms) / 1000.0


# ── buffered writer (OTel span-buffering shape) ────────────────────────────

_lock = threading.Lock()
_flusher_lock = threading.Lock()
_write_lock = threading.RLock()
_buffer: collections.deque = collections.deque()
_dropped = 0
_thread: threading.Thread | None = None
_wake = threading.Event()


def dropped_count() -> int:
    """Rows dropped because the buffer was full (a stalled disk)."""
    with _lock:
        return _dropped


def _ensure_flusher() -> None:
    global _thread
    with _flusher_lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(
            target=_flush_loop, name="tortoise-llm-trace", daemon=True)
        _thread.start()


def _flush_loop() -> None:
    while True:
        _wake.wait(_flush_interval_s())
        _wake.clear()
        flush()


def _enqueue(row: dict) -> None:
    global _dropped
    with _lock:
        if len(_buffer) >= MAX_BUFFER:
            _buffer.popleft()
            _dropped += 1
        _buffer.append(row)
        full = len(_buffer) >= _BATCH_THRESHOLD
    _ensure_flusher()
    if full:
        _wake.set()


def flush() -> int:
    """Write every buffered row to the JSONL file now; returns rows written.

    Best-effort: a disk failure logs and leaves the rows dropped (never
    retried forever, never raised into the model-call path), counts them in
    ``dropped_count()`` and returns 0 — a failed write never reports rows
    written. Writes are serialised so the background flusher and a synchronous
    caller cannot interleave into the same JSONL file.
    """
    global _dropped
    with _lock:
        if not _buffer:
            return 0
        rows = list(_buffer)
        _buffer.clear()
    with _write_lock:
        try:
            path = trace_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
                    fh.write("\n")
        except Exception as exc:  # noqa: BLE001 — tracing never breaks a call
            with _lock:
                _dropped += len(rows)
            _logger.warning(
                "llm_trace: flush to %s failed (%s) — %d row(s) lost",
                trace_path(), type(exc).__name__, len(rows))
            return 0
    return len(rows)


atexit.register(flush)


# ── recording ──────────────────────────────────────────────────────────────

def _int_or_none(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value != value or value in (float("inf"), float("-inf")):
        return None
    return int(value)


def _build_row(model, *, started, system, user, reply, error) -> dict:
    mode = trace_mode()
    prompt_tokens = completion_tokens = cached = None
    if error is None:
        prompt_tokens = _int_or_none(getattr(model, "last_prompt_tokens", None))
        completion_tokens = _int_or_none(
            getattr(model, "last_completion_tokens", None))
        cached = _int_or_none(getattr(model, "last_cache_hit_tokens", None))
    total = (prompt_tokens + completion_tokens
             if prompt_tokens is not None and completion_tokens is not None
             else None)
    row: dict = {
        "id": f"{int(time.time() * 1000)}-{os.urandom(4).hex()}",
        "ts": time.time(),
        "provider": getattr(model, "provider", None) or type(model).__name__,
        "model": getattr(model, "id", None),
        "status": "error" if error is not None else "success",
        "error_type": type(error).__name__ if error is not None else None,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached,
        "total_tokens": total,
        "duration_ms": (round((time.monotonic() - started) * 1000.0, 3)
                        if started is not None else None),
    }
    if mode == "full":
        row["input"] = {"system": system, "user": user}
        row["output"] = None if error is not None else reply
        if error is not None:
            row["error"] = f"{type(error).__name__}: {error}"
    return row


def record_call(model, *, started: float | None, system: str, user: str,
                reply: str | None, error: BaseException | None = None) -> str | None:
    """Record one call. Never raises and never blocks on disk.

    Returns the row id, or ``None`` when tracing is off or the record failed.
    """
    if trace_mode() == "off" or started is None:
        return None
    try:
        row = _build_row(model, started=started, system=system, user=user,
                         reply=reply, error=error)
        _enqueue(row)
        return row["id"]
    except Exception as exc:  # noqa: BLE001 — observability never breaks a call
        _logger.warning(
            "llm_trace: record failed (%s)", type(exc).__name__)
        return None


def call_started() -> float | None:
    """A monotonic start stamp when tracing is on, else ``None``."""
    return time.monotonic() if trace_mode() != "off" else None


def traced_complete(method):
    """Decorator for a chat adapter's ``complete(*, system, user, ...)``.

    Zero overhead in the default (``off``) mode: the wrapper does no work
    beyond the mode check. Captures latency and the error CLASS NAME; the
    adapter's own ``last_*`` token mirrors supply the counts on success.
    """
    @functools.wraps(method)
    def wrapper(self, *, system: str, user: str, **kwargs):
        started = call_started()
        if started is None:
            return method(self, system=system, user=user, **kwargs)
        try:
            reply = method(self, system=system, user=user, **kwargs)
        except Exception as exc:
            record_call(self, started=started, system=system, user=user,
                        reply=None, error=exc)
            raise
        record_call(self, started=started, system=system, user=user, reply=reply)
        return reply
    return wrapper


# ── readers: preview list + detail fetch ───────────────────────────────────

def _read_rows(path: Path | None = None) -> list[dict]:
    target = path or trace_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        _logger.warning(
            "llm_trace: read of %s failed (%s)", target, type(exc).__name__)
        return []
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def list_traces(limit: int = 50, *, path: Path | None = None) -> list[dict]:
    """PREVIEW rows (newest last) — metadata only, never prompt/reply bodies.

    A limit of 0 (or any non-positive value) returns no rows; ``None`` returns
    every stored row.
    """
    with _write_lock:
        flush()
        rows = _read_rows(path)
    if limit is not None:
        rows = rows[-limit:] if limit > 0 else []
    return [{k: row.get(k) for k in _PREVIEW_KEYS} for row in rows]


def get_trace(trace_id: str, *, path: Path | None = None) -> dict | None:
    """DETAIL fetch — the stored row, including bodies when ``full`` captured them."""
    with _write_lock:
        flush()
        for row in _read_rows(path):
            if row.get("id") == trace_id:
                return row
    return None


def reset_for_tests() -> None:
    """Drop the in-memory buffer and counters (tests only; never touches disk)."""
    global _dropped
    with _lock:
        _buffer.clear()
        _dropped = 0
    _wake.clear()
