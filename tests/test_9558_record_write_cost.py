"""#9558 (R10) — the record write path stops paying per record.

WHAT THIS PINS, and what each pin would RED on.

The issue names three indicators. Two are mechanisms and one is a measurement;
the measurement lives in `docs/evidence/9558-record-write-cost/` (one probe run
against two trees) because a wall-clock number asserted in a test rots into a
pass. These tests pin the MECHANISMS that number came from, plus the properties
the issue's own verification checklist makes non-negotiable:

* **S6 — a cached column map cannot diverge from the live schema silently.** The
  cache is keyed on each migration file's `(name, mtime_ns, size, inode, ctime_ns)`,
  so an edit,
  an addition and a removal are all cache MISSES. Reverting `table_columns` to a
  single unconditional module-level memo reds
  `test_an_edited_migration_is_seen_immediately` and
  `test_a_removed_migration_is_seen_and_restores_the_error`.
* **S2 — pooling does not change the write order and introduces no bypass.** The
  live door still runs `record_projection.replay` — the same prologue, the same
  plan, in the same order — on a connection it merely REUSES. The pin drives two
  writes through the live door on ONE connection and asserts the second write's
  statement sequence equals a fresh write's.
* **S1 — replay equality and idempotency still hold on the pooled path.** The
  reuse pin replays the SAME journal position twice on the same pooled handle and
  asserts the record absorbs it into one `journal_event` row, exactly as the
  unpooled path does.

Plus the two things a pool can silently get wrong, which no other test covers: a
handle whose server went away is DISCARDED rather than handed to the next
record, and an unfinished or aborted transaction is reset before the handle is
handed to the next borrower (`_reset_parked_transaction`) — never on the release
path, because a release rollback is a server round trip taken after the rows are
fetched and therefore before the answer is returned (#9558 review cycle 3, P1).

NO DATABASE. Every connection here is a fake DB-API object (the same shape
`tests/test_record_writer_seam.py` uses, imported rather than re-invented), and
the transaction-status constants are patched so this file runs on a lane with no
`[postgres]` extra (⚠️ FOURTEEN of its thirty-two tests then SKIP — the pool pins need the
driver — which is why it is also armed into `test-record-postgres`) — `test_record_writer_seam.py`'s own
`test_importing_the_seam_pulls_in_no_database_driver` is what keeps the seam
importable there, and this file must not undo it by importing the driver itself.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_record_writer_seam import (
    GRAPH,
    ORG,
    FakeConnection,
    FakeCursor,
)
from tortoise import record_projection as rp
from tortoise import record_writer as rw

pytestmark = pytest.mark.record_postgres

REPO_MIGRATIONS = (Path(__file__).resolve().parent.parent
                   / "supabase" / "migrations")

#: The transaction statuses the seam compares against, as plain ints
#: (`psycopg2.extensions.TRANSACTION_STATUS_IDLE` / `_UNKNOWN`). Patched over
#: `record_writer._transaction_statuses` so neither the seam's release path nor
#: this file needs the driver installed.
IDLE, UNKNOWN = 0, 4

#: One armed DSN for the pool pins, and its bucket key.
_DSN = "postgresql://record@127.0.0.1/db"
_DSN_KEY = rw._pool_key(_DSN)


# ════════════════════════════════════════════════════════════════════════════
# A migration tree on disk, and a fake connection with a transaction status
# ════════════════════════════════════════════════════════════════════════════


def _tree(base: Path) -> Path:
    """A copy of the REAL record migrations, so a parse of it is a real parse."""
    base.mkdir(parents=True, exist_ok=True)
    target = base / "migrations"
    target.mkdir(exist_ok=True)
    for name in rp.RECORD_MIGRATIONS:
        shutil.copy(REPO_MIGRATIONS / name, target / name)
    return target


class _Info:
    """The one attribute of `conn.info` this seam reads."""

    def __init__(self, status: int) -> None:
        self.transaction_status = status


class FakeStatusConnection(FakeConnection):
    """`FakeConnection` plus the transaction status a pool must be able to read."""

    def __init__(self, status: int = IDLE) -> None:
        super().__init__()
        self.info = _Info(status)


class SocketFakeStatusConnection(FakeStatusConnection):
    """`FakeStatusConnection` with a REAL socket behind `fileno()`.

    The borrow path asks the OS about the handle's SOCKET, so its pin cannot use
    a handle with no socket to ask (`_socket_has_pending_input` answers False for
    those, on purpose — it may only ever ADD a verification). A `socketpair` gives
    it a real fd whose readability the TEST controls, in both of the ways a real
    connection can become readable:

    * `peer_alive=False` closes the peer — the input a terminated backend leaves
      behind. Measured against PG16 + psycopg2 2.9.13: a parked handle whose
      backend was killed still reports `closed=0, transaction_status=IDLE` (both
      STALE), and its fd is the only thing that knows. ⚠️ It is NOT an empty read
      either: PostgreSQL sends a FATAL ErrorResponse before the FIN, so the byte
      pending on a dead connection is `'E'`, which is why the borrow asks the
      SERVER rather than sniffing the protocol at it.
    * `pending_input(b"…")` writes bytes the client has not consumed — the shape
      a `LISTEN`ing session's socket takes when another session `NOTIFY`s it.
      Measured: such a handle is READABLE while parked
      (`closed=0, transaction_status=IDLE`) and its next statement still works,
      so a borrow that treated readability as death would discard a HEALTHY
      handle on every occurrence.

    `cursor()` therefore raises once the peer is gone, exactly as the driver does
    on a dead connection, and `commands` records what the verification asked so a
    pin can require (or forbid) a round trip.
    """

    def __init__(self, status: int = IDLE, *, peer_alive: bool = True) -> None:
        super().__init__(status)
        self._ours, self._peer = socket.socketpair()
        self.peer_alive = peer_alive
        self.commands: list[str] = []
        if not peer_alive:
            self._peer.close()      # FIN -> this end becomes readable

    def pending_input(self, payload: bytes) -> None:
        """Make this handle readable WITHOUT ending its peer (a notification)."""
        self._peer.send(payload)

    def fileno(self) -> int:
        return self._ours.fileno()

    def cursor(self) -> FakeCursor:
        if not self.peer_alive:
            raise RuntimeError(
                "server closed the connection unexpectedly")   # the driver's
        self.commands.append("cursor()")
        return super().cursor()

    def rollback(self) -> None:
        if not self.peer_alive:
            raise RuntimeError("server closed the connection unexpectedly")
        super().rollback()

    def close(self) -> None:
        super().close()
        for sock in (self._ours, self._peer):
            with contextlib.suppress(Exception):
                sock.close()


class ScriptedCursor(FakeCursor):
    """A cursor that honours the DRIVER's post-`close()` contract.

    psycopg2: *"The cursor will be unusable from this point forward; an
    InterfaceError will be raised if any operation is attempted with the
    cursor"* (<https://www.psycopg.org/docs/cursor.html>). Before #9558 it was
    `connection.close()` that did this to every cursor the connection had
    issued; parking a handle no longer closes it, so the wrapper has to close
    them itself or a pre-release cursor stays live on a reused connection.

    `close()` is idempotent, exactly as the driver's is, so the ordinary
    `with conn.cursor() as cur:` shape costs nothing extra on release.
    """

    def __init__(self, conn: FakeConnection) -> None:
        super().__init__(conn)
        self.closed = False
        self.close_calls = 0

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1

    def execute(self, sql: str, params: Any = None) -> None:
        if self.closed:
            try:
                from psycopg2 import InterfaceError  # type: ignore[import-not-found]
            except Exception:  # pragma: no cover - driver absent
                raise RuntimeError("cursor already closed") from None
            raise InterfaceError("cursor already closed")
        super().execute(sql, params)


class ScriptedConnection(FakeStatusConnection):
    """A fake whose cursor also accepts DB-API arguments and can be closed.

    The shared `FakeConnection.cursor()` takes no parameters and its cursor has no
    `close()`, which is fine for `replay` and wrong for the two surfaces the
    POOLED handle is handed to: `open_record` closes its cursor, and
    `cache_projection._rows` asks for a `RealDictCursor`. Narrowing the wrapper to
    the fake's shape would let a real `TypeError` ship, so the pins drive this.
    """

    def __init__(self, status: int = IDLE) -> None:
        super().__init__(status)
        self.cursor_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.cursors: list[ScriptedCursor] = []

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        self.cursor_calls.append((args, kwargs))
        cur = ScriptedCursor(self)
        self.cursors.append(cur)
        return cur

    def set_session(self, **kwargs: Any) -> None:
        """A psycopg2 SESSION MUTATOR — a METHOD, so it reaches the raw handle
        through the wrapper's `__getattr__`, not through `__setattr__`."""
        for name, value in kwargs.items():
            setattr(self, name, value)


@pytest.fixture(autouse=True)
def _isolated_caches(monkeypatch):
    """No test inherits another's parsed schema, and no test leaks a handle.

    ⚠️ AUTOUSED AND MANDATORY. `_SCHEMA_CACHE` and the live pool are
    process-global; without this a temp tree from one test could be served to the
    next, and an idle handle would outlive the test that opened it.
    """
    monkeypatch.setattr(rw, "_transaction_statuses", lambda: (IDLE, UNKNOWN))
    rp._release_schema_cache()
    rw._release_pooled_connections()
    yield
    rp._release_schema_cache()
    rw._release_pooled_connections()


# ════════════════════════════════════════════════════════════════════════════
# S6 — the column map is cached AND cannot go stale in silence
# ════════════════════════════════════════════════════════════════════════════


def test_the_column_map_is_parsed_once_for_an_unchanged_schema(
        monkeypatch, tmp_path):
    """Indicator (b): the parse happens once, not once per call.

    Counts the PARSE, not the call: #9558's target is "called once per
    process/refresh", and the property that makes that true is that the work
    behind the call is not repeated. A call that returns a cached parse costs one
    stat pass, which is what the measurement prices.

    FALSIFIER: delete the `entry["parsed"]` short-circuit in `table_columns` and
    this reds with a parse count of 3 instead of 1.
    """
    tree = _tree(tmp_path)
    parses = {"n": 0}
    real = rp._parse_record_tables

    def counting(sql: str) -> Any:
        parses["n"] += 1
        return real(sql)

    monkeypatch.setattr(rp, "_parse_record_tables", counting)
    first = rp.table_columns(tree)
    second = rp.table_columns(tree)
    third = rp.table_columns(tree)
    assert parses["n"] == 1, (
        f"the migration parse ran {parses['n']} time(s) for three reads of an "
        f"UNCHANGED tree — the cache is not taking effect (#9558)")
    assert first == second == third


class _CountingPattern:
    """A compiled regex whose `findall` passes are counted.

    The second reader parses INLINE over module-level patterns, so the pattern is
    the only seam its parse crosses — there is no `_parse_…` function to wrap the
    way `table_columns` has `_parse_record_tables`.
    """

    def __init__(self, pattern: re.Pattern[str], counter: dict[str, int]) -> None:
        self._pattern = pattern
        self._counter = counter

    def findall(self, *args: Any, **kwargs: Any) -> Any:
        self._counter["n"] += 1
        return self._pattern.findall(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pattern, name)


def test_the_second_reader_parses_once_for_an_unchanged_schema(
        monkeypatch, tmp_path):
    """The other half of the per-record migration cost is cached too.

    `replay_plan` calls `table_columns()` AND `refused_props_names()` for every
    record; a cache on one and not the other would leave half the per-record
    migration work in place.

    ⚠️ This pin counts the PARSE, and the distinction is the whole point: BOTH
    readers take the SQL from `_entry_sql_state`, which memoises it on the schema entry,
    so counting `_read_migrations` stays at 1 even with this reader's short-circuit
    DELETED — that is a pin which can never fail on the mutation it names (review
    at `eee6bc92bc5`). What each reader repeats for ITSELF is the parse over the
    shared SQL, so the parse is what is counted here; the read count is asserted
    too, because it is a real invariant, just not a discriminating one.

    FALSIFIER: drop the `entry["parsed"]` short-circuit in `refused_props_names`
    and `_TABLE_RE` runs 2 times for two calls on an unchanged tree.
    """
    tree = _tree(tmp_path)
    parses = {"n": 0}
    reads = {"n": 0}
    # ⛔ THE READ SEAM IS `_read_migrations_state` (#4625): it returns
    # `(sql, complete)` so a reader can gate its own memo on the completeness of
    # the read it just made, and it is the function `_entry_sql_state` calls.
    # `_read_migrations` is now a thin `[0]` wrapper over it, so patching THAT
    # would count nothing.
    real_read = rp._read_migrations_state

    def counting_read(base: Path | None = None) -> tuple[str, bool]:
        reads["n"] += 1
        return real_read(base)

    monkeypatch.setattr(rp, "_TABLE_RE", _CountingPattern(rp._TABLE_RE, parses))
    monkeypatch.setattr(rp, "_read_migrations_state", counting_read)
    first = rp.refused_props_names(tree)
    second = rp.refused_props_names(tree)
    assert parses["n"] == 1, (
        f"the second reader's parse ran {parses['n']} time(s) for two calls on "
        f"an UNCHANGED tree — its cache is not taking effect (#9558)")
    assert reads["n"] == 1, (
        f"the migrations were read {reads['n']} time(s) for two calls on the "
        f"same unchanged tree (#9558)")
    assert first == second


def test_an_edited_migration_is_seen_immediately(tmp_path):
    """S6: a schema change cannot be served from the cache, even once.

    The invalidation surface is the CONTENT of a registered migration file (the
    reader parses `RECORD_MIGRATIONS`, so a file outside that tuple is invisible
    with or without a cache — stated at `_migrations_fingerprint`). THREE edits,
    because each one separates a different part of the key:

    1. an append (a FORWARD `ALTER … ADD COLUMN`, #2782's shape) — separates "no
       cache at all" from "a cache";
    2. a SECOND append to the same file — the in-place rewrite a cache keyed on
       the directory's mtime alone would miss;
    3. a SAME-SIZE rewrite (one added column renamed for another of equal
       length) — the only step that separates `mtime_ns` from `size` in the
       fingerprint. Without it a `(name, size, inode)` key passes this file, so
       the shipped key would not be pinned (#9558 review P2, measured: dropping
       `mtime_ns` left the whole file green until this step existed).

    The mtime is forced forward rather than left to the filesystem: two writes
    inside one timestamp tick would make a `size`-only key look correct by
    accident, and a coarse-timestamp filesystem would flake. `os.utime` makes the
    step deterministic and tests the property instead of the clock.

    FALSIFIER: replace the fingerprint with a module-level memo on the directory
    string — step 1 reds. Or key on `(name, size, inode)` — step 3 reds.
    """
    tree = _tree(tmp_path)
    target = tree / rp.RECORD_MIGRATIONS[-1]
    original = target.read_text(encoding="utf-8")
    assert "pool_probe_column" not in rp.table_columns(tree)["point"]
    target.write_text(original + "ALTER TABLE public.point "
                                "ADD COLUMN pool_probe_column text;\n",
                      encoding="utf-8")
    assert "pool_probe_column" in rp.table_columns(tree)["point"], (
        "an edit to a registered migration was NOT seen by the next schema read "
        "— the cache is serving a map built from files that are no longer the "
        "schema (#9558, surface S6)")
    # …the SAME file edited again (unchanged name, unchanged directory).
    assert "edited_probe_column" not in rp.table_columns(tree)["point"]
    second = (original + "ALTER TABLE public.point "
                         "ADD COLUMN pool_probe_column text;\n"
                         "ALTER TABLE public.point "
                         "ADD COLUMN edited_probe_column text;\n")
    target.write_text(second, encoding="utf-8")
    assert "edited_probe_column" in rp.table_columns(tree)["point"], (
        "a SECOND in-place edit of the same migration was not seen — a cache "
        "keyed on the directory's mtime would pass the first edit and fail "
        "exactly here")
    # …and a SAME-SIZE rewrite: `eeee_probe` -> `ffff_probe` changes the parsed
    # column and NOT the file's length, so only `mtime_ns` (or a content digest)
    # can see it.
    assert "eeee_probe_column" not in rp.table_columns(tree)["point"]
    third = second + "ALTER TABLE public.point ADD COLUMN eeee_probe_column text;\n"
    target.write_text(third, encoding="utf-8")
    assert "eeee_probe_column" in rp.table_columns(tree)["point"]
    rewritten = third.replace("eeee_probe_column", "ffff_probe_column")
    assert len(rewritten) == len(third), "the rewrite must not change the size"
    target.write_text(rewritten, encoding="utf-8")
    # Force the mtime forward by a second: a same-size rewrite within one
    # timestamp tick would let a size-only key pass this step by accident.
    stat = target.stat()
    forward = stat.st_mtime_ns + 1_000_000_000
    os.utime(target, ns=(forward, forward))
    columns = rp.table_columns(tree)["point"]
    assert "ffff_probe_column" in columns, (
        "a SAME-SIZE in-place edit was not seen — the fingerprint cannot be "
        "distinguishing `mtime_ns`, so a `(name, size, inode)` key would pass "
        "this file while serving a stale column map (#9558, surface S6)")
    assert "eeee_probe_column" not in columns
    # …and a same-size rewrite that ALSO restores the mtime: what `cp -p`,
    # `rsync -a`/`-t`, `install -p`, `tar -xp` and Docker's COPY do as a matter
    # of course. mtime and size are both unchanged, so only `ctime_ns` (which
    # none of those tools can restore) can see it — without it the cache serves
    # the pre-edit map indefinitely (#9558 review cycle 1, P2, reproduced: five
    # migrations rewritten content->contenu, stat unchanged, stale map served).
    before = target.stat()
    # ⛔ BURN ONE INODE-CLOCK TICK FIRST, so the ctime arm ALWAYS runs.
    # Inode timestamps are coarse on ordinary Linux filesystems (measured: ext4,
    # delta 0 ns for a write + `utime` microseconds apart), so a step that simply
    # hopes a tick boundary falls between two calls runs only ~60% of the time —
    # and this file is armed into `test-record-postgres`, whose leg gate FAILS on
    # any skip (#9551). A nondeterministic pin there is a false RED that blames
    # the database (#9558 review cycle 2, P1). So: nudge the target's ctime until
    # it moves past the pre-edit value, bounded, then do the write. `os.utime`
    # with the ORIGINAL mtime keeps the property this step is about.
    deadline = time.monotonic() + 3.0
    while (target.stat().st_ctime_ns == before.st_ctime_ns
           and time.monotonic() < deadline):
        os.utime(target, ns=(before.st_mtime_ns, before.st_mtime_ns))
        time.sleep(0.005)
    ticked = target.stat()
    assert ticked.st_ctime_ns != before.st_ctime_ns, (
        "the inode clock did not advance within 3 s — this box cannot exercise "
        "the ctime arm at all, which is an environment failure rather than a "
        "property this test can assert")
    target.write_text(rewritten.replace("ffff_probe_column",
                                        "gggg_probe_column"), encoding="utf-8")
    os.utime(target, ns=(before.st_mtime_ns, before.st_mtime_ns))
    after = target.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns,
                                                  before.st_size), (
        "the step must preserve size AND mtime, or it does not test ctime")
    assert after.st_ctime_ns != before.st_ctime_ns, (
        "the ctime moved back to the pre-edit value — the key would see nothing")
    columns = rp.table_columns(tree)["point"]
    assert "gggg_probe_column" in columns, (
        "a same-size rewrite with the mtime RESTORED was not seen — the "
        "fingerprint is keyed on stat fields an archive extraction can "
        "preserve, so a `cp -p` burn would serve a stale column map forever")
    assert "ffff_probe_column" not in columns


def test_the_refused_props_map_also_reacts_to_an_edit(tmp_path):
    """The second cached reader is invalidated by the same fingerprint.

    A cache that invalidated only ONE of the two readers would be the worst
    shape: the column map fresh, the refusal map stale, and a property written
    that the schema has since refused.
    """
    tree = _tree(tmp_path)
    assert "pool_probe_refused" not in rp.refused_props_names(tree)["point"]
    target = tree / rp.RECORD_MIGRATIONS[-1]
    target.write_text(
        target.read_text(encoding="utf-8")
        + "ALTER TABLE public.point ADD CONSTRAINT chk_point_props_no_derived "
          "CHECK (\n    NOT (props ?| ARRAY['pool_probe_refused']::text[])\n);\n",
        encoding="utf-8",
    )
    assert "pool_probe_refused" in rp.refused_props_names(tree)["point"], (
        "a forward refusal migration was not seen by the refusal map (#8263's "
        "rule, applied to an invalidated cache)")


def test_a_removed_migration_is_seen_and_restores_the_error(tmp_path):
    """S6's other direction: an ABSENT file is part of the fingerprint.

    If removal were not part of the key, a process could keep answering a
    complete map after the schema it parsed was taken away — the "the record is
    fine" reading this module's own error message exists to refuse.
    """
    tree = _tree(tmp_path)
    rp.table_columns(tree)                # warm the cache on a complete tree
    (tree / rp.RECORD_MIGRATIONS[0]).unlink()
    with pytest.raises(rp.RecordProjectionError, match="not on disk"):
        rp.table_columns(tree)


def test_two_different_trees_never_share_a_parse(tmp_path):
    """The cache key includes the BASE, not only the files' fingerprint."""
    first = _tree(tmp_path / "a")
    second = _tree(tmp_path / "b")
    target = second / rp.RECORD_MIGRATIONS[-1]
    target.write_text(
        target.read_text(encoding="utf-8")
        + "ALTER TABLE public.point ADD COLUMN only_in_b text;\n",
        encoding="utf-8")
    assert "only_in_b" not in rp.table_columns(first)["point"]
    assert "only_in_b" in rp.table_columns(second)["point"]


def test_the_returned_map_is_the_callers_own(tmp_path):
    """The cached dict is never handed out: a caller cannot poison the process.

    Every call before #9558 returned a fresh dict, and a cache that changed that
    would make one caller's edit the next caller's column map — silently.
    """
    tree = _tree(tmp_path)
    mine = rp.table_columns(tree)
    mine["point"] = frozenset()
    mine["invented"] = frozenset({"x"})
    again = rp.table_columns(tree)
    assert again["point"], "a caller's edit emptied the cached column map"
    assert "invented" not in again


# ════════════════════════════════════════════════════════════════════════════
# (a) — the record path reuses one connection across records
# ════════════════════════════════════════════════════════════════════════════


def _point(index: int) -> dict[str, Any]:
    return {"type": "PointAdded", "ts": "2026-11-07T00:00:00Z",
            "point": {"id": f"pt9558-{index}", "pointKind": "event",
                      "content": f"measured write {index}", "status": "live"}}


def _fake_driver(monkeypatch) -> dict[str, list[Any]]:
    """Replace `psycopg2.connect` with a factory, and count every CALL to it.

    The real `_default_connect` is exercised, not a patched hook: the whole point
    of #9558's placement is that production goes through this function, so a test
    that patched it would assert its own stub.

    Returns `{"handles": [...], "dsns": [...]}` — one entry per connect.
    """
    psycopg2 = pytest.importorskip("psycopg2", reason="the pool needs its driver")
    made = {"handles": [], "dsns": [], "kwargs": []}

    def connect(dsn: str, **kwargs: Any) -> Any:
        made["dsns"].append(dsn)
        made["kwargs"].append(kwargs)
        handle = FakeStatusConnection()
        made["handles"].append(handle)
        return handle

    monkeypatch.setattr(psycopg2, "connect", connect)
    return made


def _arm(monkeypatch, dsn: str = "postgresql://record@127.0.0.1/db") -> None:
    monkeypatch.setenv(rw.RECORD_DSN_ENV, dsn)


def test_the_record_path_opens_one_connection_for_many_records(monkeypatch):
    """Indicator (a), the headline: `connect()` no longer appears per record.

    Measured through the production door (`write_live_record`), because that is
    the caller the measurement covers and the one that pays the per-record cost.

    FALSIFIER: revert `_default_connect` to always call `psycopg2.connect` (drop
    `_take_idle_connection`) and this reds with `len(dsns) == 3`.
    """
    made = _fake_driver(monkeypatch)
    _arm(monkeypatch)
    tenant = (ORG, GRAPH)
    for index in range(3):
        write = rw.write_live_record(_point(index), seq=index + 1, tenant=tenant)
        assert write is not None and write.applied, write
    assert len(made["dsns"]) == 1, (
        f"the record path opened {len(made['dsns'])} connections for 3 records "
        f"— the per-record connect is still there (#9558)")
    conn = made["handles"][0]
    assert conn.commits == 3, (
        f"the door committed {conn.commits} time(s) — reuse must not collapse "
        "the transaction boundary: one record, one commit (§3)")
    assert conn.closed == 0, (
        "the pooled handle was closed between records — it is RELEASED, not "
        "disposed of, while the record stays reachable")


def test_the_second_write_on_a_reused_handle_is_the_same_plan(monkeypatch):
    """S2/S1: reuse changes the connection, never the write.

    The reused handle must execute exactly what a FRESH connection executes for
    the same record and tenant (same prologue, plan and post-write measurement,
    in the same order) and must be APPLIED — reuse that "worked" by skipping the
    prologue would be a tenancy bypass, and one that skipped the plan a dropped
    row. The same journal position replayed twice is absorbed into one
    `journal_event` row, which is the idempotency half.

    The comparison is against a fresh connection rather than a hard-coded SQL
    list: the statements a write issues are the product's design and may change
    (e.g. #16818 added the transaction-local timeout prologue), while reuse must
    never change them.

    FALSIFIER: hold a connection-level flag that skips the prologue on reuse —
    the second sequence loses its first statement and diverges from the fresh
    run this compares it to.
    """
    made = _fake_driver(monkeypatch)
    _arm(monkeypatch)
    tenant = (ORG, GRAPH)
    first = rw.write_live_record(_point(0), seq=1, tenant=tenant)
    assert first is not None and first.applied
    conn = made["handles"][0]
    after_first = len(conn.executed)

    # The REUSED write — same pooled handle as the first write.
    second = rw.write_live_record(_point(0), seq=1, tenant=tenant)
    assert second is not None and second.applied
    reused_sql = [sql for sql, _params in conn.executed[after_first:]]
    assert reused_sql, "the reused write executed nothing"

    # The FRESH comparison — a new connection for the same seeded tenant. Drop
    # the pooled handle so the next write really connects again; the only
    # difference from the reused write is the connection itself.
    rw._release_pooled_connections()
    fresh = rw.write_live_record(_point(0), seq=1, tenant=tenant)
    assert fresh is not None and fresh.applied
    assert len(made["handles"]) == 2, (
        "the fresh comparison did not open its own connection")
    fresh_sql = [sql for sql, _params in made["handles"][1].executed]
    assert reused_sql == fresh_sql, (
        "the reused handle did not execute the same prologue + plan as a fresh "
        "connection — reuse changed the write (#9558, surface S2): "
        f"reused={reused_sql!r} fresh={fresh_sql!r}")
    # ⛔ THE PROLOGUE IS TENANCY: set the tenant GUC, verify it and the role,
    # then read the counter before numbering anything (#9190). A shared sequence
    # where the whole prologue/plan is missing would still pass the equality
    # above, so assert the behaviour the prologue stands for.
    assert rp.TENANT_GUC_SQL in reused_sql
    assert rp.TENANT_SCOPE_SQL in reused_sql
    assert rp.CURSOR_PRESENCE_SQL in reused_sql
    assert (reused_sql.index(rp.TENANT_GUC_SQL)
            < reused_sql.index(rp.TENANT_SCOPE_SQL)
            < reused_sql.index(rp.CURSOR_PRESENCE_SQL)), (
        f"the tenant prologue ran out of order (#9558, surface S2): {reused_sql}")
    assert conn.journal_positions == {(ORG, GRAPH, 1)}, (
        "replaying the same position on the pooled path did not stay one row — "
        f"idempotency broke (surface S1): {conn.journal_positions}")


def test_a_borrowed_handle_reports_the_same_outcome_to_its_caller(monkeypatch):
    """The seam's own contract is untouched by the pool (the reason it lives in
    the hook).

    `RecordWriter.write` is given a handle it must not commit; the pool must not
    change that — on a FRESH handle and on a REUSED one alike, which is why the
    second write is here: a hook that commits only what it reuses would slip past
    a single-write version of this test.

    FALSIFIER: commit inside `_default_connect` on the reuse branch and this reds
    on `handle.commits == 0`.
    """
    made = _fake_driver(monkeypatch)
    _arm(monkeypatch)
    for seq in (1, 2):
        write = rw.write_records([_point(seq)], org_id=ORG, graph_id=GRAPH,
                                 first_seq=seq)
        assert write.applied, write
        assert write.connection is not None, (
            "the seam did not report the handle it opened — a caller could no "
            "longer commit its own transaction")
        write.connection.close()      # the caller disposes of it: a RELEASE
    handle = made["handles"][0]
    assert len(made["handles"]) == 1, (
        f"the second write opened its own connection ({len(made['handles'])}) — "
        "the reuse this test is about never happened")
    assert handle.commits == 0, (
        f"the SEAM committed {handle.commits} transaction(s) it does not own "
        "(§3) — the pool must not change who owns the boundary")
    assert handle.closed == 0, "the caller's close closed the pooled handle"
    assert rw._take_idle_connection("postgresql://record@127.0.0.1/db") is handle, (
        "the handle the seam opened was not returned to the pool when its caller "
        "closed it — the pool would slowly lose every connection it opened")


def test_a_broken_handle_is_discarded_not_reused(monkeypatch):
    """A handle whose server went away must not be handed to the next record.

    The residual the hooks document is that ONE record per dead handle may be
    refused; what must never happen is that EVERY following record inherits the
    same dead handle.

    FALSIFIER: drop the `TRANSACTION_STATUS_UNKNOWN` test in
    `_connection_is_reusable` — the dead handle is parked and re-handed, and this
    reds on the second acquire.
    """
    dead = FakeStatusConnection(status=UNKNOWN)
    live = FakeStatusConnection()
    handles = [dead, live]
    calls = {"n": 0}

    def connect(_dsn: str, **_kwargs: Any) -> Any:
        calls["n"] += 1
        return handles.pop(0)

    psycopg2 = pytest.importorskip("psycopg2", reason="the pool needs its driver")
    monkeypatch.setattr(psycopg2, "connect", connect)
    first = rw._default_connect(_DSN)
    assert first.cursor is not None
    first.close()                     # the server went away: must be discarded
    assert dead.closed == 1, (
        "a handle whose connection is UNKNOWN was parked in the pool instead of "
        "being closed — the next record would inherit a dead connection")
    second = rw._default_connect(_DSN)
    assert isinstance(second, rw._PooledConnection) and calls["n"] == 2, (
        "the pool re-handed the dead handle instead of opening a fresh one")


def test_a_parked_transaction_is_reset_at_reuse_not_at_release():
    """A failed write must not fail the NEXT record for the previous one's reason.

    `replay` leaves the transaction aborted when a statement fails; without a
    reset, psycopg2 refuses every subsequent statement on that handle ("current
    transaction is aborted") and the pool would turn one bad record into a stream
    of `write_failed`s.

    ⛔ THE RESET MUST HAPPEN AT REUSE (#9558 review cycle 3, P1). At RELEASE it is
    a server round trip on every read borrow — `open_record` always parks INTRANS
    — taken AFTER the rows are fetched and therefore BEFORE the answer is
    returned, so a backend that wedges in that window discards a read that
    already succeeded. libpq has no per-statement timeout to bound it with.

    FALSIFIER, both halves: move the `rollback()` back into `_park_connection`
    and the first assertion reds (`rollbacks` becomes 1 at park); delete it
    from `_reset_parked_transaction` and the second reds.
    """
    conn = FakeStatusConnection(status=2)          # INTRANS / INERROR, not IDLE
    rw._park_connection(rw._pool_key("postgresql://record/db"), conn)
    assert conn.rollbacks == 0, (
        "a RELEASE took a server round trip — that rollback runs after the "
        "caller's rows are fetched, so a wedged backend discards a completed "
        "read; it belongs on the borrow path")
    assert conn.closed == 0
    assert rw._take_idle_connection("postgresql://record/db") is conn, (
        "the handle was not returned to the pool")
    assert conn.rollbacks == 1, (
        "a parked unfinished transaction was handed to the next borrower "
        "without being reset — it would fail for the previous record's reason")


def test_a_handle_that_dies_while_idle_is_discarded_at_borrow():
    """A dead idle handle must not surface to the READ door as an outage.

    Both fields `_connection_is_reusable` reads are LOCAL and therefore stale:
    a handle parked while its server was alive reports `closed == 0` and
    `transaction_status == IDLE` after the peer goes away, until something
    touches the socket. The read door parks INTRANS, so the borrow-time reset is
    that first touch — it raises, the handle is discarded, and the caller gets a
    FRESH connection instead of a `RecordUnavailable` a reconnect would have
    served (#9558 review cycle 3, P1).

    FALSIFIER: hand the candidate back without running the reset (return it as
    soon as `_connection_is_reusable` says yes) and the dead handle reaches the
    door; drop the discard-on-failure and the second borrow returns the corpse.
    """
    dead = FakeStatusConnection(status=2)          # INTRANS: the read door's shape
    dead.rollback = lambda: (_ for _ in ()).throw(          # type: ignore[assignment]
        RuntimeError("server closed the connection unexpectedly"))
    rw._park_connection(_DSN_KEY, dead)
    assert rw._take_idle_connection(_DSN) is None, (
        "a handle whose server died while idle was handed out — the door would "
        "raise RecordUnavailable for a request a fresh connect serves")
    assert dead.closed == 1, (
        "the dead handle was neither handed out nor CLOSED — its socket and "
        "backend slot leak")


def test_a_dead_candidate_is_skipped_and_a_live_one_in_the_bucket_is_used():
    """The borrow must RETRY past a dead candidate, not give up on the bucket.

    `_take_idle_connection` pops candidates in a `while True` loop because the
    first one it pops may be a corpse. Without the loop a single dead handle in
    front of a live one turns every borrow into a fresh connect — the pool would
    silently stop pooling after one server restart, which is exactly when it is
    worth having.

    ⛔ THIS IS THE PIN THE #9558 CYCLE-4 REVIEW FOUND MISSING: collapsing the
    loop to a single `pop()` left the whole suite green (measured), so nothing
    would have caught that regression.

    FALSIFIER: make the loop body take ONE candidate and return it without
    retrying, and this reds.
    """
    dead = FakeStatusConnection(status=2)      # INTRANS: the read door's shape
    dead.rollback = lambda: (_ for _ in ()).throw(      # type: ignore[assignment]
        RuntimeError("server closed the connection unexpectedly"))
    live = FakeStatusConnection(status=2)      # also INTRANS, but alive
    # Park the LIVE one first: `_take_idle_connection` pops LIFO, so the corpse
    # must be the LAST parked to be the FIRST candidate the borrow pops.
    rw._park_connection(_DSN_KEY, live)
    rw._park_connection(_DSN_KEY, dead)
    assert rw._take_idle_connection(_DSN) is live, (
        "the borrow gave up on the bucket instead of retrying past the dead "
        "candidate — one corpse in front of a live handle permanently disables "
        "pooling for that DSN")
    assert live.rollbacks == 1, (
        "the live candidate was handed out without its parked transaction "
        "being reset")
    assert dead.closed == 1, "the dead candidate was not discarded"


def test_an_idle_handle_whose_peer_hung_up_is_discarded_at_borrow(monkeypatch):
    """The IDLE park's hole: a dead handle must cost a RECONNECT, not a record.

    Both fields `_connection_is_reusable` reads are client-side caches, and
    psycopg2 only refreshes them when a statement touches the socket. The READ
    door parks INTRANS, so its borrow-time rollback IS that touch and the death is
    found (`test_a_handle_that_dies_while_idle_is_discarded_at_borrow`). The WRITE
    door parks IDLE, where the rollback is a no-op — so before this work the
    corpse was lent to the door, its first statement raised
    ``OperationalError: server closed the connection unexpectedly``, and the
    record was LOST and counted ``write_failed``.

    Measured on the live door (400 writes / 20 threads against a PG16 record,
    parked backends terminated every 40 writes): 18 lost records, 4.5 % — the
    production shape behind #12822's counter (8 lost / 1292 attempts, ~0.6 %,
    whose 300 s window is what flips `record.degraded`).

    FALSIFIER: delete the `_socket_has_pending_input` /
    `_verify_pending_input` pair from `_take_idle_connection` and this reds on
    the FIRST assertion (the corpse is handed out) — the mutant therefore never
    reaches the two after it, which are covered instead by
    `test_a_discarded_candidate_is_replaced_by_a_fresh_connect` (exactly one
    fresh connect) and the `socket_is_quiet` pin (no statement issued), so this
    test reds for ONE assertion's worth of evidence, not three.
    """
    made = _fake_driver(monkeypatch)
    corpse = SocketFakeStatusConnection(IDLE, peer_alive=False)
    rw._park_connection(_DSN_KEY, corpse)
    assert rw._take_idle_connection(_DSN) is None, (
        "an IDLE handle whose peer hung up was handed out — its first statement "
        "raises, and the record it carried is lost to `write_failed`")
    assert corpse.closed == 1, (
        "the dead handle was neither lent nor CLOSED — its socket and backend "
        "slot leak")
    fresh = rw._default_connect(_DSN)
    assert fresh is not corpse, "the discarded corpse was handed back out"
    assert len(made["dsns"]) == 1, (
        f"{len(made['dsns'])} connects — a dead parked handle must cost exactly "
        "one fresh connect")


def test_an_idle_handle_whose_socket_is_quiet_is_reused_with_no_round_trip():
    """The normal case pays single-digit microseconds and NOTHING else — no
    statement, no round trip.

    A borrow that verified every handle with a health query would reintroduce the
    per-record round trip #9558 removed (12.5–13.9 ms of connect + auth per
    record). The verification is gated on the readiness read precisely so it is
    paid once per EVENT (a death, a notification) instead of once per record.

    FALSIFIER: make `_take_idle_connection` verify unconditionally (drop the
    `_socket_has_pending_input` guard) and `commands` is no longer empty here.
    """
    live = SocketFakeStatusConnection(IDLE)
    rw._park_connection(_DSN_KEY, live)
    assert rw._take_idle_connection(_DSN) is live, (
        "a live parked handle with a quiet socket was dropped — the readiness "
        "read discards healthy connections, which silently disables the pool")
    assert live.closed == 0
    assert live.commands == [], (
        "a borrow of a QUIET handle issued a statement — that is a server round "
        "trip on every write borrow, the cost #9558 removed")
    live.close()    # popped out of the pool by the borrow, so the autouse
    # release fixture never sees it: without this the two socketpair fds leak
    # per run (hygiene, cycle-7 note).


def test_the_readiness_probe_has_no_fd_ceiling(monkeypatch):
    """The probe must not be inert on a high fd — `select.select` silently was.

    `select.select` REFUSES an fd at or above `FD_SETSIZE` (1024): measured on
    this host, `select.select([1060], [], [], 0)` raises `ValueError:
    filedescriptor out of range in select()`. Wrapped in the probe's
    `except Exception: return False`, that turns into "nothing is known to be
    pending" for EVERY borrow on such a handle — the corpse is lent unchanged and
    #12822 is open again, with no counter, no warning and no log (fresh-context
    review, cycle 3: an A-class fail-open, and the population it hits is a
    long-lived API process, which is the deployment that reported the counter).

    fds above 1023 cannot be forced here without clobbering a sibling test's fd,
    so this pins the MECHANISM instead: make `select.select` raise exactly what it
    raises past `FD_SETSIZE` and require the probe to answer correctly anyway,
    i.e. to go through `select.poll`, which has no fd ceiling.

    FALSIFIER: put `select.select` back in `_socket_has_pending_input` and the
    assertion reds (False for a socket that has pending input).
    """

    def _past_fd_setsize(*args, **kwargs):
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(rw.select, "select", _past_fd_setsize, raising=False)
    live = SocketFakeStatusConnection(IDLE)
    live.pending_input(b"NOTIFY record, 'a peer spoke'")
    assert rw._socket_has_pending_input(live) is True, (
        "the readiness probe answered 'nothing pending' where `select.select` "
        "would have raised — on a high fd it is inert, so a dead parked handle "
        "is lent and its record is lost to write_failed, silently")
    live.close()


def test_a_readable_handle_is_verified_by_the_server_and_kept():
    """Readable is not dead: the server gets ONE question, and a healthy handle stays.

    A session that `LISTEN`s a channel another session `NOTIFY`s is READABLE while
    parked (measured on PG16 + psycopg2 2.9.13: `closed=0`,
    `transaction_status=IDLE`, and its next statement still works). A local read
    cannot tell that from a peer that hung up — PostgreSQL's shutdown sends a
    FATAL ErrorResponse, so the pending byte on a dead connection is `'E'`, not
    EOF — so the borrow asks the server, drains the notification that way, and
    leaves the handle parked exactly as it found it.

    Without the verification half, this healthy handle is discarded on every
    occurrence: one fresh connect per record, which is the failure the previous
    pin's docstring calls worse than the bug being fixed.

    FALSIFIER: one per mutant, and they red DIFFERENT assertions — which matters,
    because the two halves are the two ways this pin can be defeated:

    * make `_verify_pending_input` answer True without asking (the verification is
      a no-op) and the handle IS lent, so the first assertion stays green and the
      `commands` one reds: `assert [] == ['cursor()']`.
    * discard a readable handle instead — drop the `and not
      _verify_pending_input(...)` conjunct, which is the shape the paragraph above
      describes — and the FIRST assertion reds (the healthy handle is closed, not
      lent).
    """
    live = SocketFakeStatusConnection(IDLE)
    live.pending_input(b"NOTIFY record, 'a peer spoke'")
    rw._park_connection(_DSN_KEY, live)
    assert rw._take_idle_connection(_DSN) is live, (
        "a HEALTHY but readable handle was judged dead — pending input is "
        "verified with the server first, so discarding here costs a reconnect "
        "on every notification")
    assert live.commands == ["cursor()"], (
        "the borrow did not ask the server about a readable handle, so a pending "
        f"notification and a dead peer are the same answer: {live.commands}")
    assert live.rollbacks == 1, (
        "the verification left the handle inside the transaction its probe "
        "opened — the next borrower would inherit it")
    assert live.executed and live.executed[-1][0] == rw.PENDING_INPUT_PROBE_SQL, (
        f"the probe statement was not the declared one: {live.executed}")


def test_a_discarded_candidate_is_replaced_by_a_fresh_connect(monkeypatch):
    """A dead idle handle must cost a RECONNECT, never a surfaced error.

    The read door parks INTRANS, so `_reset_parked_transaction` is that handle's
    first wire touch; when it raises the caller must still get a working
    connection — `_default_connect` falls through to `psycopg2.connect`. This
    pins the half the cycle-4 review found untested: the previous pin stopped at
    `_take_idle_connection(...) is None` and never asserted a connect followed.

    FALSIFIER: make `_default_connect` return None when `_take_idle_connection`
    yields nothing after a discard, and this reds.
    """
    made = _fake_driver(monkeypatch)
    dead = FakeStatusConnection(status=2)
    dead.rollback = lambda: (_ for _ in ()).throw(      # type: ignore[assignment]
        RuntimeError("server closed the connection unexpectedly"))
    rw._park_connection(_DSN_KEY, dead)
    fresh = rw._default_connect(_DSN)
    assert len(made["dsns"]) == 1, (
        f"{len(made['dsns'])} connects — a discarded candidate must be "
        "replaced by exactly one fresh connect")
    assert fresh is not dead, "the discarded handle was handed back to the caller"
    assert dead.closed == 1, "the discarded handle's socket leaked"


def test_every_connection_carries_the_parked_handle_bound(monkeypatch):
    """A parked INTRANS handle must not hold its locks indefinitely (P1).

    The read door parks a handle INTRANS on purpose, and an INTRANS handle holds
    an `AccessShareLock` on the tables it read until its transaction ends —
    measured on PostgreSQL 16, such a session blocks `ALTER TABLE`, `DROP`,
    `VACUUM FULL` and `CLUSTER` on those tables. Record migrations ARE actively
    edited, so an otherwise-quiet worker could hang the next migration.

    Nothing else bounds it: `idle_in_transaction_session_timeout` is set nowhere
    in the tree and the server default is 0 (disabled), and `open_record`'s
    `statement_timeout` is transaction-local and bounds STATEMENTS, not idling.
    The bound therefore ships in the STARTUP `options` packet, which costs no
    round trip — the fix must not undo the change it escorts.

    FALSIFIER: drop the `options` kwarg from `_default_connect` and this reds.
    """
    made = _fake_driver(monkeypatch)
    rw._default_connect(_DSN)
    options = made["kwargs"][0].get("options", "")
    assert "idle_in_transaction_session_timeout" in options, (
        f"the connection carries no idle-in-transaction bound (options={options!r}) "
        "— a parked INTRANS handle would hold an AccessShareLock until the same "
        "DSN is borrowed again, which may be never")
    assert f"={rw.IDLE_IN_TRANSACTION_TIMEOUT_SECONDS * 1000}" in options, (
        "the bound on the wire does not come from "
        "IDLE_IN_TRANSACTION_TIMEOUT_SECONDS")


def test_an_operator_idle_timeout_in_their_options_is_not_replaced(monkeypatch):
    """The same rule when the operator expressed it as a STARTUP `options` `-c`.

    `-c idle_in_transaction_session_timeout=…` inside `options` is the only form
    libpq actually accepts for this setting, so this is the operator-noted-it
    case that can really happen. Their value must reach the server untouched.

    FALSIFIER: drop the `operator_options` half of `already_bounded` and this
    reds — the pool would append a second `-c` for the same setting.
    """
    made = _fake_driver(monkeypatch)
    rw._default_connect(
        "postgresql://record@127.0.0.1/db"
        "?options=-c%20idle_in_transaction_session_timeout%3D900000")
    assert "options" not in made["kwargs"][0], (
        "the pool replaced a bound the operator put in their STARTUP options "
        f"(kwargs={made['kwargs'][0]!r})")


def test_a_password_that_mentions_the_bound_does_not_disable_it(monkeypatch):
    """The bound is decided by the libpq-decoded query options, never by a DSN substring.

    `#9231`'s `connect_timeout` fix closed exactly this trap two lines above the
    new bound (a password needs no percent-encoding and sits in the netloc, so
    `"…" not in dsn` matched it) — and the parked-handle bound reintroduced it:
    a password ending in `idle_in_transaction_session_timeout` silently removed
    the bound, restoring the unbounded `AccessShareLock` the bound exists to
    cap. ⛔ Removing a safety bound because of a CREDENTIAL is the failure mode,
    not a false positive to live with.

    FALSIFIER: restore `"idle_in_transaction_session_timeout" not in dsn` (the
    whole-DSN substring test) and this reds with no `options` at all.
    """
    made = _fake_driver(monkeypatch)
    rw._default_connect(
        "postgresql://svc:idle_in_transaction_session_timeout_2024@127.0.0.1/db")
    options = made["kwargs"][0].get("options", "")
    assert "idle_in_transaction_session_timeout" in options, (
        "a password that merely CONTAINS the setting's name removed the "
        f"parked-handle bound (kwargs={made['kwargs'][0]!r})")


def test_an_operators_other_startup_options_survive_the_bound(monkeypatch):
    """Adding the bound must not DELETE the operator's own startup options.

    `options` is one STARTUP field, and psycopg2's keyword REPLACES a value the
    DSN already carries (`psycopg2.extensions.make_dsn`: asked for
    `?options=-c statement_timeout=5000` with `options=…` added, it returns ONLY
    the keyword's value — verified, not assumed). So passing the bound alone
    dropped `statement_timeout`, `search_path` and `application_name` on every
    connect: a silent session-configuration regression, and the same class of
    silent override the `connect_timeout` branch above exists to prevent.

    FALSIFIER: pass the bound without prefixing `operator_options` and this reds
    on the missing `statement_timeout`.
    """
    made = _fake_driver(monkeypatch)
    rw._default_connect(
        "postgresql://record@127.0.0.1/db"
        "?options=-c%20statement_timeout%3D5000")
    options = made["kwargs"][0].get("options", "")
    assert "statement_timeout=5000" in options, (
        "the pool DROPPED a startup option the operator set "
        f"(options={options!r})")
    assert (
        f"-c idle_in_transaction_session_timeout="
        f"{rw.IDLE_IN_TRANSACTION_TIMEOUT_SECONDS * 1000}" in options
    ), f"the bound did not ride along (options={options!r})"


def test_the_idle_set_is_bounded_and_overflow_is_closed():
    """The pool cannot grow without a bound: an idle handle over the cap is closed.

    FALSIFIER: park unconditionally and `RECORD_POOL_MAX_CONNECTIONS` stops
    meaning anything — the process would keep every connection it ever opened.
    """
    key = rw._pool_key("postgresql://record/db")
    conns = [FakeStatusConnection()
             for _ in range(rw.RECORD_POOL_MAX_CONNECTIONS + 1)]
    for conn in conns:
        rw._park_connection(key, conn)
    kept = [c for c in conns if c.closed == 0]
    closed = [c for c in conns if c.closed == 1]
    assert len(kept) == rw.RECORD_POOL_MAX_CONNECTIONS
    assert len(closed) == 1, (
        f"{len(closed)} handles were closed; the cap must close exactly the "
        f"overflow (cap={rw.RECORD_POOL_MAX_CONNECTIONS})")


def test_a_double_close_returns_one_handle_once(monkeypatch):
    """Two closes must not park the same handle twice.

    The door's `finally` and a caller's own `close()` can both run; psycopg2
    tolerates a double close, so the pooled handle must too — a second park would
    put one connection in the idle list twice and hand it to two records at once.

    FALSIFIER: drop the `_returned` guard in `_PooledConnection.close` — the
    second park appends the handle again and this reds.
    """
    made = _fake_driver(monkeypatch)
    _arm(monkeypatch)
    write = rw.write_records([_point(0)], org_id=ORG, graph_id=GRAPH, first_seq=1)
    assert write.applied
    write.connection.close()
    write.connection.close()
    handle = made["handles"][0]
    assert rw._take_idle_connection("postgresql://record@127.0.0.1/db") is handle
    assert rw._take_idle_connection("postgresql://record@127.0.0.1/db") is None, (
        "the same handle was parked twice — two records would share one "
        "connection and one transaction")


def test_an_unarmed_door_acquires_nothing(monkeypatch):
    """§2.0: an unarmed deployment stays byte-identical — no connection, no pool.

    FALSIFIER: acquire before the arming check and this reds on `len(dsns) == 1`
    for a DSN nobody configured.
    """
    monkeypatch.delenv(rw.RECORD_DSN_ENV, raising=False)
    made = _fake_driver(monkeypatch)
    assert rw.write_live_record(_point(0), seq=1, tenant=(ORG, GRAPH)) is None
    assert made["dsns"] == [], "an UNARMED live write opened a connection"


# ════════════════════════════════════════════════════════════════════════════
# The release contract: what a returned handle must NOT still be able to do
# ════════════════════════════════════════════════════════════════════════════


def test_a_returned_handle_refuses_further_use():
    """`close()` must be a FENCE, not only a release.

    Once the wrapper is returned, its raw handle is idle in the pool and can be
    borrowed by ANOTHER thread. A late `commit()` would then commit that thread's
    transaction, and a late `cursor()` would run statements on a connection this
    caller no longer owns — silent cross-talk where a closed psycopg2 connection
    used to raise `InterfaceError`. The pool must not turn a loud error into a
    silent one.

    FALSIFIER: forward `cursor`/`commit`/`rollback` straight to `self._raw` (drop
    `_live`) and this reds on all three — the calls succeed instead of raising.
    A FOURTH arm covers `__setattr__`, which is how a session setting like
    `autocommit` reaches the server: without its own fence a caller could
    re-poison the handle AFTER `_park_connection` normalised it, so the two fixes
    would cancel out (#9558 review cycle 2, P2, reproduced).
    A FIFTH arm covers the SAME mutation reached as a METHOD
    (`set_session(autocommit=True)`) — a method goes through `__getattr__`, so
    fencing `__setattr__` alone left that door open (#9558 review at
    `d51c7897d6`, P2, reproduced).
    A SIXTH arm covers the FENCE'S THIRD DOOR: a cursor obtained BEFORE the
    release. It holds no reference to `_returned`, so fencing `cursor()` alone
    leaves it fully usable on a handle the pool may have lent to another thread
    (#9558 review at `b8371c2350`, P2).
    """
    driver = pytest.importorskip("psycopg2", reason="the fence raises the "
                                                 "driver's own InterfaceError")
    raw = ScriptedConnection()
    handle = rw._pooled_connection(raw, _DSN)
    early = handle.cursor()          # obtained BEFORE the release (SIXTH arm)
    handle.close()
    assert early.closed is True, (
        "a cursor issued before `close()` survived the release OPEN — it can "
        "still issue statements on a handle the pool may have lent to another "
        "thread, which is the silent cross-talk this fence exists to prevent")
    with pytest.raises(driver.InterfaceError):
        early.execute("SELECT 1")
    for call in (lambda: handle.commit(),
                 lambda: handle.rollback(),
                 lambda: handle.cursor()):
        with pytest.raises(driver.InterfaceError):
            call()
    with pytest.raises(driver.InterfaceError):
        handle.autocommit = True
    with pytest.raises(driver.InterfaceError):
        handle.set_session(autocommit=True)
    assert getattr(raw, "autocommit", False) is False, (
        "a post-close ATTRIBUTE WRITE reached the parked handle — it can "
        "re-poison the same connection's session state after "
        "`_park_connection` already normalised it, which is the exact state the "
        "normalisation exists to prevent")
    assert raw.commits == 0 and raw.rollbacks == 0, (
        f"a post-close call reached the raw handle (commits={raw.commits}, "
        f"rollbacks={raw.rollbacks})")
    assert raw.closed == 0 and rw._take_idle_connection(_DSN) is raw, (
        "the handle was not still parked after the refused calls")


def test_a_returned_handle_forwards_cursor_arguments():
    """The wrapper must not NARROW the DB-API surface the doors were given.

    `record_serve`/`sdk` receive this object, and `cache_projection._rows` is
    written for a `RealDictCursor`. A `cursor(self)` with no parameter forwarding
    turns `conn.cursor(cursor_factory=...)` into a `TypeError` at a call site that
    was correct before the pool existed.

    FALSIFIER: `def cursor(self)` with no `*args`/`**kwargs` — this reds with
    TypeError instead of recording the call.
    """
    raw = ScriptedConnection()
    handle = rw._pooled_connection(raw, _DSN)
    marker = object()
    handle.cursor(cursor_factory=marker, name="a_named_cursor")
    args, kwargs = raw.cursor_calls[-1]
    assert kwargs == {"cursor_factory": marker, "name": "a_named_cursor"}, (
        f"the wrapper dropped the cursor arguments: {kwargs!r}")
    assert args == ()


def test_an_autocommit_handle_is_normalised_before_it_is_parked():
    """A parked handle must never be handed on in autocommit mode.

    The wrapper forwards session state on purpose, so a caller CAN set it. The
    next borrower would then get a connection where `_apply_tenant_scope`'s
    transaction-local `set_config` sets nothing (every record failing with a
    tenant-GUC error that blames the DSN) and `open_record`'s transaction-local
    `statement_timeout` stops applying (reads lose their bound in silence).

    FALSIFIER: drop the `autocommit` normalisation in `_park_connection` — the
    parked handle keeps `True` and this reds.
    """
    conn = FakeStatusConnection()
    conn.autocommit = True
    rw._park_connection(_DSN_KEY, conn)
    assert conn.autocommit is False, (
        "an autocommit handle was parked as-is — the next borrower inherits a "
        "session in which every transaction-local setting is a no-op")
    assert rw._take_idle_connection(_DSN) is conn


def test_the_pool_is_bounded_across_dsns():
    """A re-armed DSN must not leave sockets behind for every value it ever saw.

    The per-bucket cap alone is not a bound: `record_dsn()` re-reads the
    environment on every call, so a rotating credential or a per-tenant DSN makes
    a new bucket each time. Past `RECORD_POOL_MAX_IDLE_KEYS`, the oldest buckets
    are drained and closed.

    FALSIFIER: bound only per key — `len(_IDLE_CONNECTIONS)` grows past the cap
    and this reds.
    """
    conns = []
    for index in range(rw.RECORD_POOL_MAX_IDLE_KEYS + 2):
        conn = FakeStatusConnection()
        conns.append(conn)
        rw._park_connection(rw._pool_key(f"postgresql://record/db{index}"), conn)
    assert len(rw._IDLE_CONNECTIONS) <= rw.RECORD_POOL_MAX_IDLE_KEYS, (
        f"{len(rw._IDLE_CONNECTIONS)} buckets are idle; the cross-DSN cap is "
        f"{rw.RECORD_POOL_MAX_IDLE_KEYS}")
    assert any(c.closed for c in conns), (
        "nothing was evicted or closed — every bucket ever seen is still parked")


def test_the_read_door_bounds_its_read_transaction_locally(monkeypatch):
    """`open_record` must set `statement_timeout` TRANSACTION-locally, not per session.

    `_default_connect` is pooled, so a session-level `SET statement_timeout` set
    by a read would outlive the read and bound the next BORROWER — a write door's
    record, or another tenant's read. `set_config(..., true)` scopes it to the
    read's own transaction, and the pool's reset-at-reuse clears the transaction
    — and the bound with it — before the next borrower sees the handle.

    (#17069 deliberately commits a session-level
    `idle_in_transaction_session_timeout` prologue inside the read door's SQL so
    aborted reads stay bounded; that is the idle bound, not `statement_timeout`.)

    FALSIFIER: restore `SET statement_timeout = %s` and this reds on the
    statement text — nothing else in the tree asserts it, which is exactly why
    the line needed a pin (#9558 review cycle 1, P2).
    """
    from tortoise import record_serve as rs

    monkeypatch.setenv(rw.RECORD_DSN_ENV, _DSN)
    conn = ScriptedConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda dsn: conn)
    assert rs.open_record() is conn
    executed = [sql for sql, _params in conn.executed]
    assert executed, "the read door opened a connection and set nothing"
    assert "set_config" in executed[0], (
        f"the read bound is not transaction-local: {executed[0]!r} — a "
        f"session-level SET would leak onto the next borrower of a POOLED "
        f"connection")
    assert "set_config('statement_timeout', %s, true)" in executed[0], (
        f"`statement_timeout` was not set transaction-locally: "
        f"{executed[0]!r}")
    assert conn.commits == 0, (
        "the read door called conn.commit(); only the idle-bound SQL prologue "
        "may COMMIT, and statement_timeout must stay transaction-local")


# ── #17069: hosted pooler startup-options stripping ──────────────────────────

@pytest.mark.parametrize("consistent_read", [False, True])
def test_17069_open_record_arms_idle_tx_timeout_in_single_round_trip(
        monkeypatch, consistent_read):
    """`open_record` must arm `idle_in_transaction_session_timeout` even if a
    pooler strips startup `options`, in ONE round trip (#17069).

    Commits session-level `set_config(..., false)` before opening the read
    transaction so aborted queries (`idle in transaction (aborted)`) still
    expire, and also binds transaction-local `set_config(..., true)` inside
    the read transaction for transaction-mode poolers.

    FALSIFIER: remove the `idle_in_transaction_session_timeout` clauses from
    `record_serve.open_record` and this reds for both ordinary and consistent reads.
    """
    from tortoise import record_serve as rs

    monkeypatch.setenv(rw.RECORD_DSN_ENV, _DSN)
    conn = ScriptedConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda dsn: conn)
    assert rs.open_record(statement_timeout_ms=420,
                          consistent_read=consistent_read) is conn
    assert len(conn.executed) == 1, (
        f"open_record must stay ONE round trip, got {len(conn.executed)}: "
        f"{conn.executed!r}")
    sql, params = conn.executed[0]
    bound = [str(value) for value in params]
    expected_idle_ms = str(rw.IDLE_IN_TRANSACTION_TIMEOUT_SECONDS * 1000)
    assert "idle_in_transaction_session_timeout" in sql, (
        f"the read door armed no idle-in-transaction bound: {sql!r}")
    assert expected_idle_ms in bound, (
        f"the armed idle bound is not the configured one: {sql!r} {params!r}")
    assert "statement_timeout" in sql and "420" in bound, (
        f"statement_timeout lost its tightened bound: {sql!r} {params!r}")
    if consistent_read:
        assert "REPEATABLE READ" in sql
    else:
        assert "REPEATABLE READ" not in sql


@pytest.mark.parametrize("operator_dsn,expected_idle", [
    ("postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D900000", "900000"),
    ("postgresql://record@127.0.0.1/db?options=-c%20IDLE_IN_TRANSACTION_SESSION_TIMEOUT%3D0", "0"),
    ("postgresql://record@127.0.0.1/db?options=-cidle_in_transaction_session_timeout%3D900000", "900000"),
    ("postgresql://record@127.0.0.1/db?options=--idle_in_transaction_session_timeout%3D900000", "900000"),
    ("postgresql://record@127.0.0.1/db?options=--idle-in-transaction-session-timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-c%20idle-in-transaction-session-timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-ecidle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-ec%20idle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-e-idle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-Tcidle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-T%20-cidle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D5s%20-c%20idle_in_transaction_session_timeout%3D250ms", "250ms"),
    ("postgresql://record@127.0.0.1/db?options=-c%20application_name%3Dfoo#frag&options=-c%20idle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://user:p?ss@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D5s", "5s"),
    ("postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D250ms%5C", "250ms"),
    ("postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D0%5C", "0"),
])
@pytest.mark.parametrize("consistent_read", [False, True])
def test_17069_open_record_preserves_operator_idle_tx_timeout(
        monkeypatch, operator_dsn, expected_idle, consistent_read):
    """An operator DSN that names `idle_in_transaction_session_timeout` (any
    case, hyphenated form, bundled switch, or libpq `options` assignment) WINS
    — and `open_record` re-arms that exact operator value (including
    intentional `0`) in its SQL prologue so a pooler stripping startup
    `options` cannot erase it (#17069).

    FALSIFIER: skip `dsn_idle_in_transaction_timeout`, drop the prologue on
    operator DSNs, misclassify `-T` as taking an argument, or overwrite with
    the default 60s and this reds.
    """
    from tortoise import record_serve as rs

    assert rw.dsn_idle_in_transaction_timeout(operator_dsn) == expected_idle
    conn = ScriptedConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda dsn: conn)
    assert rs.open_record(operator_dsn, statement_timeout_ms=750,
                          consistent_read=consistent_read) is conn
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    bound = [str(value) for value in params]
    assert "idle_in_transaction_session_timeout" in sql
    assert expected_idle in bound, (
        f"the operator's idle bound was not the one armed: {sql!r} {params!r}")
    assert "750" in bound
    if consistent_read:
        assert "REPEATABLE READ" in sql


@pytest.mark.parametrize("non_bounding_dsn", [
    "postgresql://svc:idle_in_transaction_session_timeout_pw@127.0.0.1/db",
    "postgresql://record@127.0.0.1/db?options=-c%20application_name%3Didle_in_transaction_session_timeout",
    "postgresql://record@127.0.0.1/db?options=-c%20audit.idle_in_transaction_session_timeout_extra%3D1",
    "postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D900000&options=-c%20application_name%3Dabc",
    "postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D900000&options=",
    "postgresql://record@127.0.0.1/db?options=-cidle_in_transaction_session_timeout%3D5s&application_name=svc#1&options=",
    "postgresql://record@127.0.0.1/db?options=-c%20idle_in_transaction_session_timeout%3D5s#frag&options=-c%20application_name%3Dabc",
    "postgresql://user:p?idle_in_transaction_session_timeout=5s@127.0.0.1/db",
    "postgresql://record@127.0.0.1/db?options=-c%20application_name%3Dfoo+-cidle_in_transaction_session_timeout%3D5s",
    "postgresql://record@127.0.0.1/db?options=-c%20application_name%3Dabc%C2%A0-cidle_in_transaction_session_timeout%3D2s",
    "postgresql://record@127.0.0.1/db?options=-c%20application_name%3Dfoo%20--%20-c%20idle_in_transaction_session_timeout%3D5s",
    "postgresql://record@127.0.0.1/db?options=-d%20-cidle_in_transaction_session_timeout%3D5s",
])
def test_17069_unrelated_dsn_substrings_do_not_disable_idle_tx_guard(
        monkeypatch, non_bounding_dsn):
    """Credentials, option values, superseded `options` params (including after
    literal `#`), literal `+`, non-ASCII whitespace, or post-`--` tokens must
    NOT disable either `_default_connect` or `open_record`'s bound (#9558 cycle
    5, #17069 review).

    FALSIFIER: match `idle_in_transaction_session_timeout` as a raw substring,
    decode with `parse_qs`/`unquote_plus`, truncate at `#`, split on Unicode
    whitespace, or inspect superseded `options` occurrences and this reds.
    """
    from tortoise import record_serve as rs

    assert rw.dsn_sets_idle_in_transaction_timeout(non_bounding_dsn) is False
    conn = ScriptedConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: conn)
    rs.open_record(non_bounding_dsn, statement_timeout_ms=500)
    sql, params = conn.executed[0]
    bound = [str(value) for value in params]
    expected_idle_ms = str(rw.IDLE_IN_TRANSACTION_TIMEOUT_SECONDS * 1000)
    assert "idle_in_transaction_session_timeout" in sql
    assert expected_idle_ms in bound and "500" in bound


@pytest.mark.parametrize("raw_suffix,expected_tail", [
    (
        "?options=-c%20application_name%3Didle_in_transaction_session_timeout%20--",
        "-c application_name=idle_in_transaction_session_timeout --",
    ),
    (
        "?options=-c%20application_name%3Didle_in_transaction_session_timeout%5C",
        "-c application_name=idle_in_transaction_session_timeout\\",
    ),
    (
        "?options=-c%20idle_in_transaction_session_timeout%3D900000&options=-c%20application_name%3Dabc",
        "-c application_name=abc",
    ),
])
def test_17069_default_connect_prepends_bound_before_effective_operator_options(
        monkeypatch, raw_suffix, expected_tail):
    """`_default_connect` must PREPEND the default bound before the effective
    final operator `options` value so trailing `--` or `\\` never corrupt
    command-line parsing (#17069 review round 2).
    """
    made = _fake_driver(monkeypatch)
    rw._default_connect(f"postgresql://record@127.0.0.1/db{raw_suffix}")
    opts = made["kwargs"][0]["options"]
    expected_prefix = (
        f"-c idle_in_transaction_session_timeout="
        f"{rw.IDLE_IN_TRANSACTION_TIMEOUT_SECONDS * 1000}"
    )
    assert expected_prefix in opts and expected_tail in opts, (
        f"the default bound or the operator's options were dropped: {opts!r}")
    # Ours must come FIRST so a trailing `--` or `\` in operator options cannot
    # swallow it, and the operator's own assignments win last.
    assert opts.index(expected_prefix) < opts.index(expected_tail), opts


def test_17069_live_pooler_strips_startup_options_bounds_reads_aborted_and_reuse(
        monkeypatch):
    """Live PostgreSQL proof (#17069): when a session-affine pooler (such as
    production Supavisor :5432) strips ALL startup `options` (both keyword and
    URI `options`), `record_serve.open_record` still enforces
    `idle_in_transaction_session_timeout` — both the server default AND an
    explicit operator DSN value (including intentional `0`) — on ordinary
    reads, consistent (`REPEATABLE READ`) reads, AND aborted queries (`idle in
    transaction (aborted)`), and subsequent pooled borrows see zero tenant or
    transaction leakage.

    Scope note: stripping `options` over a direct PG connection proves
    startup-option stripping on session-affine backends; it does not simulate
    transaction-mode backend swapping between transactions.

    Armed in `test-record-postgres` when `TEST_RECORD_DB_URI` is set; skips
    visibly with its own reason on DB-free lanes.
    """
    from tortoise import record_serve as rs

    dsn = os.environ.get("TEST_RECORD_DB_URI", "").strip()
    if not dsn:
        pytest.skip("TEST_RECORD_DB_URI is unset — armed in test-record-postgres")
    psycopg2 = pytest.importorskip("psycopg2")

    real_connect = psycopg2.connect
    stripped_options: list[str] = []

    def _pooler_stripping_connect(conn_dsn, *args, **kwargs):
        # Simulate a real pooler (e.g. Supavisor) stripping `options` from the
        # merged libpq connection parameters (both URI `options` and kwarg).
        merged = psycopg2.extensions.parse_dsn(
            psycopg2.extensions.make_dsn(conn_dsn, **kwargs)
        )
        if "options" in merged:
            stripped_options.append(str(merged.pop("options")))
        clean_dsn = psycopg2.extensions.make_dsn(**merged)
        return real_connect(clean_dsn, *args)

    monkeypatch.setattr(psycopg2, "connect", _pooler_stripping_connect)
    rw._release_pooled_connections()
    sep = "&" if "?" in dsn else "?"

    try:
        # 1a. Default bound & 1b. explicit operator bound (250ms): ordinary,
        #     consistent, AND aborted idle reads must all expire when ALL
        #     startup `options` are stripped.
        operator_250_dsn = (
            f"{dsn}{sep}options=-c%20idle_in_transaction_session_timeout%3D250ms"
        )
        for test_dsn, default_secs in ((dsn, 0.25), (operator_250_dsn, 60)):
            monkeypatch.setattr(rw, "IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", default_secs)
            for consistent_read in (False, True):
                for abort_query in (False, True):
                    rw._release_pooled_connections()
                    conn = rs.open_record(
                        test_dsn, statement_timeout_ms=5000,
                        consistent_read=consistent_read,
                    )
                    try:
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT current_setting('transaction_isolation'), "
                                "       current_setting('transaction_read_only'), "
                                "       current_setting('statement_timeout'), "
                                "       current_setting('idle_in_transaction_session_timeout')"
                            )
                            iso, ro, stmt_t, idle_t = cur.fetchone()
                            assert iso == ("repeatable read" if consistent_read else "read committed")
                            assert ro == ("on" if consistent_read else "off")
                            assert stmt_t == "5s"
                            assert idle_t == "250ms"
                            if abort_query:
                                with pytest.raises(psycopg2.errors.DivisionByZero):
                                    cur.execute("SELECT 1 / 0")
                        time.sleep(0.55)
                        with pytest.raises((
                            psycopg2.errors.IdleInTransactionSessionTimeout,
                            psycopg2.OperationalError,
                        )), conn.cursor() as cur:
                            cur.execute("SELECT 1")
                    finally:
                        conn.close()
        assert stripped_options, "simulated pooler never saw startup options to strip"

        # 1c. Intentional operator `0` survives pooler stripping without being
        #     overwritten by the 60s default.
        monkeypatch.setattr(rw, "IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 60)
        operator_zero_dsn = (
            f"{dsn}{sep}options=-c%20idle_in_transaction_session_timeout%3D0"
        )
        rw._release_pooled_connections()
        c0 = rs.open_record(operator_zero_dsn, statement_timeout_ms=5000)
        try:
            with c0.cursor() as cur:
                cur.execute("SHOW idle_in_transaction_session_timeout")
                assert cur.fetchone()[0] == "0"
        finally:
            c0.close()

        # 2. Reuse check: a pooled borrow after a consistent read with a tenant
        #    GUC must reuse the backend with zero tenant/isolation/timeout leak.
        monkeypatch.setattr(rw, "IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 60)
        rw._release_pooled_connections()
        c1 = rs.open_record(dsn, statement_timeout_ms=500, consistent_read=True)
        with c1.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid1 = cur.fetchone()[0]
            cur.execute(
                "SELECT set_config('app.current_org_id', %s, true)",
                ("org_17069_leak_check",),
            )
            cur.execute("SELECT current_setting('app.current_org_id', true)")
            assert cur.fetchone()[0] == "org_17069_leak_check"
        c1.close()  # parks INTRANS in pool

        c2 = rw._default_connect(dsn)
        try:
            with c2.cursor() as cur:
                cur.execute(
                    "SELECT pg_backend_pid(), "
                    "       current_setting('transaction_isolation'), "
                    "       current_setting('transaction_read_only'), "
                    "       current_setting('statement_timeout'), "
                    "       current_setting('idle_in_transaction_session_timeout'), "
                    "       coalesce(current_setting('app.current_org_id', true), '')"
                )
                pid2, iso2, ro2, stmt2, idle2, tenant2 = cur.fetchone()
            assert pid2 == pid1, "pooled connection was not reused on subsequent borrow"
            assert iso2 == "read committed"
            assert ro2 == "off"
            assert stmt2 != "500ms", "statement_timeout leaked across pooled borrow"
            assert idle2 == "1min"
            assert tenant2 == "", f"tenant GUC leaked across pooled borrow: {tenant2!r}"
        finally:
            c2.close()
    finally:
        rw._release_pooled_connections()


def test_17069_live_startup_options_parity_with_postgres(monkeypatch):
    """Live PostgreSQL proof (#17069 rounds 2–3): `dsn_idle_in_transaction_timeout`,
    `_default_connect`, and `open_record` agree with real libpq/PostgreSQL on
    hyphenated names, combined short switches (`-e`, `-T`), repeated `options`,
    literal `#`, literal `+`, non-ASCII whitespace, and trailing `--` / `\\`.
    """
    from tortoise import record_serve as rs

    dsn = os.environ.get("TEST_RECORD_DB_URI", "").strip()
    if not dsn:
        pytest.skip("TEST_RECORD_DB_URI is unset — armed in test-record-postgres")
    pytest.importorskip("psycopg2")

    sep = "&" if "?" in dsn else "?"
    monkeypatch.setattr(rw, "IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", 60)

    cases = [
        # Operator-specified timeout MUST be preserved (5s).
        ("options=--idle-in-transaction-session-timeout%3D5s", "5s"),
        ("options=-ecidle_in_transaction_session_timeout%3D5s", "5s"),
        ("options=-Tcidle_in_transaction_session_timeout%3D5s", "5s"),
        ("options=-T%20-cidle_in_transaction_session_timeout%3D5s", "5s"),
        ("options=-c%20idle_in_transaction_session_timeout%3D250ms%5C", "250ms"),
        ("options=-c%20idle_in_transaction_session_timeout%3D0%5C", "0"),
        # Non-bounding / tricky operator options MUST connect cleanly and get 1min.
        ("options=-c%20idle_in_transaction_session_timeout%3D900000&options=-c%20application_name%3Dabc", "1min"),
        ("options=-cidle_in_transaction_session_timeout%3D5s&application_name=svc#1&options=", "1min"),
        ("options=-c%20application_name%3Dfoo+-cidle_in_transaction_session_timeout%3D5s", "1min"),
        ("options=-c%20application_name%3Dabc%C2%A0-cidle_in_transaction_session_timeout%3D2s", "1min"),
        ("options=-c%20application_name%3Didle_in_transaction_session_timeout%20--", "1min"),
        ("options=-c%20application_name%3Didle_in_transaction_session_timeout%5C", "1min"),
    ]
    try:
        for query_part, expected_idle in cases:
            rw._release_pooled_connections()
            case_dsn = f"{dsn}{sep}{query_part}"
            conn = rs.open_record(case_dsn, statement_timeout_ms=5000)
            try:
                with conn.cursor() as cur:
                    cur.execute("SHOW idle_in_transaction_session_timeout")
                    got = cur.fetchone()[0]
                assert got == expected_idle, (
                    f"{query_part!r}: expected idle timeout {expected_idle!r}, got {got!r}"
                )
            finally:
                conn.close()
    finally:
        rw._release_pooled_connections()


def test_17069_failed_open_record_init_discards_pooled_handle(monkeypatch):
    """If `open_record`'s timeout prologue raises, the borrowed pooled handle
    must be DISCARDED (raw handle closed, never parked in `_IDLE_CONNECTIONS`,
    concurrency slot released) rather than parked in an aborted/unbounded state
    (#17069 review round 5).
    """
    from tortoise import record_serve as rs

    class _FailingInitRaw(ScriptedConnection):
        def cursor(self, *args, **kwargs):
            cur = super().cursor(*args, **kwargs)
            cur.execute = lambda *_a, **_kw: (_ for _ in ()).throw(
                RuntimeError("invalid value for parameter")
            )
            return cur

    rw._release_pooled_connections()
    raw = _FailingInitRaw()
    rw._acquire_record_connection_slot()
    pooled = rw._pooled_connection(raw, _DSN, holds_slot=True)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: pooled)

    with pytest.raises(rs.RecordUnavailable):
        rs.open_record(_DSN, statement_timeout_ms=500)

    assert raw.closed == 1, "failed init did not close the underlying handle"
    assert rw._take_idle_connection(_DSN) is None, (
        "failed init parked an aborted/unbounded handle back in the idle pool"
    )
    assert object.__getattribute__(pooled, "_holds_slot") is False, (
        "failed init leaked a pool concurrency slot"
    )


def test_17069_live_failed_init_does_not_park_unbounded_aborted_backend(monkeypatch):
    """Live PostgreSQL proof (#17069 round 5): with startup `options` stripped
    and an invalid operator timeout (`1m`, whereas PG requires `min`),
    `open_record` raises `RecordUnavailable` in both read modes and DISCARDS
    the connection so zero `idle in transaction (aborted)` backends remain and
    zero unbounded handles sit in `_IDLE_CONNECTIONS`.
    """
    from tortoise import record_serve as rs

    dsn = os.environ.get("TEST_RECORD_DB_URI", "").strip()
    if not dsn:
        pytest.skip("TEST_RECORD_DB_URI is unset — armed in test-record-postgres")
    psycopg2 = pytest.importorskip("psycopg2")

    real_connect = psycopg2.connect
    opened_pids: list[int] = []

    def _pooler_stripping_connect(conn_dsn, *args, **kwargs):
        merged = psycopg2.extensions.parse_dsn(
            psycopg2.extensions.make_dsn(conn_dsn, **kwargs)
        )
        merged.pop("options", None)
        clean_dsn = psycopg2.extensions.make_dsn(**merged)
        raw = real_connect(clean_dsn, *args)
        opened_pids.append(raw.get_backend_pid())
        return raw

    monkeypatch.setattr(psycopg2, "connect", _pooler_stripping_connect)
    sep = "&" if "?" in dsn else "?"
    bad_dsn = f"{dsn}{sep}options=-c%20idle_in_transaction_session_timeout%3D1m"

    try:
        for consistent_read in (False, True):
            rw._release_pooled_connections()
            with pytest.raises(rs.RecordUnavailable):
                rs.open_record(
                    bad_dsn, statement_timeout_ms=5000,
                    consistent_read=consistent_read,
                )
            assert rw._take_idle_connection(bad_dsn) is None, (
                f"aborted/unbounded handle parked in pool (consistent_read={consistent_read})"
            )

        assert opened_pids, "expected live connections to be opened"
        probe = real_connect(dsn)
        try:
            probe.autocommit = True
            # Give PostgreSQL a brief beat to reap the terminated TCP sockets.
            deadline = time.monotonic() + 2.0
            stray = []
            while True:
                with probe.cursor() as cur:
                    cur.execute(
                        "SELECT pid, state FROM pg_stat_activity WHERE pid = ANY(%s)",
                        (opened_pids,),
                    )
                    stray = cur.fetchall()
                if not stray or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            assert stray == [], (
                f"failed open_record left live/aborted backends behind: {stray!r}"
            )
        finally:
            probe.close()
    finally:
        rw._release_pooled_connections()
