"""Session-scoped extraction receipts. The turn store always sees the full snapshot."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from difflib import SequenceMatcher
from pathlib import Path

_log = logging.getLogger(__name__)
_active = contextvars.ContextVar("capture_work", default=None)
_LEASE = 180
_hosted_probe = contextvars.ContextVar("hosted_probe", default=None)
# Lease releases must not be stranded when the awaiting request is cancelled
# or when the shared capture-write pool is busy.
_CLOSE_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="capture-checkpoint-close")
# #17817 (AT3): checkpoint ACQUISITION runs on its own process-lifetime lane,
# never `asyncio.to_thread`'s shared default executor. On the MCP surface the
# capture runs inside `asyncio.run(...)`, whose teardown calls
# `shutdown_default_executor()` — it BLOCKS until every default-executor thread
# finishes, so a checkpoint open parked on a slow pooled connection delayed the
# refusal/response by that stall (the same seam `_CLOSE_EXECUTOR` closed for
# releases). Long-lived, bounded, and not joined by any loop teardown.
_OPEN_EXECUTOR = ThreadPoolExecutor(
    # 4 workers: a checkpoint open is an unbounded await (connect + statements),
    # so the width is the capture path's concurrency headroom — 2 would
    # serialize concurrent captures behind a slow open (review P1).
    max_workers=4, thread_name_prefix="capture-checkpoint-open")


def dispose_checkpoint_executors() -> None:
    """Cancel queued checkpoint OPENS at shutdown (review P1).

    An open is an acquisition, so cancelling one queued is safe — it will be
    re-done on the next process. The CLOSE pool is deliberately NOT cancelled:
    it releases an extraction lease, which is durable work worth draining.
    """
    import contextlib

    with contextlib.suppress(Exception):
        _OPEN_EXECUTOR.shutdown(wait=False, cancel_futures=True)


if hasattr(threading, "_register_atexit"):
    threading._register_atexit(dispose_checkpoint_executors)
else:  # pragma: no cover — Python < 3.9
    import atexit

    atexit.register(dispose_checkpoint_executors)

# #17817 (Task 6): the checkpoint's Record bounds are SEPARATE from the live
# Record writer's, deliberately.
#
#   * `open_record` applies a transaction-local `statement_timeout` on the
#     connection it hands back (`RECORD_STATEMENT_TIMEOUT_MS`, 15 s) and the
#     checkpoint uses that ceiling: an extraction lease statement waits behind a
#     renewal or a concurrent turn append and is not a 2.5 s live write.
#   * the LIVE writer (`record_writer`) runs with `LIVE_WRITE_LOCK_TIMEOUT_MS`
#     (2.5 s) and `LIVE_WRITE_STATEMENT_TIMEOUT_MS` (5 s) — it must fail fast
#     because a refused live write has a retry path and a caller waiting.
#
# `statement_timeout` and `lock_timeout` are transaction-local
# (`set_config(..., true)`), so neither can leak into the live writer through a
# pooled connection: `open_record` re-arms its own statement value per
# transaction, `record_writer` arms its own before each write, and this module
# arms its own lock value below. A future change to the live writer's constants
# can therefore never silently tighten (or loosen) a checkpoint lease statement.
#
# ⚠️ `open_record` arms ONLY `statement_timeout`, so the checkpoint's
# `lock_timeout` is armed HERE, on the same transaction as its statement
# (#17882 review P2). "No lock bound" has to be ENFORCED rather than assumed:
# a role/pooler DEFAULT `lock_timeout` on the connection `_default_connect`
# hands back would abort a checkpoint lease statement on a lock, and a
# checkpoint that aborted on a lock drops the receipt for work that did land.
CHECKPOINT_STATEMENT_TIMEOUT_MS = 15_000
#: `lock_timeout = 0` (PostgreSQL's "wait forever"): armed transaction-locally
#: before every checkpoint statement — see `Store.execute`.
CHECKPOINT_LOCK_TIMEOUT_MS = 0


def submit_close(store):
    """Start a lease release that survives cancellation of its awaiter."""
    def _close():
        try:
            store.close()
        except Exception:
            _log.exception("capture checkpoint lease release failed")

    try:
        return _CLOSE_EXECUTOR.submit(_close)
    except Exception:
        _close()
        return None


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def delivery_key(record, turns):
    return _digest(
        [
            {k: v for k, v in record.items() if k != "created_at"},
            [(t["role"], t["content"]) for t in turns],
        ]
    )


class Superseded(ValueError):
    """An unfinished snapshot conflicts with a newer stored window."""


class Busy(RuntimeError):
    """Another process owns this session."""


class Store:
    """Short transactions, including while a model call is outstanding.

    The lease serializes *all* branches of a session (they share turn slots).
    Every write is fenced by a unique attempt token, including release.
    """

    def __init__(self, sdk, sid):
        from . import record_writer

        self.dsn = record_writer.record_dsn()
        self.sid = sid
        self.token = uuid.uuid4().hex
        self.stop = threading.Event()
        if self.dsn:
            tenant = sdk._pg_record_scope()
            if not tenant:
                raise RuntimeError("missing extraction checkpoint tenant")
            self.key = (*tenant, _digest(sid))
        else:
            db = getattr(sdk, "_db_path", None)
            root = Path(db).resolve().parent if db else Path.home() / ".tortoise"
            self.path = root / ".extraction.sqlite3"
            self.key = ("embedded", _digest(sdk._mutation_clock_scope()), _digest(sid))

    def execute(self, sql, args):
        if self.dsn:
            from .record_projection import scope_connection
            from .record_serve import open_record

            with closing(open_record(
                    self.dsn,
                    statement_timeout_ms=CHECKPOINT_STATEMENT_TIMEOUT_MS,
            )) as conn:
                with closing(scope_connection(conn, self.key[0])) as cur:
                    # #17882 review P2: arm the checkpoint's own lock bound on
                    # THIS transaction (never inheriting a session/pooler
                    # default) — `open_record` arms only `statement_timeout`.
                    cur.execute(
                        "SELECT set_config('lock_timeout', %s, true)",
                        (str(int(CHECKPOINT_LOCK_TIMEOUT_MS)),),
                    )
                    cur.fetchall()
                    cur.execute(
                        sql.replace("?", "%s").replace(
                            "clock_now", "EXTRACT(EPOCH FROM clock_timestamp())"
                        ),
                        args,
                    )
                    row = cur.fetchone()
                conn.commit()
                return row
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS extraction_checkpoints (
                org_id TEXT, graph_id TEXT, session_key TEXT, owner_token TEXT,
                expires_at REAL, progress TEXT DEFAULT '{}',
                PRIMARY KEY(org_id, graph_id, session_key))""")
            return conn.execute(
                sql.replace("clock_now", "CAST(strftime('%s','now') AS INTEGER)"), args
            ).fetchone()

    def read(self):
        if not self.dsn and not self.path.exists():
            return {}
        row = self.execute(
            """SELECT progress FROM extraction_checkpoints
            WHERE org_id=? AND graph_id=? AND session_key=?""",
            self.key,
        )
        if not row:
            return {}
        return json.loads(row[0]) if isinstance(row[0], str) else row[0]

    def discard_session(self):
        if self.dsn or self.path.exists():
            self.execute(
                """DELETE FROM extraction_checkpoints
                WHERE org_id=? AND graph_id=? AND session_key=?
                AND (expires_at <= clock_now OR owner_token=?) RETURNING 1""",
                (*self.key, self.token),
            )

    def acquire(self, wait):
        if not self.dsn:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.touch(mode=0o600, exist_ok=True)
        deadline = time.monotonic() + wait
        while True:
            row = self.execute(
                """
                INSERT INTO extraction_checkpoints
                    (org_id, graph_id, session_key, owner_token, expires_at)
                VALUES (?, ?, ?, ?, clock_now + ?)
                ON CONFLICT (org_id, graph_id, session_key) DO UPDATE SET
                    owner_token=excluded.owner_token, expires_at=excluded.expires_at
                WHERE extraction_checkpoints.expires_at <= clock_now
                RETURNING progress""",
                (*self.key, self.token, _LEASE),
            )
            if row:
                break
            if time.monotonic() >= deadline:
                raise Busy("session capture in progress")
            time.sleep(0.1)
        self.thread = threading.Thread(target=self.renew, daemon=True)
        self.thread.start()
        return json.loads(row[0]) if isinstance(row[0], str) else row[0]

    def update(self, clause, *args):
        if not self.execute(
            f"""UPDATE extraction_checkpoints SET {clause}
            WHERE org_id=? AND graph_id=? AND session_key=? AND owner_token=?
            AND expires_at > clock_now RETURNING 1""",
            (*args, *self.key, self.token),
        ):
            raise Busy("session capture lease expired")

    def renew(self):
        while not self.stop.wait(_LEASE / 3):
            try:
                self.update("expires_at=clock_now + ?", _LEASE)
            except Busy:
                _log.warning("capture lease lost during renewal")
                return
            except Exception:
                _log.exception("capture lease renewal failed; retrying")

    def close(self):
        self.stop.set()
        self.execute(
            """UPDATE extraction_checkpoints SET owner_token=NULL, expires_at=0
            WHERE org_id=? AND graph_id=? AND session_key=? AND owner_token=?
            RETURNING 1""",
            (*self.key, self.token),
        )


# Only entire, value-free status lines qualify. A changed failure, outcome,
# number, quotation, or any additional sentence breaks the run.
_POLL = re.compile(
    r"(?:waiting for (?:ci|checks)|(?:re)?checking (?:ci|checks)|retrying (?:ci|checks|the build))[.!…]*",
    re.I,
)


def delta(turns, previous):
    from .extractor_v2 import _extract_source_identity

    hashes = [
        _digest([_extract_source_identity(t), t.get("id"), t["role"], t["content"]]) for t in turns
    ]
    reused = set()
    matcher = SequenceMatcher(None, previous, hashes, autojunk=False)
    for _, start, size in matcher.get_matching_blocks():
        reused.update(range(start, start + size))
    # A reorder can move an intact block outside the monotone overlap.
    # Consume only unmatched occurrences, never a set of distinct strings.
    remaining = Counter(previous) - Counter(hashes[i] for i in reused)
    for i, fingerprint in enumerate(hashes):
        if i not in reused and remaining[fingerprint]:
            reused.add(i)
            remaining[fingerprint] -= 1
    skipped = set()
    for i, turn in enumerate(turns):
        if (
            i
            and turn["role"] == turns[i - 1]["role"] == "assistant"
            and turn["content"] == turns[i - 1]["content"]
            and _POLL.fullmatch(turn["content"].strip())
        ):
            skipped.add(i)
    view = [dict(t, content="") if i in reused or i in skipped else t for i, t in enumerate(turns)]
    return hashes, view, reused, skipped - reused


class Work:
    def __init__(self, sdk, sid, wait):
        self.store = Store(sdk, sid)
        self.read_only = wait is None
        self.data = self.store.read() if self.read_only else self.store.acquire(wait)
        self.context = ""
        self.stats = {}
        self.pending = None
        self.delivery = None
        self.obsolete = False

    def plan(self, turns, existed, lane, branch=None, *, legacy=None,
             failed_prior=False, prior_capture_ok=None):
        from .ep_visibility import current_ep_visibility_scope
        from .sdk import _redact_turn_contents, _v2_extractor_version_token

        # A cold projection can miss a real session. A deleted session
        # must never lend a receipt to a new use of its identifier.
        if not existed and self.data and (
            not self.store.dsn or not self.store.execute(
                "SELECT 1 FROM public.session WHERE org_id=? AND graph_id=? AND node_key=?",
                (*self.store.key[:2], self.store.sid),
            )
        ):
            self.data.clear()
        visibility = current_ep_visibility_scope()
        self.access = _digest(sorted(visibility) if visibility is not None else None)
        self.scope = _digest([branch, _v2_extractor_version_token()])
        prior = self.data.get(self.scope, {})
        if not self.data and legacy is not None:
            baseline = legacy(turns)
            if baseline:
                proven = delta(baseline, [])[0]
                receipt = _digest(proven)
                prior = {"done": proven, "receipts": [receipt]}
                self.data["latest"] = [self.scope, receipt]
                self.data[self.scope] = prior
        previous = prior.get("done", [])
        hashes, view, reused, noise = delta(turns, previous)
        self.snapshot = _digest(hashes)
        retry_failed_window = False
        if self.snapshot in prior.get("receipts", []):
            self.obsolete = self.data.get("latest") != [self.scope, self.snapshot]
            if failed_prior and not self.obsolete:
                # The graph records the current window's attempt as failed:
                # re-extract the whole window instead of replaying its receipt.
                hashes, view, reused, noise = delta(turns, [])
                retry_failed_window = True
            else:
                # Returning to an already processed branch after compaction.
                reused = set(range(len(turns)))
                view = [dict(t, content="") for t in turns]
                noise = set()
        self.pending = prior.get("pending", {}).get(self.snapshot)
        retry = self.pending is not None
        if retry and self.data.get("latest") != [self.scope, self.snapshot]:
            # Unfinished evidence is still pending. Never attach it to the
            # newer Source or overwrite that Source with a stale transcript.
            raise Superseded("Capture superseded. Resubmit the current session window.")
        if retry:
            # Earlier windows may have rolled off since this failed attempt.
            # Only its outstanding occurrences can still need extraction.
            for i in self.pending["completed"]:
                reused.add(i)
                view[i] = dict(turns[i], content="")
        fresh = [i for i, t in enumerate(view) if t["content"]]
        context = sorted(i for i in reused if fresh and i < fresh[0])[-3:]
        if context:
            safe, _ = _redact_turn_contents([turns[i] for i in context])
            self.context = json.dumps([[t["role"], t["content"][-600:]] for t in safe])
        self.hashes = hashes
        self.fresh = {str(i): hashes[i] for i in fresh}
        if not retry:
            self.pending = {
                "chunks": {},
                "completed": sorted(reused),
                "outstanding": self.fresh.copy(),
            }
        from .extractor_v2 import _chunk_token_estimate

        self.stats = {
            "retry": int(retry),
            "reused_input_tokens_estimate": sum(
                _chunk_token_estimate(turns[i]["content"]) for i in reused
            ),
            "fresh_input_tokens_estimate": sum(
                _chunk_token_estimate(turns[i]["content"]) for i in fresh
            ),
            "fresh_spans": len(fresh),
            "reused_spans": len(reused),
            "skipped_noise": len(noise),
            "reused_tokens": 0,
            "fresh_tokens": 0,
        }
        # Legacy successes without a receipt retain the historical no-op.
        self.continuation = bool(
            lane in (None, "v2")
            and (self.data or legacy is not None)
            and fresh
            # Legacy capture_ok=None keeps the historical replay for a pending
            # retry unless a completed extraction proposal is waiting to be
            # integrated; only a recorded failure (False) or a growing
            # delivery otherwise continues.
            and not (
                retry and prior_capture_ok is None
                and not self.pending.get("proposal")
            )
        )
        self.complete = (
            not retry_failed_window and bool(prior.get("done")) and not fresh
        )
        self.identical = prior.get("done") == hashes or (
            not self.obsolete and self.snapshot in prior.get("receipts", [])
        )
        self.reframe = self.complete and not self.obsolete and not self.identical
        self.partial_input = bool(reused or noise)
        self.reused = reused
        _log.info("capture_delta %s", json.dumps(self.stats))
        return view

    def save(self):
        try:
            self.store.update("progress=?", json.dumps(self.data, allow_nan=False))
        except Exception as exc:
            # Checkpoint persistence is additive: a store or lease failure must
            # not turn a landed capture or a billed extraction into an error.
            _log.warning("capture checkpoint save failed (%s): %s",
                         type(exc).__name__, exc)

    def begin(self):
        self.data["latest"] = [self.scope, self.snapshot]
        scope = self.data.setdefault(self.scope, {})
        scope.setdefault("pending", {})[self.snapshot] = self.pending
        self.save()

    def record_window(self):
        """A reordering or compaction changes the live window without new evidence."""
        self.data["latest"] = [self.scope, self.snapshot]
        self.data["delivery"] = self.delivery
        scope = self.data[self.scope]
        if self.snapshot not in scope.setdefault("receipts", []):
            scope["receipts"].append(self.snapshot)
        self.save()

    def commit(self):
        scope = self.data[self.scope]
        scope["done"] = self.hashes
        # A larger successful delivery can finish an earlier failed one.
        # Retire its cached payload and fence its delayed retries as well.
        integrated = Counter(self.fresh.values())
        for key, pending in list(scope["pending"].items()):
            if key == self.snapshot:
                del scope["pending"][key]
                continue
            available = integrated.copy()
            outstanding = pending["outstanding"]
            for index, fingerprint in list(outstanding.items()):
                if available[fingerprint]:
                    available[fingerprint] -= 1
                    pending["completed"].append(int(index))
                    del outstanding[index]
            if not outstanding:
                scope.setdefault("receipts", []).append(key)
                del scope["pending"][key]
        self.record_window()
        _log.info("capture_integrated %s", json.dumps(self.stats))

    def proposal(self, vocabulary, call):
        """Resume an interrupted graph commit without replaying billed usage.

        Only a complete proposal may bypass extraction. A partial result
        retains its successful stages and runs downstream validation again.
        The SDK still performs its permission and dedup checks on every write.
        """
        from .extractor_v2 import _empty_llm_stats

        key = _digest([self.access, vocabulary, self.context, sorted(self.reused)])
        saved = self.pending.get("proposal")
        if saved and saved["key"] == key:
            out = saved["result"]
            llm = (out.get("stats") or {}).get("llm") or {}
            self.stats["reused_tokens"] += sum(
                llm.get(k) or 0 for k in ("prompt_tokens", "completion_tokens")
            )
            return {**out, "stats": {"llm": _empty_llm_stats()}}
        out = call()
        llm = (out.get("stats") or {}).get("llm") or {}
        self.stats["fresh_tokens"] = sum(
            llm.get(k) or 0 for k in ("prompt_tokens", "completion_tokens")
        )
        if not out.get("errors") and out.get("payload"):
            self.pending["proposal"] = {"key": key, "result": json.loads(json.dumps(out))}
            self.save()
        return out

    def stage(self, name, inputs, call, stats):
        key = _digest([name, inputs, self.context, self.access])
        chunks = self.pending["chunks"]
        if key in chunks:
            result, tokens = chunks[key]
            self.stats["reused_tokens"] += tokens
            return result
        result = call()
        tokens = sum(stats.get(k) or 0 for k in ("prompt_tokens", "completion_tokens"))
        self.stats["fresh_tokens"] += tokens
        if result and not stats.get("partial") and not stats.get("truncated"):
            chunks[key] = [json.loads(json.dumps(result)), tokens]
            self.save()
        return result


def stage(name, inputs, call, stats):
    work = _active.get()
    if work is None or work.pending is None:
        return call()
    return work.stage(name, inputs, call, stats)


def prior_context():
    work = _active.get()
    if work is None or not work.context:
        return ""
    from .extractor_v2 import _render_untrusted_block

    return _render_untrusted_block("PRIOR CONTEXT", work.context) + "\n\n"


def serialized(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        token = _active.set(None)
        try:
            return fn(*args, **kwargs)
        finally:
            work = current()
            _active.reset(token)
            if work:
                try:
                    work.store.close()
                except Exception:
                    _log.exception("capture checkpoint lease release failed")

    return run


def _record_scope_missing(sdk):
    from .record_writer import RECORD_DSN_ENV

    # When record writes cannot resolve a tenant, leave refusal and failure
    # accounting to the journal writer. Never checkpoint that capture locally.
    return bool(os.environ.get(RECORD_DSN_ENV, "").strip()) and sdk._pg_record_scope() is None


def _open_work(sdk, sid, wait):
    """Acquire checkpoint work, or None when the record store cannot serve it.

    The checkpoint is additive: capture keeps its pre-checkpoint path instead of
    adding a new failure mode. Lease contention (Busy) still propagates.
    """
    try:
        return Work(sdk, sid, wait)
    except Busy:
        raise
    except Exception as exc:
        _log.warning(
            "capture checkpoint unavailable (%s): %s; continuing without checkpoints",
            type(exc).__name__, exc)
        return None


def open_sdk(sdk, sid):
    if _record_scope_missing(sdk):
        return
    if os.environ.get("TORTOISE_SESSION_EXTRACTOR") != "m2":
        work = _open_work(sdk, sid, 60)
        if work is not None:
            _active.set(work)


def legacy_window(proj, sid, turns):
    """Prove an integrated prefix using only the supplied text and Source digest.

    A former replay could replace stored turns without advancing the Source.
    Reading those turns as a baseline would discard the update a second time.
    """
    from .sdk import _redact_turn_contents, _session_llm_transcript

    rows = proj.g.ro_query(
        "MATCH (src:Source {url:$url}) RETURN src.contentHash",
        params={"url": f"session:{sid}"},
    ).result_set
    if len(rows) != 1 or not rows[0][0]:
        return None
    digest = hashlib.sha256()
    found = 0
    separator = b""
    for i, turn in enumerate(_redact_turn_contents(turns)[0]):
        line, _ = _session_llm_transcript([turn])
        if line:
            digest.update(separator)
            separator = b"\n"
            digest.update(line.encode())
        if digest.hexdigest() == rows[0][0]:
            found = i + 1
    return turns[:found]


def delete_session(sdk, sid, remove):
    """Hold the capture lease through deletion, including 404 reconciliation."""
    if _record_scope_missing(sdk):
        return remove()
    store = Store(sdk, sid)
    store.acquire(0)
    try:
        # Erase intermediates before the first irreversible graph operation.
        # A failed cleanup after this can leave only an empty lease row.
        store.update("progress=?", "{}")
        result = remove()
    except BaseException:
        try:
            store.close()
        except Exception:
            _log.exception("capture checkpoint lease release failed")
        raise
    store.stop.set()
    try:
        store.discard_session()
    except Exception as exc:
        _log.warning("Session checkpoint cleanup incomplete (%s)", type(exc).__name__)
    return result


def current():
    return _active.get()


def hosted(fn):
    @functools.wraps(fn)
    async def run(body, request, org, slot, *args, **kwargs):
        token = _active.set(None)
        probe = _hosted_probe.set(kwargs.get("gate_only", False))
        try:
            return await fn(body, request, org, slot, *args, **kwargs)
        finally:
            work = current()
            _active.reset(token)
            _hosted_probe.reset(probe)
            if work and not work.read_only:
                if (
                    slot is not None
                    and getattr(slot, "_session_key", None)
                    and (
                        (slot._handed_off and not slot._done)
                        or not slot._tail_done
                        or slot._pending_holds
                    )
                ):
                    slot.checkpoint = work
                else:
                    release = submit_close(work.store)
                    if release is not None and not release.done():
                        try:
                            await asyncio.shield(asyncio.wrap_future(release))
                        except asyncio.CancelledError:
                            # The release is already running on its own worker;
                            # cancellation must not strand the lease.
                            raise

    return run


async def open_hosted(sdk, sid):
    preflight = _hosted_probe.get()
    if preflight is None or os.environ.get("TORTOISE_SESSION_EXTRACTOR") == "m2":
        return
    if _record_scope_missing(sdk):
        return
    # #17817 (AT3): acquisition on the dedicated checkpoint-open lane — never
    # the `asyncio.run()` default executor (never joined by loop teardown).
    try:
        from .monitoring import confine_context

        future = _OPEN_EXECUTOR.submit(
            confine_context(_open_work), sdk, sid, None if preflight else 1)
    except RuntimeError:  # pragma: no cover - executor shut down at exit
        return
    task = asyncio.ensure_future(asyncio.wrap_future(future))
    try:
        work = await asyncio.shield(task)
    except asyncio.CancelledError:

        def cleanup(done):
            if not preflight and not done.cancelled() and not done.exception():
                acquired = done.result()
                if acquired is not None:
                    submit_close(acquired.store)

        task.add_done_callback(cleanup)
        raise
    if work is not None:
        _active.set(work)
        return work
